"""LLM boundary for structured request analysis and Tool-selection smoke tests."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Mapping, Protocol, Sequence

from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from ..config import Settings
from ..tools import ToolRegistry
from .departments import ANY, STANDARD


FIELD_LABELS = {
    "origin": "출발지",
    "institution_type": "기관 종류(병원 또는 약국)",
    "departure_at": "출발 날짜와 시각",
    "max_travel_seconds": "최대 이동시간",
    "department": "진료과",
    "travel_mode": "이동수단(자차 또는 도보)",
}

Department = Literal[STANDARD + (ANY,)]  # type: ignore[valid-type]


class DepartureSpec(BaseModel):
    """Departure as stated by the user. Code turns this into a datetime."""

    kind: Literal["now", "clock", "relative"] = Field(
        description="now: 지금·바로 출발. clock: 시각을 말함. relative: 'N분 뒤'처럼 기준 시각에서 미룸",
    )
    day: Literal["today", "tomorrow", "day_after"] | None = Field(
        default=None,
        description="사용자가 날짜를 말했을 때만. 오늘/내일/모레. 말하지 않았으면 null",
    )
    hour: int | None = Field(
        default=None,
        ge=0,
        le=23,
        description="24시간제 시. 오후 6시 → 18, 저녁 7시 → 19, 밤 11시 → 23, 자정·밤 12시 → 0, 정오 → 12",
    )
    minute: int | None = Field(default=None, ge=0, le=59, description="분. '반'은 30")
    am_pm_stated: bool = Field(
        default=False,
        description="오전·오후·아침·저녁·밤·새벽·낮·자정·정오 또는 13시 이상처럼 오전/오후가 분명하면 true",
    )
    offset_minutes: int | None = Field(
        default=None, ge=1, le=1440, description="relative일 때 미루는 분"
    )


class TravelLimit(BaseModel):
    kind: Literal["minutes", "no_limit"] = Field(
        description="minutes: 'N분 안에'처럼 상한을 말함. no_limit: 이동시간은 상관없다고 말함",
    )
    minutes: int | None = Field(
        default=None, ge=1, le=600, description="minutes일 때 분 단위. 한 시간 → 60"
    )


TurnRole = Literal["conditions", "select_origin", "reset_origin", "unclear_time", "help", "other"]


class RequestAnalysis(BaseModel):
    turn_role: TurnRole = Field(
        default="conditions",
        description=(
            "이번 메시지가 대화에서 맡은 역할. "
            "conditions: 새 검색이거나 조건을 추가·변경함. "
            "select_origin: 직전에 보여준 출발지 후보 중 하나 이상을 가리킴. "
            "reset_origin: 정한 출발지를 취소하거나 다시 정하겠다고 함. "
            "unclear_time: 시간 표현이 이동시간 상한인지 출발 지연인지 알 수 없음. "
            "help: 사용법 질문. other: 방문 계획과 무관"
        ),
    )
    selected_choices: list[int] = Field(
        default_factory=list,
        description=(
            "select_origin일 때 사용자가 가리킨 후보 번호. 이름 일부나 주소의 지역으로 가리켜도 "
            "해당하는 번호를 적는다. 해당하는 후보가 여러 곳이면 모두 적는다"
        ),
    )
    unclear_durations: list[int] = Field(
        default_factory=list,
        description="unclear_time일 때 역할이 불분명한 분 값을 메시지에 나온 순서대로. 한 시간 → 60",
    )
    origin_place: str | None = Field(
        default=None,
        description=(
            "사용자가 이번 메시지에서 새로 말한 출발 장소 이름만. 메시지에 쓰인 그대로 복사. "
            "'에서', 시간, 기관 종류, 이동시간, 요청 문장은 넣지 않는다. "
            "집·회사·여기처럼 위치를 특정할 수 없는 말이나 '창원 권역 내'처럼 범위를 뜻하는 말은 출발지가 아니다. "
            "병원·약국이나 내과·치과 같은 기관 종류·진료과명만으로는 출발지가 아니다. "
            "이번 메시지에 출발지가 없으면 null"
        ),
    )
    institution_type: Literal["hospital", "pharmacy"] | None = Field(
        default=None,
        description="찾는 목적지 종류. 진료과·응급실은 hospital, 약 사러·처방약은 pharmacy. 'A 말고 B'면 B",
    )
    department: Department | None = Field(  # type: ignore[valid-type]
        default=None,
        description=(
            "이번 메시지에서 말한 병원 진료과의 표준 이름. 소아과 → 소아청소년과, 비뇨기과 → 비뇨의학과, "
            "정신과 → 정신건강의학과, 치과 세부과목은 치과, 한방은 한의원. 'A 말고 B'면 B. "
            "아직 확인 중인 항목이 진료과이고 상관없다고 답했을 때만 any. "
            "이동시간이 상관없다는 말은 any가 아니다. 진료과를 말하지 않았으면 null"
        ),
    )
    departure: DepartureSpec | None = Field(
        default=None, description="이번 메시지에서 출발 시점을 말했을 때만"
    )
    travel_limit: TravelLimit | None = Field(
        default=None, description="이번 메시지에서 이동시간 상한을 말했을 때만"
    )
    is_public_holiday: bool | None = Field(
        default=None, description="사용자가 공휴일이라고 말했을 때만 true"
    )
    reason: str = Field(description="추출 근거를 한 문장으로")


class Analyzer(Protocol):
    def analyze(
        self,
        message: str,
        *,
        previous: Mapping[str, Any],
        now: datetime,
        awaiting: Sequence[str] = (),
        dialogue: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...


ANALYSIS_INSTRUCTIONS = """\
너는 야간·휴일 병원·약국 방문 계획 서비스의 대화 분석기다.
직전 질문, 보여준 후보, 이미 정한 조건을 보고 최신 메시지가 대화에서 어떤 역할인지 판단하고,
이번 턴에 새로 말하거나 바꾼 조건만 추출한다.

