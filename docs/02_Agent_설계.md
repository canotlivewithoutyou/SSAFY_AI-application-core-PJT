# Agent 설계 문서

> 열려있DOC · AI 코어 프로젝트 3회차 · 기준 코드: `backend/app/agents/`, `events.py`, `composition.py`, `services/` (2026-11-23 갱신: 요청 분석 개편)
> 구조 도식: `docs/images/08-langgraph.png`

## 1. 전체 구조

```text
[프론트엔드 /app]
      │ POST /chat
      ▼
[채팅 서비스 services/chat.py] ── request.received / setup.required / request.completed ──┐
      │ (사용법 질문은 여기서 바로 응답, 키 누락이면 setup_required)                         │
      ▼                                                                                     │
[메인 Agent: LangGraph PlannerAgent] ── stage / tool / 판단 / 후보 / 재계획 이벤트 ──────────┤ publish
      │ Tool 호출                                                                           ▼
      ▼                                                                         [EventBus (in-process)]
[Tool 레지스트리 → 외부 API 4종]                                                            │ subscribe
                                                                                            ▼
                                                                       [로깅 서브 Agent: LoggingAgent] → SQLite execution_logs
```

| 구성 요소 | 파일 | 역할 |
|---|---|---|
| 메인 Agent | `agents/planner.py` | 요청 분석 → 계획 → Tool 실행 → 제약 판단 → 재계획/응답 |
| 요청 분석 LLM | `agents/llm.py` | 구조화 출력(`RequestAnalysis`)으로 이번 턴의 역할(새 조건, 후보 선택, 출발지 재설정, 시간 확인 필요)과 바뀐 조건을 판단. 실패하면 규칙 추출로 대체 |
| LLM 판단 검증·비상 규칙 | `agents/parsing.py` | LLM 판단 검증(`interpret_llm_turn`: 후보 번호가 보여준 목록에 있는지, 값의 근거가 메시지나 직전 질문에 있는지)과 날짜 계산. LLM이 없거나 실패할 때만 쓰는 명시값 규칙 추출 |
| 판정 로직 | `services/availability.py` | 도착 시각과 운영 구간 비교 (LLM 미사용) |
| 이벤트 계약·버스 | `events.py` | `ExecutionEvent`, `EventPublisher`, `EventBus`, 비밀값 마스킹 |
| 로깅 서브 Agent | `agents/logging_agent.py` | 이벤트 구독 → SQLite 저장 (LLM 미사용) |
| 조립 | `composition.py` | 버스에 로깅 Agent를 등록하고 Planner에 버스를 주입 |

## 2. 메인 Agent 실행 단계

LangGraph `StateGraph(PlannerState)`로 구성합니다. 노드마다 진입·종료 이벤트와 소요시간을 남기도록 감싸 두었습니다(`_stage_node`).

```text
START → analyze_request → build_plan → execute_tools → judge_constraints ─┬─(respond)→ generate_response → END
                                            ▲                              │
                                            └──────────── replan ◀─(replan)┘
```

| 단계 | 입력 (상태) | 처리 | 출력 (상태) |
|---|---|---|---|
| `analyze_request` | `user_message`, 이전 `parsed_request`, 직전 질문(`clarification`), `origin_choices`, `pending_time_pair`, `tool_cache`, `candidates` | LLM 턴 판단 → 코드 검증(`interpret_llm_turn`, 7.3절) → 바뀐 조건만 갱신. 후보 선택이면 보여준 후보의 좌표를 그대로 사용. "2번"처럼 번호만 답하면 LLM을 부르지 않음. 출발 시각이 없고 나머지가 있으면 현재 시각으로 기본값. 출발지가 바뀌면 이전 좌표 삭제. 같은 출발 좌표·기관 종류면 이전 후보 목록 유지 | `parsed_request`, `analysis_source`, `analysis_reason`, 이번 요청용 초기화 값 |
| `build_plan` | `parsed_request` | 필요한 Tool과 순서 결정. 좌표가 없으면 `search_place`, 조건이 모두 있으면 후보·상세·경로·판정 | `plan`(Tool 목록), `missing_fields` |
| `execute_tools` | `plan`, `parsed_request`, `candidates`, `visited_institution_ids`, `tool_cache` | 출발지 검색(동명이면 되묻기, 결과 없으면 출발지를 비우고 되묻기) → 누락 조건 확인 → 후보 조회(없을 때만) → 미방문 첫 후보의 상세 → 경로 | `current_candidate`, `current_detail`, `current_route`, `tool_calls`, `tool_cache`, `clarification` 또는 `stop_reason` |
| `judge_constraints` | 현재 후보의 상세·경로, 이동시간 상한 | `evaluate_visit`으로 판정. 선택 또는 제외 사유 기록, 재계획 여부 결정 | `selected_candidate` 또는 `exclusions`, `needs_replan`, `stop_reason` |
| `replan` | `replan_count`, `exclusions` | 재계획 횟수 +1, 현재 후보 정보 비움 | `replan_count` |
| `generate_response` | 전체 상태 | 추천 근거·운영시간·도착 예상·제외 후보·의료 안내 문장 생성 | `final_answer` |

### 사용자 확인이 필요한 경우 (판정 전에 멈춤)

- 필수 조건(출발지, 기관 종류, 이동수단, 출발 시각, 이동시간 상한) 중 빠진 것이 있으면 그 항목만 되묻습니다. 출발지가 장소명으로 주어졌다면 좌표 확인까지는 먼저 합니다.
- 이동수단(2026-11-26, `07_이동수단_설계.md`): 출발지·기관 종류가 정해지면 이동수단만 따로 묻고 `🚗 자차`·`🚶 도보` 버튼을 줍니다. 이동시간 버튼이 수단에 따라 달라서 이동시간보다 먼저 묻습니다. "차로", "걸어서"처럼 문장에 수단이 있으면 묻지 않습니다. 버스·지하철·자전거는 지원하지 않는다고 안내하고 다시 묻습니다. `TMAP_APP_KEY`가 없으면 묻지 않고 자차로 정합니다.
- 이동시간만 남으면 수단에 맞는 버튼을 줍니다(자차 15분·30분·1시간·상관없음, 도보 10분·20분·30분·상관없음). 이 질문 뒤의 "20분" 같은 짧은 답은 되묻지 않고 이동시간으로 받습니다.
- 병원인데 진료과가 없으면 다른 조건이 모두 정해진 뒤 마지막에 묻습니다(2026-11-25 결정). 진료과를 처음부터 말했거나 약국이면 묻지 않습니다. 버튼은 실제로 갈 수 있는 진료과만 보여 줍니다.
  1. 위치 기반 목록을 직선거리 순으로 정렬합니다. 직선거리는 **조회 순서에만** 쓰고 시간으로 바꾸지 않습니다(2026-11-26, 가정 속도 `ASSUMED_SPEED_KMH` 필터 제거).
  2. 실제 이동시간을 받습니다. 자차·지금 출발이면 다중 목적지 길찾기(`get_driving_routes`) 1회로 최대 30곳을 받고, 반경 10km 밖 등으로 답이 없는 곳만 1:1로 조회합니다. 자차·미래 출발과 도보는 가까운 순으로 최대 `ROUTE_CHECK_LIMIT`(10곳)까지 1:1로 조회합니다. 이 상한은 호출 비용의 상한이지 도로 사정에 대한 가정이 아닙니다.
  3. 이동시간 상한 안에 드는 곳만 상세를 불러 진료과목(`departments`)과 운영시간을 얻고, 실제 도착 시각에 열려 있는 곳만 남깁니다.
  4. 통과한 진료과를 "내과 · 12분"처럼 버튼(`quick_replies`)으로 주고 `상관없음`을 붙입니다. 질문에 "(자차)"처럼 수단을 적습니다.
- 진료과목이 비어 있는 기관은 버튼 집계에서 빼고, `상관없음`을 골랐을 때만 후보로 두며 응답에 "진료과목: 확인 필요"로 표시합니다.
- 진료과를 정한 뒤 탐색에서는 진료과목이 맞지 않는 후보(진료과목 미확인 포함)를 `DEPARTMENT_MISMATCH`로 기록하고 건너뜁니다. 방문 실패가 아니므로 재계획 횟수를 쓰지 않습니다. 진료과가 바뀌면 이전 후보 목록을 다시 쓰지 않습니다(`candidate_basis`에 진료과 포함).
- `search_place` 결과가 서로 다른 지역의 같은 이름이면 후보 3곳을 보여 주고 고르게 합니다.
- `search_place` 결과가 없으면(`NO_RESULT`) 대화를 끝내지 않습니다. 잘못 잡힌 출발지만 지우고 다른 조건은 유지한 채 출발지를 다시 묻습니다. 다음 턴에 장소명만 답해도 바로 계산합니다.
- 출발지가 없을 때는 출발지뿐 아니라 빠진 조건을 한 번에 묻습니다.