역할 판단
- 직전에 출발지 후보를 보여줬고 사용자가 그중 하나를 이름 일부, 지역, 번호로 가리키면 select_origin이다.
  후보 주소의 시·군·구와 사용자가 말한 지역을 비교한다. 해당 후보가 여러 곳이면 모두 적는다.
  이때 origin_place는 null이다. 후보에 없는 다른 장소를 말하면 conditions로 origin_place를 적는다.
- '직전에 보여준 출발지 후보'가 프롬프트에 없으면 select_origin을 쓰지 않는다. selected_choices는 빈 목록이다.
  이때 장소 이름 하나만 보낸 메시지는 그 장소를 origin_place에 적는 conditions다.
- 출발지를 바꾸겠다는 뜻만 있고 새 장소가 없으면 reset_origin, origin_place는 null.
  새 장소까지 말했으면 conditions로 그 장소를 origin_place에 적는다.
- 분 단위 시간이 이동시간 상한인지 출발까지 남은 시간인지 메시지와 직전 질문으로 가릴 수 없으면 unclear_time이다.
  '최대', '안에', '이내', '뒤', '후' 같은 표지가 있으면 분명한 것이다.
  직전 질문이 시간의 뜻을 물었고 사용자가 '둘 다', '출발만', '이동시간이야'처럼 답하면 그 답에 맞춰
  travel_limit과 departure(relative)를 채우고 conditions로 둔다.
- 한 메시지에 여러 조건이 섞여 있으면 모두 추출한다.
- 이미 결과를 안내한 뒤 조건 하나만 바꾸는 말은 conditions이고, 바뀐 항목만 적는다.
  보여준 출발지 후보가 없으면 select_origin이 아니다.

추출 규칙
- 메시지에 없는 값은 만들지 않는다. 이미 정한 조건을 다시 적지 않는다. 바뀌지 않은 항목은 null.
- 출발지를 바꿔도 기관 종류·시각·이동시간은 다시 적지 않는다. 코드가 기존 값을 유지한다.
- 진료과를 말하면 department에 표준 이름을 적고 institution_type은 hospital이다.
- '이동시간은 상관없다'처럼 시간·거리에 대한 '상관없다'는 travel_limit no_limit이다.
  department any는 아직 확인 중인 항목에 진료과가 있고 그 질문에 상관없다고 답했을 때만 쓴다.
- 날짜와 시각을 계산하지 않는다. 사용자가 말한 시·분·날짜 단어만 구성요소로 적는다.
- 직전 질문이 한 항목만 물었고 사용자가 짧게 답하면 그 항목으로 해석한다.
- 이동수단(차로·걸어서·버스 등)은 코드가 따로 읽는다. 이동수단만 말한 답('걸어서 갈게요')은 conditions이고
  다른 항목은 모두 null이다. '차로', '걸어서' 같은 말을 출발지로 적지 않는다.