### 응답에 붙는 가정 알림

- 지원하지 않는 이동수단을 말했거나, 도보를 원했지만 `TMAP_APP_KEY`가 없으면 응답 첫 줄에 그 사실을 알립니다(`travel_mode_notice`).
- 자차 경로가 "출발지와 5m 이내"(카카오 결과 코드 104, `ROUTE_TOO_CLOSE`)로 실패한 후보가 있으면 결과 끝에 "걸어서 가는 기준으로 다시 볼까요?"와 `🚶 도보로 계산` 버튼을 붙입니다.
- 이미 지난 시각을 말하면 내일 같은 시각으로 계산하고, 응답 첫 줄에 "오늘 HH:MM은 이미 지나서 내일(MM/DD) HH:MM 출발 기준으로 찾았어요."를 붙입니다. 알림은 가정이 생긴 턴에만 표시합니다(`departure_rolled_over`).

## 3. 제약 판단 계산식 (F3008)

```text
예상 도착 = 출발 시각 + 경로 소요시간(초)  ← 자차: 카카오모빌리티, 도보: TMAP 보행자
선택 조건 = (이동시간 ≤ 이동시간 상한) AND (운영 시작 ≤ 예상 도착 < 운영 종료)
```

| 판정 코드 | 조건 | 처리 |
|---|---|---|
| `selected` | 위 조건 충족 | 선택. 마감까지 남은 시간도 계산 |
| `travel_limit_exceeded` | 이동시간이 상한 초과 | 제외 |
| `outside_operating_hours` | 도착 시각이 운영 구간 밖 (마감 정각 도착 포함) | 제외 |
| `operating_hours_unknown` | 방문일 운영시간 미확인 | 제외, "확인 필요"로 안내 |
| `route_unavailable` | 경로 소요시간 미확인 | 제외. 확인 가능한 값으로 "출발 시각 기준 마감까지 N분 남음"만 근거로 제시 |

외부 API로 확인할 수 없는 값은 지어내지 않습니다. 직선거리나 가정 속도로 이동시간을 추정하지 않고, 평일 운영시간을 휴일에 적용하지 않습니다.

## 4. 계획 수립과 재계획 조건 (F3006, F3009)

| 구분 | 조건 |
|---|---|
| Tool이 필요 없는 요청 | 사용법 질문(`어떻게 써`, `사용법`, `도움말`)은 채팅 서비스가 Planner 전에 바로 안내. Tool 0회 |
| 실행 전에 멈춤 | API 키·모델 누락 → `setup_required` (다시 시도해도 결과가 같으므로 재계획하지 않음) |
| 재계획 함 | 현재 후보를 제외했고, 아직 확인하지 않은 후보가 남았고, `replan_count < REPLAN_LIMIT` |
| 재계획 안 함 | 출발지 검색·후보 조회 실패, 되묻기 필요, 남은 후보 없음, 상한 도달 |
| 상한 | 환경변수 `REPLAN_LIMIT` (기본 5). 도달하면 "재계획 상한 N회에 도달했습니다."와 확인한 후보별 제외 사유로 응답 |
| 재사용 | 같은 인자의 Tool 결과는 `tool_cache`에서 재사용(`tool.cache_hit`). 후보 목록은 출발 좌표·기관 종류가 같으면 다시 조회하지 않음. 이미 확인한 기관은 `visited_institution_ids`로 건너뜀 |

재계획 시에도 출발 시각과 이동시간 상한은 유지하고 다음 후보만 바꿉니다. 후보 목록은 1페이지(거리순)만 사용하므로, 1페이지 후보를 모두 확인하면 "확인할 수 있는 새 후보가 남아 있지 않습니다."로 종료합니다.