예시 (실제 검증 문장과 다른 문장)
- 보여준 후보 없음 / '광주송정역' → conditions, origin_place '광주송정역', selected_choices []
- 후보: 1번 해운대해수욕장(부산 해운대구), 2번 해운대온천(경북 울진군) / 메시지 '부산이요' → select_origin [1]
- 후보: 1번 중앙공원(대전 서구), 2번 중앙공원(대전 유성구), 3번 중앙공원(광주 서구) / '대전' → select_origin [1, 2]
- 정한 출발지 있음 / '아까 그 역은 빼고 출발 장소 새로 할게' → reset_origin
- 정한 출발지 있음 / '출발은 수원역으로 바꿀래' → conditions, origin_place '수원역'
- 직전 질문: 이동시간 상한과 출발 시각 / '15분 15분' → unclear_time [15, 15]
- 직전 질문: '최대 15분이라는 뜻인가요, 15분 뒤 출발한다는 뜻인가요, 아니면 둘 다인가요?' / '둘 다' → travel_limit 15, departure relative 15
- 정한 조건과 안내한 결과 있음 / '그럼 안과로 다시 볼래' → conditions, hospital, department 안과, origin_place null
- 확인 중인 항목: 진료과 / '과는 아무거나 좋아' → conditions, department any, travel_limit null
- 정한 조건과 안내한 결과 있음 / '이동은 40분까지 괜찮아' → conditions, minutes 40만
- '김포공항에서 새벽 1시 40분에 약국 25분 이내' → origin_place '김포공항', pharmacy, clock hour 1 minute 40 am_pm_stated true, minutes 25
"""


CONTEXT_FIELDS = (
    "origin_query", "origin_name", "origin_address", "institution_type", "department",
    "departure_at", "max_travel_seconds", "travel_mode",
)


class OpenAIAnalyzer:
    def __init__(self, settings: Settings, *, model: Any | None = None) -> None:
        self.settings = settings
        self.model = model or ChatOpenAI(
            model=settings.openai_model,
            api_key=settings.openai_api_key,
            temperature=0,
            timeout=settings.upstream_timeout_seconds,
            max_retries=1,
        )

    @staticmethod
    def build_prompt(
        message: str,
        *,
        previous: Mapping[str, Any],
        now: datetime,
        awaiting: Sequence[str] = (),
        dialogue: Mapping[str, Any] | None = None,
    ) -> str:
        dialogue = dialogue or {}
        context = {
            key: (value.isoformat() if isinstance(value, datetime) else value)
            for key, value in previous.items()
            if key in CONTEXT_FIELDS and value is not None
        }
        asked = ", ".join(FIELD_LABELS.get(field, field) for field in awaiting) or "없음"
        lines = [
            ANALYSIS_INSTRUCTIONS,
            f"현재 시각(Asia/Seoul): {now.strftime('%Y-%m-%d %H:%M')} ({'월화수목금토일'[now.weekday()]}요일)",
            f"이미 정한 조건: {context or '없음'}",
            f"아직 확인 중인 항목: {asked}",
        ]
        question = str(dialogue.get("last_question") or "").strip()
        lines.append(f"직전 질문 원문: {question[:600] if question else '없음'}")
        choices = dialogue.get("origin_choices") or []
        if choices:
            lines.append("직전에 보여준 출발지 후보:")
            lines.extend(
                f"{index}번. {place.get('name')} ({place.get('address')})"
                for index, place in enumerate(choices, 1)
            )
        durations = dialogue.get("pending_durations") or []
        if durations:
            lines.append(
                "뜻을 확인 중인 시간 값(분, 순서대로 이동시간 후보, 출발 지연 후보): "
                + ", ".join(str(value) for value in durations)
            )
        lines.append(f"최신 메시지: {message}")
        return "\n".join(lines)

    def analyze(
        self,
        message: str,
        *,
        previous: Mapping[str, Any],
        now: datetime,
        awaiting: Sequence[str] = (),
        dialogue: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        structured = self.model.with_structured_output(RequestAnalysis)
        prompt = self.build_prompt(
            message, previous=previous, now=now, awaiting=awaiting, dialogue=dialogue
        )
        result = structured.invoke(prompt)
        if isinstance(result, BaseModel):
            return result.model_dump()
        if isinstance(result, dict):
            return result
        raise TypeError("Structured LLM analysis returned an unsupported value")

    def probe(self, message: str, registry: ToolRegistry) -> dict[str, Any]:
        """Invoke the model with registered Tool schemas and expose only safe evidence."""

        bound = self.model.bind_tools(registry.llm_definitions(), tool_choice="auto")
        response = bound.invoke(message)
        tool_calls = []
        for call in getattr(response, "tool_calls", []) or []:
            tool_calls.append(
                {
                    "name": call.get("name"),
                    "args": call.get("args", {}),
                }
            )
        content = getattr(response, "content", "")
        if not isinstance(content, str):
            content = str(content)
        return {"answer": content, "tool_calls": tool_calls}