## 5. 메인 Agent와 로깅 Agent의 관계 (F3012, F3013)

### 분리 원칙

- Planner는 `EventPublisher.publish(event)`만 호출합니다. `logging_agent`, 저장소, DB 모듈을 import하지 않습니다(테스트가 import 구문을 검사).
- 구독자 등록은 `composition.py`에서만 합니다. 구독자가 0개여도, 구독자가 예외를 던져도 `EventBus`가 격리하므로 메인 응답은 정상 완료됩니다.
- `LoggingAgent`는 이벤트를 받는 즉시 SQLite `execution_logs`에 발생 순서대로 저장합니다. LLM과 외부 API를 호출하지 않고, 이벤트를 요약하거나 고치지 않습니다.
- 이벤트 생성 시점과 저장 시점에 비밀값 마스킹을 두 번 적용합니다(키 이름 기준 + `sk-…`, `Bearer …`, `KakaoAK …`, `serviceKey=…`, 32자 이상 불투명 토큰 값).

### 이벤트 계약

공통 필드: `session_id`, `request_id`, `event_type`, `stage`, `payload`, `duration_ms`, `created_at`

| event_type | 발행 위치 | 주요 payload |
|---|---|---|
| `request.received` / `request.completed` | 채팅 서비스 | 메시지 길이 / `status`, `tool_calls`, `tool_call_count`, `replan_count` + 전체 `duration_ms` |
| `setup.required` | 채팅 서비스 | `missing_settings` (변수 이름만) |
| `stage.entered` / `stage.exited` | 모든 그래프 노드 | 종료 시 `status`, `duration_ms` |
| `llm.decision` / `analysis.completed` | `analyze_request` | `decision_maker`(`llm`/`rules`), `source`(`llm`/`rules`/`rules_fallback`/`choice_number`), `turn_role`, `reason`, `extracted_fields`, `changed_fields`(이번 턴에 바뀐 필드), `selected_origin`(후보에서 고른 장소 이름), `llm_error_type`(LLM 실패 시 예외 클래스 이름), `llm_rejected_fields`(근거 검증에서 버린 필드 이름. 값은 남기지 않음) |
| `plan.created` | `build_plan` | `steps`, `missing_fields` |
| `tool.requested` / `tool.responded` | `execute_tools` | `tool`, `arguments`, `attempt` / `ok`, `error_code`, `error_message` + `duration_ms` |
| `tool.cache_hit` | `execute_tools` | `tool`, `arguments`, `ok`, `attempt` |
| `candidate.selected` / `candidate.excluded` | `judge_constraints` | `institution_id`, `name`, `code`, `reason`, `attempt`, `will_replan`, `stop_reason` |
| `plan.replanned` | `replan` | `replan_count`, `limit`, `reason`, `visited_institution_ids` |
| `response.generated` | `generate_response` | `selected`, `needs_input`, `replan_count`, `stop_reason` |

API 키, 인증 헤더, 외부 API 원본 응답은 이벤트에 넣지 않습니다.

### 실행 단위

- `session_id`: 대화 하나. Memory와 로그 묶음의 기준
- `request_id`: 대화 요청 1건의 실행. `/chat` 응답에 포함되어 화면이 해당 실행의 기록만 조회

## 6. 대화 맥락 (Memory, F3010)

LangGraph `InMemorySaver`에 `thread_id = session_id`로 상태를 보관합니다.

| 보관하고 다음 요청에 쓰는 것 | 매 요청마다 새로 시작하는 것 |
|---|---|
| `parsed_request`(출발지·좌표, 기관 종류, 진료과, 출발 시각, 이동시간 상한, 공휴일 여부) | `plan`, `missing_fields`, `current_*` |
| `candidates`, `candidate_basis` (출발 좌표·기관 종류가 같을 때만) | `visited_institution_ids`, `exclusions`, `selected_candidate` |
| `tool_cache` (Tool이 정규화한 결과. 외부 API 원본 응답은 아님) | `replan_count`, `tool_calls`, `clarification`, `stop_reason`, `final_answer` |

갱신 방식
- 새 메시지에 명시된 값만 덮어씁니다. 예: "30분 뒤에 출발하면?"은 출발 시각만 이전 값 + 30분으로 바꾸고 출발지·기관 종류·상한은 유지합니다.
- 직전 턴의 `missing_fields`는 다음 요청 시작 시 '직전 질문'(`awaiting`)으로 읽은 뒤 초기화합니다. 이동시간을 물었을 때만 "20분" 같은 단답을 이동시간 상한으로 해석합니다.
- 이미 출발지가 있는 대화에서 지명만 입력하면 출발지를 바꾸지 않습니다. 바꾸려면 "부산역에서", "출발지를 부산역으로 바꿔줘"처럼 말해야 합니다.
- 출발지 문구가 바뀌면 이전 좌표를 지우고 다시 검색합니다.
- Memory는 서버 프로세스 메모리에 있으므로 서버를 재시작하면 사라집니다. 저장한 방문 계획과 실행 로그는 SQLite에 남습니다.

## 7. 요청 분석 (LLM과 규칙)

### 7.1 LLM 호출 조건

| 위치 | 호출 조건 | 호출하지 않는 경우 |
|---|---|---|
| `analyze_request` | `OPENAI_API_KEY`와 `OPENAI_MODEL`이 설정되어 있을 때 요청마다 1회 (구조화 출력 `RequestAnalysis`) | 사용법 질문, 키 누락. 호출이 실패하면 규칙 추출로 대체하고 `rules_fallback`과 `llm_error_type`으로 기록 |
| 판정·재계획·응답 생성 | 호출하지 않음 (규칙과 계산) | — |
| 로깅 Agent | 호출하지 않음 | — |

Tool 선택은 LLM이 아니라 `build_plan`이 분석된 조건으로 정합니다. 필요한 Tool 순서가 조건(좌표 유무, 누락 필드)에 따라 정해지는 도메인이라, 같은 입력에 늘 같은 계획이 나오도록 규칙으로 두었습니다.

프롬프트에는 최신 메시지, 현재 시각과 요일, 이미 정한 조건(출발지 이름·주소, 기관 종류, 진료과, 이동수단, 출발 시각, 이동시간 상한. 좌표 제외), 아직 확인 중인 항목, 직전 질문 원문, 직전에 보여준 출발지 후보(번호·이름·주소), 뜻을 확인 중인 시간 값을 넣습니다. 예시는 평가 세트와 대표 대화 문장과 겹치지 않게 작성했습니다.

### 7.2 출력 스키마 `RequestAnalysis`

LLM은 이번 메시지가 대화에서 맡은 역할과, 이번 턴에 사용자가 새로 말하거나 바꾼 값의 구성요소만 냅니다. 날짜와 시각은 계산하지 않습니다.

| 필드 | 형태 | 설명 |
|---|---|---|
| `turn_role` | `conditions` / `select_origin` / `reset_origin` / `unclear_time` / `help` / `other` | 새 검색·조건 추가·변경, 보여준 후보 선택, 출발지만 다시 정하기, 시간 표현의 역할 불분명 |
| `selected_choices` | 정수 목록 | `select_origin`일 때 가리킨 후보 번호. 여러 곳이 남으면 모두 |
| `unclear_durations` | 정수 목록 | `unclear_time`일 때 역할이 불분명한 분 값 |
| `origin_place` | 문자열 또는 null | 출발 장소 이름만. 메시지에 쓰인 그대로. 지시어(집·회사·여기)와 범위 표현(창원 권역 내)은 제외 |
| `institution_type` | `hospital` / `pharmacy` / null | 진료과·응급실은 병원, 약 사러·처방약은 약국, "A 말고 B"는 B |
| `department` | 표준 진료과명 / `any` / null | 소아과 → 소아청소년과, 비뇨기과 → 비뇨의학과처럼 표준 이름으로. 진료과 질문에 "상관없음"이면 `any` |
| `departure` | `kind`(`now`/`clock`/`relative`), `day`(오늘/내일/모레), `hour`(0~23), `minute`, `am_pm_stated`, `offset_minutes` | 출발 시점 구성요소 |
| `travel_limit` | `kind`(`minutes`/`no_limit`), `minutes` | 이동시간 상한. "상관없음"은 `no_limit` → 180분 |
| `is_public_holiday` | bool 또는 null | 사용자가 공휴일이라고 말했을 때만 |
| `reason` | — | 판단 근거 한 문장 |

### 7.3 LLM 판단 검증과 적용 (`interpret_llm_turn`)

LLM 값은 메시지에 근거가 있을 때만 받아들입니다. 버린 필드는 이름만 `llm_rejected_fields`에 기록합니다.

| 항목 | 받아들이는 조건 | 막은 실제 오류 |
|---|---|---|
| 출발지 | 이전 출발지와 같거나, 메시지에 그대로 있는 장소 구절이며 요청 표현·지시어·범위 표현이 아님. 기관 종류·진료과명만 있는 값("내과", "소아과로")은 거부("한빛내과"는 통과) | 메시지 전체("약국 찾아줘")나 뒷부분("약국 20분 안에")을 출발지로 반환, "창원 권역 내"의 "창원", 결과 후 "일단 내과로 찾아줘"의 "내과"를 출발지로 검색(2026-11-25) |
| 진료과 | 메시지에 그 진료과(동의어 포함)가 부정 없이 있음. `any`는 직전에 진료과를 물었고 "상관없음"류로 답했을 때만. 약국 요청이면 버림 | — |
| 이동시간 `no_limit` | 메시지에 이동·주행시간·거리 표현이 있거나 직전에 이동시간을 물었음 | 진료과 질문에 대한 "상관없음"을 이동시간 무제한으로 |
| 출발 시각 `clock` | 메시지에 "N시", 자정, 정오, HH:MM 같은 시각 표현이 있음. 오전·오후 근거가 없으면 가장 가까운 미래 시각 규칙 적용. 날짜가 빠지면 메시지의 내일·모레로 보완 | "한 시간 안에"를 15시로, 오전·오후 없는 "9시"를 오전 확정 |
| 출발 시각 `relative` | 같은 분량이 "뒤/후/있다가/지나서"와 함께 메시지에 있음 | "한 시간 안에"를 1시간 뒤 출발로 |
| 이동시간 상한 | 같은 분량이 "뒤/후" 없이 메시지에 있음 | "30분 뒤에 출발"을 이동시간 30분으로 |
| 시간 확인 질문에 대한 답 | 직전에 뜻을 물은 시간 값(`pending_time_pair`)과 같으면 메시지에 숫자가 없어도 받음 | "둘 다"에 숫자가 없다는 이유로 답을 버림 |
| 후보 선택 | 번호가 직전에 보여준 후보 목록 안에 있음. 하나면 그 후보의 좌표로 확정, 여럿이면 그 후보만 다시 보여 주고 묻기, 없으면 같은 목록을 다시 묻기 | 보여주지 않은 장소 선택 |
| 후보 선택 (보여준 후보 없음) | 번호를 버리고 conditions로 처리. LLM이 다른 값을 하나도 내지 않았고 정한 출발지도 없을 때만, 규칙의 장소명 추출(`_bare_place`)로 출발지를 채우고 `rule_filled_fields`에 기록(2026-11-25 안전장치). "네"·"아니요" 같은 짧은 답은 장소로 보지 않음 | 첫 화면의 "서대구"를 1번 선택으로 판단해 출발지를 비운 채 조건을 전부 되물음 |
| 출발지 재설정 | 지울 출발지나 후보가 있음. 새 장소를 함께 말했으면 그 장소로 바로 교체 | 정한 출발지가 없는데 재설정 |
| 시간 확인 필요 | 불분명하다는 분 값이 메시지에 실제로 있음. 확인 전에는 그 값을 조건에 넣지 않음 | 근거 없는 되묻기 |
| 이동수단 (`travel_mode`) | LLM 스키마에 없음. 두 경로 모두 규칙(`travel_modes.fields_from`)이 정함: 차로·운전·택시 → 자차, 걸어서·도보 → 도보, 마지막에 말한 수단이 우선("차 말고 걸어서" → 도보). 버스·지하철·자전거는 미지원 표시만 남김. 수단 단어만 있는 출발지("차")는 거부 | "차로 갈게요"의 "차"를 출발지로, "차 말고 걸어서"를 장소명으로 |

검증을 통과한 LLM 값만 적용하고, 규칙이 같은 문장을 다시 해석해 덮어쓰지 않습니다(2026-11-24 변경, 이전 정책은 규칙 우선). 이동수단은 처음부터 규칙이 맡는 필드라 이 정책과 겹치지 않습니다(단어가 적고 명시적이어서 LLM이 더할 정보가 없음, 2026-11-26). 예외는 위 표의 '보여준 후보 없음' 한 가지로, LLM 판단이 아무 값도 남기지 않았을 때 빈칸만 채우며 LLM 값을 덮어쓰지 않습니다. 이번 턴에 바뀐 필드만 갱신하므로 출발지를 바꿔도 기관 종류·시각·이동시간은 유지됩니다. 규칙 추출은 LLM 키가 없거나 호출이 실패했을 때만 쓰며, 명시값만 뽑고 애매하면 비워 둔 채 묻습니다. 시간 확인 질문은 코드가 만듭니다("차로 최대 20분이라는 뜻인가요, 20분 뒤 출발한다는 뜻인가요, 아니면 둘 다인가요?"). "차로"는 이동수단을 따라 "걸어서"로 바뀌고, 수단이 아직 없으면 "최대 20분 이동"으로 묻습니다. 날짜 계산은 LLM 경로와 규칙 경로가 같은 함수(`_resolve_departure`)를 써서, 자정·지난 시각·오전·오후 생략 처리가 두 경로에서 같습니다.

| 시각 표현 | 처리 |
|---|---|
| 오전·오후 없는 1~11시 | 오늘 중 가장 가까운 미래 시각 (14시에 "9시" → 21시) |
| 자정, 밤 12시 | 다음 날 00:00 (알림 없음) |
| 이미 지난 시각 | 내일 같은 시각 + 응답 알림. 10분 이내 과거는 오늘로 유지 |

### 7.4 평가

`backend/scripts/eval_analysis.py`가 `eval_cases.json`의 53건(구현 전에 고정한 홀드아웃 22건 포함)을 분석 단계만 실행해 채점합니다. 외부 API는 호출하지 않고 기준 시각을 고정합니다.

| 모드 | 의미 | 개편 전 | 개편 후 |
|---|---|---|---|
| `rules` | 규칙만 | 16/31 (규칙 보완 전) | 53/53 |
| `llm` | LLM + 검증 + 규칙 (11/23 기준 운영 경로) | 48/53 | 53/53, 홀드아웃 22/22 |
| `llm-only` | LLM + 검증, 규칙 없음 | 20/53 | 52/53, 홀드아웃 22/22 |

11/24 개편 후 `llm` 모드는 LLM 판단 + 코드 검증(운영 경로)이며 재측정이 필요합니다.

2026-11-26 이동수단 케이스 8건(`group: travel_mode`)을 더해 89건이 되었습니다. `rules` 89/89, `llm` 79/89(이동수단 8/8, 홀드아웃 39/41). `llm` 실패 10건(근처 출발지, 시간 질문 답, 후속 시각 변경 등)은 이동수단 프롬프트 문구를 뺀 이전 프롬프트로 같은 케이스를 2회씩 다시 돌려도 실패해, 이번 변경과 무관한 기존 문제로 남겨 둡니다. 대표 대화 7건(`group: dialogue`)을 추가해 직전 질문·후보·확인 중인 시간 값을 함께 전달합니다. 

2026-11-25: 결과 후 진료과만 바꾸는 후속 질문 5건과 진료과 추출 10건을 구현 전에 홀드아웃으로 고정했습니다(총 77건). 같은 날 첫 화면 단어 하나 답변 4건을 추가했습니다(총 81건). `rules` 모드 81/81, `llm` 모드 72/81(진료과 10/10, 단어 하나 출발지 6/6). `llm` 실패는 대부분 11/24 정책 변경 뒤 드러난 기존 건이며 실행마다 1~3건 변동합니다.

근거 파일: `docs/evidence/eval-analysis-llm.json`, `docs/evidence/eval-analysis-llm-only.json`. 평가 세트·규칙·홀드아웃을 같은 사람이 만들었으므로 일반화 성능을 보장하지 않습니다. 실사용 대화에서 실패 문장을 모아 평가 세트를 늘립니다(`docs/06_실사용_테스트_시나리오.md`).

## 8. 심화 구조

F3020~F3023(이상 징후 판단, Planner·Worker 분리, RAG Tool, 캘린더 Tool)은 적용하지 않았습니다.
