"""LangGraph execution flow for F3005-F3011."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from functools import wraps
from time import perf_counter
from uuid import uuid4
from typing import Any, Callable, Mapping

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from ..config import Settings
from ..events import EventBus, EventPublisher, EventType, ExecutionEvent
from ..services.availability import OpeningInterval, evaluate_visit
from ..tools import ToolRegistry, ToolResult, build_registry
from . import departments
from .llm import Analyzer, OpenAIAnalyzer
from .parsing import (
    MAX_TRAVEL_MINUTES,
    SEOUL,
    ambiguous_time_pair,
    extract_explicit_fields,
    interpret_llm_turn,
    requests_origin_reset,
    time_choice_fields,
)
from .state import PlannerState


MEDICAL_NOTICE = (
    "공개 운영시간과 예상 이동시간을 바탕으로 한 방문 안내입니다. "
    "실제 운영 및 접수 여부는 방문 전 기관에 확인해 주세요. "
    "이 서비스는 전문가의 의료 상담을 대신하지 않습니다."
)

MISSING_LABELS = {
    "origin": "출발지",
    "institution_type": "기관 종류(병원 또는 약국)",
    "departure_at": "출발 날짜와 시각(생략하면 지금 출발)",
    "max_travel_seconds": "최대 이동시간",
}
ORIGIN_DETAILS = ("origin_longitude", "origin_latitude", "origin_name", "origin_address", "origin_place_id")

# Department buttons (decision 2026-11-25). Straight-line distance at this
# speed is a lower bound of the drive, so it only rules out places that cannot
# be reached; the buttons are confirmed with real routes.
ASSUMED_SPEED_KMH = 60
# Up to this many reachable-looking places, route all of them; above it, route
# only the nearest place per department (and the next one if that fails).
ROUTE_ALL_THRESHOLD = 5
ROUTE_TRIES_PER_DEPARTMENT = 2
MAX_DEPARTMENT_BUTTONS = 8
TRAVEL_REPLIES = [
    {"label": "15분", "value": "최대 15분"},
    {"label": "30분", "value": "최대 30분"},
    {"label": "1시간", "value": "최대 1시간"},
    {"label": "상관없음", "value": "이동시간은 상관없음"},
]
ANY_DEPARTMENT_REPLY = {"label": "상관없음", "value": "상관없음"}


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(SEOUL) if value.tzinfo else value.replace(tzinfo=SEOUL)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(SEOUL) if parsed.tzinfo else parsed.replace(tzinfo=SEOUL)
    return None


def _cache_key(name: str, arguments: Mapping[str, Any]) -> str:
    return json.dumps(
        {"name": name, "arguments": arguments},
        ensure_ascii=False,
        sort_keys=True,
        default=lambda value: value.isoformat() if isinstance(value, datetime) else str(value),
        separators=(",", ":"),
    )


def _candidate_basis(request: Mapping[str, Any]) -> str:
    return json.dumps(
        {
            "longitude": request.get("origin_longitude"),
            "latitude": request.get("origin_latitude"),
            "institution_type": request.get("institution_type"),
            "department": request.get("department"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _needs_department(request: Mapping[str, Any]) -> bool:
    return request.get("institution_type") == "hospital" and not request.get("department")


def _straight_km(request: Mapping[str, Any], place: Mapping[str, Any]) -> float | None:
    try:
        lon1, lat1 = math.radians(request["origin_longitude"]), math.radians(request["origin_latitude"])
        lon2, lat2 = math.radians(place["longitude"]), math.radians(place["latitude"])
    except (KeyError, TypeError):
        return None
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def _missing_fields(request: Mapping[str, Any]) -> list[str]:
    missing: list[str] = []
    if not (
        request.get("origin_query")
        or (
            request.get("origin_longitude") is not None
            and request.get("origin_latitude") is not None
        )
    ):
        missing.append("origin")
    for field in ("institution_type", "departure_at", "max_travel_seconds"):
        if request.get(field) is None:
            missing.append(field)
    return missing


def _format_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "확인 불가"
    minutes, remainder = divmod(max(0, seconds), 60)
    if minutes and remainder:
        return f"{minutes}분 {remainder}초"
    if minutes:
        return f"{minutes}분"
    return f"{remainder}초"


def _format_datetime(value: Any) -> str:
    parsed = _datetime(value)
    return parsed.strftime("%Y-%m-%d %H:%M:%S") if parsed else "확인 불가"


def _origin_choice(reply: str, choices: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Return the matching displayed choices, or None for a new search."""
    label = re.sub(r"(?:이에요|예요|이요|요)?[.!]?$", "", reply.strip()).strip()
    number = re.fullmatch(r"([0-9]+)\s*번?", label)
    if number:
        for index, place in enumerate(choices, 1):
            if number[1].lstrip("0") == str(index):
                return [place]
        return choices
    if label in {"네", "예", "응", "아니", "아니오", "아무거나", "모르겠어", "잘 모르겠어"}:
        return choices
    compact = "".join(label.split())
    matches = [
        item for item in choices
        if compact and compact in ("".join(item[key].split()) for key in ("name", "address"))
    ]
    if matches:
        return matches
    if len(compact) >= 2:
        matches = [
            item for item in choices
            if compact in "".join(item["name"].split()) or _matches_region(label, item["address"])
        ]
    return matches or None


def _numbered_choice(reply: str, choices: list[dict[str, Any]]) -> list[int] | None:
    """Return the displayed number in a reply such as ``2번이요``; None otherwise."""
    if not choices:
        return None
    match = re.fullmatch(r"\s*([0-9]{1,2})\s*번?\s*(?:이에요|이요|요|으로|으로요|할게요?)?[.!]?\s*", reply)
    if not match:
        return None
    index = int(match[1])
    # An out-of-range number re-asks the same candidates.
    return [index] if 1 <= index <= len(choices) else []


def _time_question(minutes: list[int]) -> str:
    if len(minutes) == 1:
        value = min(minutes[0], MAX_TRAVEL_MINUTES)
        return f"차로 최대 {value}분이라는 뜻인가요, {minutes[0]}분 뒤 출발한다는 뜻인가요?"
    limit, delay = min(minutes[0], MAX_TRAVEL_MINUTES), minutes[1]
    both = "둘 다" if limit == delay else f"둘 다({delay}분 뒤 출발해서 차로 최대 {limit}분)"
    return (
        f"차로 최대 {limit}분이라는 뜻인가요, {delay}분 뒤 출발한다는 뜻인가요, "
        f"아니면 {both}인가요?"
    )


def _matches_region(label: str, address: str) -> bool:
    # Match administrative components, so e.g. 창원시 matches 창원 but 창원로 does not.
    regions = set()
    for word in address.split():
        if word.endswith(("로", "길")) or word[0].isdigit():
            break
        regions.add(word)
        regions.add(re.sub(r"(?:특별자치도|특별자치시|광역시|특별시|[시군구읍면동리도])$", "", word))
    return all(token in regions for token in label.split())


def _ask_origin(query: str, choices: list[dict[str, Any]], request: Mapping[str, Any]) -> dict[str, Any]:
    options = "\n".join(
        f"{index}번. {item['name']} ({item['address']})"
        for index, item in enumerate(choices, 1)
    )
    return {
        "origin_choices": choices,
        "missing_fields": ["origin", *[f for f in _missing_fields(request) if f != "origin"]],
        "clarification": (
            f"‘{query}’ 검색 결과 중 어디에서 출발하시나요?\n"
            f"{options}\n번호, 장소명 또는 지역명으로 답해 주세요. 다른 곳이면 정확한 출발지를 알려 주세요."
        ),
    }


def _set_origin(request: dict[str, Any], place: Mapping[str, Any]) -> None:
    request.update(
        origin_name=place.get("name") or request.get("origin_query"),
        origin_place_id=place.get("place_id"),
        origin_address=place.get("address"),
        origin_longitude=place["longitude"],
        origin_latitude=place["latitude"],
    )


class PlannerAgent:
    def __init__(
        self,
        settings: Settings,
        *,
        registry: ToolRegistry | None = None,
        analyzer: Analyzer | None = None,
        checkpointer: InMemorySaver | None = None,
        now: Any | None = None,
        publisher: EventPublisher | None = None,
    ) -> None:
        self.settings = settings
        # The planner only publishes. Without an injected publisher it uses a
        # bus with no subscribers, so it never depends on a storage backend.
        self.publisher: EventPublisher = publisher or EventBus()
        self.registry = registry or build_registry(settings)
        self.now = now or (lambda: datetime.now(SEOUL))
        self.analyzer = analyzer
        if self.analyzer is None and settings.openai_api_key and settings.openai_model:
            self.analyzer = OpenAIAnalyzer(settings)

        graph = StateGraph(PlannerState)
        graph.add_node(
            "analyze_request",
            self._stage_node("analyze_request", self._analyze_request),
        )
        graph.add_node("build_plan", self._stage_node("build_plan", self._build_plan))
        graph.add_node(
            "execute_tools",
            self._stage_node("execute_tools", self._execute_tools),
        )
        graph.add_node(
            "judge_constraints",
            self._stage_node("judge_constraints", self._judge_constraints),
        )
        graph.add_node("replan", self._stage_node("replan", self._replan))
        graph.add_node(
            "generate_response",
            self._stage_node("generate_response", self._generate_response),
        )
        graph.add_edge(START, "analyze_request")
        graph.add_edge("analyze_request", "build_plan")
        graph.add_edge("build_plan", "execute_tools")
        graph.add_edge("execute_tools", "judge_constraints")
        graph.add_conditional_edges(
            "judge_constraints",
            self._after_judgment,
            {"replan": "replan", "respond": "generate_response"},
        )
        graph.add_edge("replan", "execute_tools")
        graph.add_edge("generate_response", END)
        self.graph = graph.compile(checkpointer=checkpointer or InMemorySaver())

    def _log(
        self,
        state: Mapping[str, Any],
        *,
        event_type: str,
        stage: str,
        payload: Mapping[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        try:
            self.publisher.publish(
                ExecutionEvent.create(
                    session_id=str(state.get("session_id") or "unknown"),
                    request_id=state.get("request_id") or None,
                    event_type=event_type,
                    stage=stage,
                    payload=payload,
                    duration_ms=duration_ms,
                )
            )
        except Exception:
            # Observability must never change the planning outcome.
            return

    def _stage_node(
        self,
        stage: str,
        handler: Callable[[PlannerState], dict[str, Any]],
    ) -> Callable[[PlannerState], dict[str, Any]]:
        """Wrap a graph node with balanced enter/exit events and elapsed time."""

        @wraps(handler)
        def wrapped(state: PlannerState) -> dict[str, Any]:
            self._log(state, event_type=EventType.STAGE_ENTERED, stage=stage)
            started = perf_counter()
            try:
                update = handler(state)
            except Exception as error:
                self._log(
                    state,
                    event_type=EventType.STAGE_EXITED,
                    stage=stage,
                    payload={"status": "failed", "error_type": type(error).__name__},
                    duration_ms=int((perf_counter() - started) * 1000),
                )
                raise
            self._log(
                state,
                event_type=EventType.STAGE_EXITED,
                stage=stage,
                payload={"status": "completed"},
                duration_ms=int((perf_counter() - started) * 1000),
            )
            return update

        return wrapped

    def _rule_turn(
        self,
        message: str,
        *,
        state: PlannerState,
        previous: Mapping[str, Any],
        current: datetime,
    ) -> dict[str, Any]:
        """Emergency path used only when the LLM is absent or fails.

        It extracts explicit values and asks instead of guessing, so a slow or
        failing model never fills an uncertain value.
        """

        choices = state.get("origin_choices") or []
        pending = list(state.get("pending_time_pair") or [])
        awaiting = list(state.get("missing_fields") or [])
        turn: dict[str, Any] = {"role": "conditions", "fields": {}, "choices": [], "unclear_durations": [], "rejected": []}
        if requests_origin_reset(message):
            turn["role"] = "reset_origin"
            return turn
        new_pair = ambiguous_time_pair(message)
        if pending and not new_pair:
            fields = extract_explicit_fields(message, previous=previous, now=current, awaiting=[])
            confirmed = time_choice_fields(message, pending, current)
            if confirmed:
                fields.pop("origin_query", None)
                fields.update(confirmed)
            if "max_travel_seconds" in fields or "departure_at" in fields:
                turn["fields"] = fields
            else:
                turn.update(role="unclear_time", unclear_durations=pending, fields=fields)
            return turn
        if choices and not new_pair:
            matches = _origin_choice(message, choices)
            if matches is not None:
                turn["role"] = "select_origin"
                turn["choices"] = [choices.index(item) + 1 for item in matches]
                return turn
            # Accept a newly specified place name even without "에서".
            previous = {k: v for k, v in previous.items() if k != "origin_query"}
        fields = extract_explicit_fields(
            message, previous=previous, now=current, awaiting=[] if new_pair else awaiting
        )
        if new_pair:
            fields.pop("max_travel_seconds", None)
            fields.pop("departure_at", None)
            fields.pop("departure_rolled_over", None)
            turn.update(role="unclear_time", unclear_durations=new_pair)
        turn["fields"] = fields
        return turn

    def _analyze_request(self, state: PlannerState) -> dict[str, Any]:
        message = str(state.get("user_message") or "").strip()
        previous = dict(state.get("parsed_request") or {})
        current = self.now().astimezone(SEOUL)
        merged = dict(previous)
        # The tomorrow-assumption notice belongs to the turn that made it.
        merged.pop("departure_rolled_over", None)
        choices = list(state.get("origin_choices") or [])
        pending = list(state.get("pending_time_pair") or [])
        has_origin = "origin" not in _missing_fields(previous)
        analysis_error: str | None = None
        raw_reason = ""

        turn: dict[str, Any] | None = None
        number = _numbered_choice(message, choices)
        if number is not None:
            # "2번" needs no model call: the number names a displayed candidate.
            analysis_source = "choice_number"
            turn = {"role": "select_origin", "fields": {}, "choices": number, "unclear_durations": [], "rejected": []}
        elif self.analyzer is not None:
            try:
                raw_analysis = self.analyzer.analyze(
                    message,
                    previous=previous,
                    now=current,
                    awaiting=list(state.get("missing_fields") or []),
                    dialogue={
                        "last_question": state.get("clarification") or "",
                        "origin_choices": choices,
                        "pending_durations": pending,
                    },
                )
                turn = interpret_llm_turn(
                    raw_analysis,
                    message,
                    previous=previous,
                    now=current,
                    choice_count=len(choices),
                    pending_minutes=pending,
                    has_origin=has_origin,
                    awaiting=list(state.get("missing_fields") or []),
                )
                analysis_source = "llm"
                raw_reason = str(raw_analysis.get("reason") or "")
            except Exception as error:
                analysis_source = "rules_fallback"
                # Exception type only (e.g. AuthenticationError); never the message,
                # which may echo request details.
                analysis_error = type(error).__name__
        else:
            analysis_source = "rules"
        if turn is None:
            turn = self._rule_turn(message, state=state, previous=previous, current=current)

        role = turn["role"]
        fields = dict(turn["fields"])
        clarification = ""
        reason = raw_reason or "명시된 장소·기관·시간·이동 상한을 추출했습니다."
        if analysis_source == "rules_fallback":
            reason = "LLM 분석 실패 후 명시값 규칙으로 안전하게 분석했습니다."
        next_choices: list[dict[str, Any]] = []
        next_pending: list[int] = []
        selected: dict[str, Any] | None = None

        if role == "reset_origin" and not fields.get("origin_query"):
            for key in ("origin_query", *ORIGIN_DETAILS):
                merged.pop(key, None)
            fields.pop("origin_query", None)
            clarification = "새로 어디에서 출발할까요? 역 이름이나 주소를 알려 주세요."
            reason = "출발지만 다시 정하려는 요청이어서 새 출발지를 묻습니다."
        elif role == "select_origin" and choices:
            picked = [choices[index - 1] for index in turn["choices"] if 1 <= index <= len(choices)]
            if len(picked) == 1:
                selected = picked[0]
                reason = "앞서 안내한 후보 중 사용자가 가리킨 출발지를 선택했습니다."
            else:
                # Several (or none) still match: ask again among those only.
                next_choices = picked or choices
                reason = "가리킨 출발지 후보가 하나로 좁혀지지 않아 다시 확인합니다."
        elif choices and not fields.get("origin_query") and role != "reset_origin":
            # The origin question is still open; keep the candidates for the next reply.
            next_choices = choices

        if role == "unclear_time":
            next_pending = list(turn["unclear_durations"])
            clarification = _time_question(next_pending)
            reason = "시간 표현이 이동시간인지 출발 시각인지 불분명해 확인합니다."

        if fields.get("origin_query") and fields["origin_query"] != previous.get("origin_query"):
            for key in ORIGIN_DETAILS:
                merged.pop(key, None)
        merged.update(fields)
        if merged.get("institution_type") == "pharmacy":
            # Departments only filter hospitals; a pharmacy search drops it.
            merged.pop("department", None)
        if selected:
            merged["origin_query"] = selected["name"]
            _set_origin(merged, selected)

        # The representative browser flow intentionally omits a departure time.
        # When all other visit constraints are explicit, "갈 곳 찾아줘" means a
        # current-departure search; keep the choice deterministic and observable.
        if (
            not next_pending
            and merged.get("departure_at") is None
            and "origin" not in _missing_fields(merged)
            and merged.get("institution_type")
            and merged.get("max_travel_seconds") is not None
        ):
            merged["departure_at"] = current.replace(microsecond=0)
            merged["departure_was_defaulted"] = True
            reason = f"{reason} 출발 시각이 없어 현재 시각을 기본값으로 적용했습니다."
        elif "departure_at" in fields:
            merged["departure_was_defaulted"] = False

        next_basis = _candidate_basis(merged)
        keep_candidates = bool(state.get("candidates")) and next_basis == state.get(
            "candidate_basis"
        )
        update = {
            "parsed_request": merged,
            "analysis_source": analysis_source,
            "analysis_reason": reason,
            "plan": [],
            "missing_fields": ["origin"] if clarification and role == "reset_origin" else [],
            "origin_choices": next_choices,
            "pending_time_pair": next_pending,
            "candidates": list(state.get("candidates") or []) if keep_candidates else [],
            "candidate_basis": next_basis if keep_candidates else "",
            "candidate_index": 0,
            "current_candidate": {},
            "current_detail": {},
            "current_route": {},
            "visited_institution_ids": [],
            "replan_count": 0,
            "needs_replan": False,
            "exclusions": [],
            "selected_candidate": {},
            "tool_cache": dict(state.get("tool_cache") or {}),
            "tool_calls": [],
            "clarification": clarification,
            "quick_replies": [],
            "stop_reason": "",
            "final_answer": "",
            "error": "",
        }
        self._log(
            state,
            event_type=(
                EventType.LLM_DECISION
                if analysis_source == "llm"
                else EventType.ANALYSIS_COMPLETED
            ),
            stage="analyze_request",
            payload={
                "decision_maker": "llm" if analysis_source == "llm" else "rules",
                "source": analysis_source,
                "turn_role": role,
                "reason": reason,
                "extracted_fields": sorted(merged),
                "changed_fields": sorted(fields),
                "selected_origin": selected.get("name") if selected else None,
                "llm_error_type": analysis_error,
                # Field names only; the rejected values may echo user text.
                "llm_rejected_fields": turn["rejected"],
                "rule_filled_fields": turn.get("rule_filled", []),
            },
        )
        return update

    def _build_plan(self, state: PlannerState) -> dict[str, Any]:
        request = state.get("parsed_request") or {}
        missing = _missing_fields(request)
        plan: list[str] = []
        if request.get("origin_longitude") is None and request.get("origin_query"):
            plan.append("search_place")
        if not missing or missing == ["origin"]:
            plan.extend(
                [
                    "search_nearby_institutions",
                    "get_institution_detail",
                    "get_driving_route",
                    "evaluate_visit",
                ]
            )
        elif request.get("origin_query"):
            # Resolve an explicitly supplied place before asking only for the
            # remaining conditions. This is also the required Tool-selection path.
            plan = list(dict.fromkeys(plan))
        if state.get("clarification") or state.get("origin_choices"):
            plan = []
            if state.get("missing_fields"):
                missing = state["missing_fields"]
        self._log(
            state,
            event_type=EventType.PLAN_CREATED,
            stage="build_plan",
            payload={"steps": plan, "missing_fields": missing},
        )
        return {"plan": plan, "missing_fields": missing}

    def _invoke_tool(
        self,
        state: PlannerState,
        name: str,
        arguments: dict[str, Any],
        cache: dict[str, dict[str, Any]],
        calls: list[str],
    ) -> ToolResult:
        key = _cache_key(name, arguments)
        if key in cache:
            self._log(
                state,
                event_type=EventType.TOOL_CACHE_HIT,
                stage="execute_tools",
                payload={
                    "tool": name,
                    "arguments": arguments,
                    "ok": bool(cache[key].get("ok")),
                    "attempt": int(state.get("replan_count") or 0),
                },
            )
            calls.append(f"{name}:cache")
            return ToolResult.from_dict(cache[key])

        self._log(
            state,
            event_type=EventType.TOOL_REQUESTED,
            stage="execute_tools",
            payload={
                "tool": name,
                "arguments": arguments,
                "attempt": int(state.get("replan_count") or 0),
            },
        )
        started = perf_counter()
        result = self.registry.invoke(name, arguments)
        duration_ms = int((perf_counter() - started) * 1000)
        cache[key] = result.to_dict()
        calls.append(name)
        self._log(
            state,
            event_type=EventType.TOOL_RESPONDED,
            stage="execute_tools",
            payload={
                "tool": name,
                "ok": result.ok,
                "error_code": result.error.code if result.error else None,
                # Tool error messages are curated, upstream-free text.
                "error_message": result.error.message if result.error else None,
                "attempt": int(state.get("replan_count") or 0),
            },
            duration_ms=duration_ms,
        )
        return result

    @staticmethod
    def _detail_arguments(request: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
        departure = _datetime(request.get("departure_at"))
        arguments: dict[str, Any] = {
            "institution_id": candidate["institution_id"],
            "institution_type": request["institution_type"],
            "visit_date": departure.date().isoformat() if departure else "",
        }
        if request.get("is_public_holiday") is not None:
            arguments["is_public_holiday"] = request["is_public_holiday"]
        return arguments

    def _route_arguments(
        self, request: Mapping[str, Any], candidate: Mapping[str, Any], detail: Mapping[str, Any]
    ) -> dict[str, Any]:
        departure = _datetime(request.get("departure_at"))
        return {
            "origin": {
                "longitude": request["origin_longitude"],
                "latitude": request["origin_latitude"],
            },
            "destination": {
                "longitude": detail.get("longitude") or candidate.get("longitude"),
                "latitude": detail.get("latitude") or candidate.get("latitude"),
            },
            "departure_at": departure.isoformat() if departure else "",
        }

    def _ask_department(
        self,
        state: PlannerState,
        request: Mapping[str, Any],
        candidates: list[dict[str, Any]],
        cache: dict[str, dict[str, Any]],
        calls: list[str],
    ) -> dict[str, Any]:
        """Offer the departments a reachable, open hospital has, as answer buttons.

        1. Drop places too far even in a straight line at ASSUMED_SPEED_KMH.
        2. Read each remaining detail (departments and hours) and keep places
           open on arrival under that straight-line estimate.
        3. Confirm with real routes: all places when few, otherwise the nearest
           one or two per department. A hospital serving several departments
           is routed once (Tool cache).
        """

        departure = _datetime(request.get("departure_at"))
        limit = int(request["max_travel_seconds"])
        reach_km = limit / 3600 * ASSUMED_SPEED_KMH
        estimated: list[tuple[float, dict[str, Any], dict[str, Any], set[str]]] = []
        for candidate in candidates:
            distance = _straight_km(request, candidate)
            if distance is None or distance > reach_km:
                continue
            detail_result = self._invoke_tool(
                state, "get_institution_detail", self._detail_arguments(request, candidate), cache, calls
            )
            if not detail_result.ok:
                continue
            detail = detail_result.data or {}
            offered = departments.offered(detail.get("departments"), candidate.get("duty_div_name"))
            if not offered:
                # Unknown departments are left out of the buttons; "상관없음" still finds them.
                continue
            guess = evaluate_visit(
                departure_at=departure,
                travel_duration_seconds=int(distance / ASSUMED_SPEED_KMH * 3600),
                max_travel_seconds=limit,
                opening_intervals=self._opening_intervals(detail),
            )
            if guess.eligible:
                estimated.append((distance, candidate, detail, offered))

        estimated.sort(key=lambda item: item[0])
        tries = len(estimated) if len(estimated) <= ROUTE_ALL_THRESHOLD else ROUTE_TRIES_PER_DEPARTMENT
        options: dict[str, int] = {}
        for name in departments.ordered(name for *_, offered in estimated for name in offered):
            serving = [item for item in estimated if name in item[3]][:tries]
            for _, candidate, detail, _ in serving:
                route_result = self._invoke_tool(
                    state, "get_driving_route", self._route_arguments(request, candidate, detail), cache, calls
                )
                if not route_result.ok:
                    continue
                duration = (route_result.data or {}).get("duration_seconds")
                decision = evaluate_visit(
                    departure_at=departure,
                    travel_duration_seconds=duration,
                    max_travel_seconds=limit,
                    opening_intervals=self._opening_intervals(detail),
                )
                if decision.eligible and duration is not None:
                    options[name] = min(options.get(name, duration), int(duration))
                    break

        ranked = sorted(options.items(), key=lambda item: item[1])[:MAX_DEPARTMENT_BUTTONS]
        replies = [
            {"label": f"{name} · {_format_seconds(seconds)}", "value": name}
            for name, seconds in ranked
        ] + [ANY_DEPARTMENT_REPLY]
        if ranked:
            listed = ", ".join(f"{name}({_format_seconds(seconds)})" for name, seconds in ranked)
            question = (
                "어느 진료과를 찾으세요? 지금 조건으로 문 연 곳에 갈 수 있는 진료과예요: "
                f"{listed}. 진료과가 상관없으면 '상관없음'을 골라 주세요."
            )
        else:
            question = (
                "지금 조건으로 진료과가 확인되는 병원을 찾지 못했어요. "
                "원하는 진료과를 직접 알려 주시거나 '상관없음'을 골라 주세요."
            )
        self._log(
            state,
            event_type=EventType.PLAN_CREATED,
            stage="execute_tools",
            payload={
                "steps": ["department_options"],
                "estimated_candidates": len(estimated),
                "route_all": len(estimated) <= ROUTE_ALL_THRESHOLD,
                "departments": [name for name, _ in ranked],
            },
        )
        return {
            "missing_fields": ["department"],
            "clarification": question,
            "quick_replies": replies,
        }

    def _execute_tools(self, state: PlannerState) -> dict[str, Any]:
        if state.get("clarification"):
            return {}
        request = dict(state.get("parsed_request") or {})
        if state.get("origin_choices"):
            return _ask_origin(request["origin_query"], state["origin_choices"], request)
        cache = dict(state.get("tool_cache") or {})
        calls = list(state.get("tool_calls") or [])
        update: dict[str, Any] = {
            "current_candidate": {},
            "current_detail": {},
            "current_route": {},
            "needs_replan": False,
        }

        if request.get("origin_longitude") is None or request.get("origin_latitude") is None:
            origin_query = str(request.get("origin_query") or "").strip()
            if not origin_query:
                labels = ", ".join(MISSING_LABELS[field] for field in _missing_fields(request))
                update.update(
                    {
                        "missing_fields": _missing_fields(request),
                        "clarification": (
                            f"계산하려면 {labels}을(를) 알려 주세요. "
                            "예: ‘창원중앙역에서 차로 20분 안에 갈 약국 찾아줘’."
                        ),
                    }
                )
                return update
            place_result = self._invoke_tool(
                state,
                "search_place",
                {"query": origin_query, "region_hint": None},
                cache,
                calls,
            )
            update.update({"tool_cache": cache, "tool_calls": calls})
            if (
                not place_result.ok
                and place_result.error is not None
                and place_result.error.code == "NO_RESULT"
            ):
                # A wrongly extracted or misspelled origin should not end the
                # conversation. Drop it so the next short reply can become the
                # origin, and keep every other condition the user already gave.
                for key in ("origin_query", *ORIGIN_DETAILS):
                    request.pop(key, None)
                missing = _missing_fields(request)
                others = [MISSING_LABELS[field] for field in missing if field != "origin"]
                question = (
                    f"‘{origin_query}’ 장소를 찾지 못했어요. "
                    "출발지를 역 이름이나 주소로 다시 알려 주세요."
                )
                if others:
                    question += f" {', '.join(others)}도 함께 알려 주시면 바로 계산할게요."
                update.update(
                    {
                        "parsed_request": request,
                        "missing_fields": missing,
                        "clarification": question,
                    }
                )
                return update
            if not place_result.ok:
                update["stop_reason"] = place_result.error.message if place_result.error else "장소 검색 실패"
                update["error"] = place_result.error.code if place_result.error else "PLACE_SEARCH_FAILED"
                return update
            place_data = place_result.data or {}
            places = list(place_data.get("candidates") or [])
            if place_data.get("ambiguous"):
                update.update(_ask_origin(origin_query, places[:3], request))
                return update
            _set_origin(request, places[0])
            update["parsed_request"] = request

        missing = _missing_fields(request)
        if missing:
            labels = ", ".join(MISSING_LABELS[field] for field in missing if field != "departure_at")
            question = f"{labels} 정보가 필요해요."
            origin = request.get("origin_query") or request.get("origin_name")
            if origin:
                question = f"입력하신 출발지({origin})를 기준으로 찾을게요. {question}"
            if "departure_at" in missing:
                question += " 출발 시각을 생략하면 지금 출발로 계산해요."
            update.update(
                {
                    "missing_fields": missing,
                    "clarification": question,
                    "tool_cache": cache,
                    "tool_calls": calls,
                }
            )
            if [field for field in missing if field != "departure_at"] == ["max_travel_seconds"]:
                update["quick_replies"] = TRAVEL_REPLIES
            return update

        candidates = list(state.get("candidates") or [])
        basis = _candidate_basis(request)
        if not candidates or state.get("candidate_basis") != basis:
            nearby_result = self._invoke_tool(
                state,
                "search_nearby_institutions",
                {
                    "longitude": request["origin_longitude"],
                    "latitude": request["origin_latitude"],
                    "institution_type": request["institution_type"],
                    "page": 1,
                },
                cache,
                calls,
            )
            if not nearby_result.ok:
                update.update(
                    {
                        "stop_reason": nearby_result.error.message if nearby_result.error else "후보 조회 실패",
                        "error": nearby_result.error.code if nearby_result.error else "CANDIDATE_SEARCH_FAILED",
                        "tool_cache": cache,
                        "tool_calls": calls,
                    }
                )
                return update
            candidates = list((nearby_result.data or {}).get("candidates") or [])
            update.update({"candidates": candidates, "candidate_basis": basis})

        if _needs_department(request):
            update.update(self._ask_department(state, request, candidates, cache, calls))
            update.update({"tool_cache": cache, "tool_calls": calls})
            return update

        visited = set(state.get("visited_institution_ids") or [])
        department = request.get("department")
        skipped = 0
        while True:
            candidate = next(
                (
                    item
                    for item in candidates
                    if str(item.get("institution_id") or "") not in visited
                ),
                None,
            )
            if candidate is None:
                stop_reason = "확인할 수 있는 새 후보가 남아 있지 않습니다."
                if skipped:
                    stop_reason = (
                        f"주변 후보 중 {department} 진료가 확인되는 기관이 더 없습니다"
                        f"(진료과가 달라 {skipped}곳 제외)."
                    )
                update.update(
                    {
                        "stop_reason": stop_reason,
                        "visited_institution_ids": sorted(visited),
                        "tool_cache": cache,
                        "tool_calls": calls,
                    }
                )
                return update
            detail_result = self._invoke_tool(
                state, "get_institution_detail", self._detail_arguments(request, candidate), cache, calls
            )
            if (
                department
                and department != departments.ANY
                and detail_result.ok
                and not departments.offers(
                    department,
                    (detail_result.data or {}).get("departments"),
                    candidate.get("duty_div_name"),
                )
            ):
                # A department mismatch is not a failed visit: skip it without
                # spending the replan budget. Unknown departments are skipped too.
                institution_id = str(candidate.get("institution_id") or "")
                visited.add(institution_id)
                skipped += 1
                self._log(
                    state,
                    event_type=EventType.CANDIDATE_EXCLUDED,
                    stage="execute_tools",
                    payload={
                        "institution_id": institution_id,
                        "name": candidate.get("name"),
                        "code": "DEPARTMENT_MISMATCH",
                        "reason": f"{department} 진료가 확인되지 않습니다.",
                        "attempt": int(state.get("replan_count") or 0),
                        "will_replan": False,
                    },
                )
                continue
            break
        if skipped:
            update["visited_institution_ids"] = sorted(visited)

        update.update(
            {
                "current_candidate": candidate,
                "current_detail": detail_result.to_dict(),
                "tool_cache": cache,
                "tool_calls": calls,
            }
        )
        if not detail_result.ok:
            return update

        route_result = self._invoke_tool(
            state,
            "get_driving_route",
            self._route_arguments(request, candidate, detail_result.data or {}),
            cache,
            calls,
        )
        update.update(
            {
                "current_route": route_result.to_dict(),
                "tool_cache": cache,
                "tool_calls": calls,
            }
        )
        return update

    @staticmethod
    def _opening_intervals(detail: Mapping[str, Any]) -> list[OpeningInterval] | None:
        raw_intervals = detail.get("opening_intervals")
        if raw_intervals is None:
            return None
        intervals: list[OpeningInterval] = []
        for raw in raw_intervals:
            start = _datetime(raw.get("start"))
            end = _datetime(raw.get("end"))
            if start and end:
                intervals.append(OpeningInterval(start=start, end=end))
        return intervals

    @staticmethod
    def _remaining_until_close(
        departure: datetime,
        intervals: list[OpeningInterval] | None,
    ) -> int | None:
        if not intervals:
            return None
        active = next(
            (interval for interval in intervals if interval.start <= departure < interval.end),
            None,
        )
        return int((active.end - departure).total_seconds()) if active else None

    def _judge_constraints(self, state: PlannerState) -> dict[str, Any]:
        if state.get("clarification") or state.get("stop_reason"):
            return {"needs_replan": False}
        candidate = state.get("current_candidate") or {}
        if not candidate:
            return {
                "needs_replan": False,
                "stop_reason": "판단할 후보가 없습니다.",
            }
        request = state.get("parsed_request") or {}
        departure = _datetime(request.get("departure_at"))
        detail_result = ToolResult.from_dict(state.get("current_detail") or {"ok": False})
        route_result = ToolResult.from_dict(state.get("current_route") or {"ok": False})

        if not detail_result.ok:
            code = detail_result.error.code if detail_result.error else "DETAIL_UNAVAILABLE"
            reason = detail_result.error.message if detail_result.error else "기관 상세정보를 확인할 수 없습니다."
            decision = None
            detail: dict[str, Any] = {}
            route: dict[str, Any] = {}
        else:
            detail = detail_result.data or {}
            route = route_result.data or {} if route_result.ok else {}
            intervals = self._opening_intervals(detail)
            decision = evaluate_visit(
                departure_at=departure,
                travel_duration_seconds=route.get("duration_seconds") if route_result.ok else None,
                max_travel_seconds=int(request["max_travel_seconds"]),
                opening_intervals=intervals,
            )
            code = decision.code.value
            reason = decision.reason
            if not route_result.ok:
                remaining = self._remaining_until_close(departure, intervals)
                route_reason = route_result.error.message if route_result.error else reason
                if remaining is not None:
                    reason = (
                        f"출발 시각 기준 마감까지 {_format_seconds(remaining)} 남았지만 "
                        f"{route_reason}"
                    )
                else:
                    reason = route_reason

        institution_id = str(candidate.get("institution_id") or "")
        visited = list(state.get("visited_institution_ids") or [])
        if institution_id and institution_id not in visited:
            visited.append(institution_id)

        if decision is not None and decision.eligible:
            selected = {
                **candidate,
                **detail,
                **route,
                "expected_arrival_at": decision.expected_arrival_at.isoformat()
                if decision.expected_arrival_at
                else None,
                "seconds_until_close": decision.seconds_until_close,
                "decision_code": code,
                "selection_reason": reason,
            }
            self._log(
                state,
                event_type=EventType.CANDIDATE_SELECTED,
                stage="judge_constraints",
                payload={
                    "institution_id": institution_id,
                    "name": candidate.get("name"),
                    "code": code,
                    "reason": reason,
                    "attempt": int(state.get("replan_count") or 0),
                },
            )
            return {
                "visited_institution_ids": visited,
                "selected_candidate": selected,
                "needs_replan": False,
            }

        exclusion = {
            "institution_id": institution_id,
            "name": candidate.get("name"),
            "code": code,
            "reason": reason,
            "expected_arrival_at": (
                decision.expected_arrival_at.isoformat()
                if decision is not None and decision.expected_arrival_at
                else None
            ),
        }
        exclusions = [*(state.get("exclusions") or []), exclusion]
        remaining_candidates = any(
            str(item.get("institution_id") or "") not in set(visited)
            for item in (state.get("candidates") or [])
        )
        within_limit = int(state.get("replan_count") or 0) < self.settings.replan_limit
        needs_replan = remaining_candidates and within_limit
        stop_reason = ""
        if not needs_replan:
            if remaining_candidates and not within_limit:
                stop_reason = f"재계획 상한 {self.settings.replan_limit}회에 도달했습니다."
            else:
                stop_reason = "조회한 후보 중 조건을 충족하는 기관이 없습니다."
        self._log(
            state,
            event_type=EventType.CANDIDATE_EXCLUDED,
            stage="judge_constraints",
            payload={
                "institution_id": institution_id,
                "name": candidate.get("name"),
                "code": code,
                "reason": reason,
                "attempt": int(state.get("replan_count") or 0),
                "will_replan": needs_replan,
                "stop_reason": stop_reason or None,
            },
        )
        return {
            "visited_institution_ids": visited,
            "exclusions": exclusions,
            "needs_replan": needs_replan,
            "stop_reason": stop_reason,
        }

    @staticmethod
    def _after_judgment(state: PlannerState) -> str:
        return "replan" if state.get("needs_replan") else "respond"

    def _replan(self, state: PlannerState) -> dict[str, Any]:
        count = int(state.get("replan_count") or 0) + 1
        self._log(
            state,
            event_type=EventType.PLAN_REPLANNED,
            stage="replan",
            payload={
                "replan_count": count,
                "limit": self.settings.replan_limit,
                "reason": (state.get("exclusions") or [{}])[-1].get("reason"),
                "visited_institution_ids": state.get("visited_institution_ids") or [],
            },
        )
        return {
            "replan_count": count,
            "needs_replan": False,
            "current_candidate": {},
            "current_detail": {},
            "current_route": {},
        }

    @staticmethod
    def _rollover_notice(request: Mapping[str, Any]) -> str:
        if not request.get("departure_rolled_over"):
            return ""
        departure = _datetime(request.get("departure_at"))
        if departure is None:
            return ""
        clock = departure.strftime("%H:%M")
        return f"오늘 {clock}은 이미 지나서 내일({departure.strftime('%m/%d')}) {clock} 출발 기준으로 찾았어요."

    def _generate_response(self, state: PlannerState) -> dict[str, Any]:
        if state.get("clarification"):
            answer = str(state["clarification"])
        elif state.get("selected_candidate"):
            selected = state["selected_candidate"]
            intervals = selected.get("opening_intervals") or []
            if intervals:
                hours = (
                    f"{_format_datetime(intervals[0].get('start'))} ~ "
                    f"{_format_datetime(intervals[0].get('end'))}"
                )
            else:
                hours = "확인 필요"
            lines = [
                f"{selected.get('name')}을(를) 방문 후보로 선택했습니다.",
                f"주소: {selected.get('address')}",
                f"예상 주행시간: {_format_seconds(selected.get('duration_seconds'))}",
                f"예상 도착: {_format_datetime(selected.get('expected_arrival_at'))}",
                f"적용 운영시간: {hours}",
                f"선택 근거: {selected.get('selection_reason')}",
            ]
            department = (state.get("parsed_request") or {}).get("department")
            if selected.get("institution_type") == "hospital" and department:
                offered = selected.get("departments")
                if department != departments.ANY:
                    lines.append(f"진료과: {department} (공공데이터 진료과목 기준)")
                elif offered:
                    lines.append(f"진료과목: {', '.join(offered)}")
                else:
                    lines.append("진료과목: 확인 필요")
            exclusions = state.get("exclusions") or []
            if exclusions:
                lines.append("제외 후보: " + "; ".join(
                    f"{item.get('name')} - {item.get('reason')}" for item in exclusions
                ))
            lines.append(MEDICAL_NOTICE)
            answer = "\n".join(lines)
        else:
            lines = [
                "조건을 충족하는 방문 후보를 확정하지 못했습니다.",
                f"종료 사유: {state.get('stop_reason') or '확인 가능한 결과가 없습니다.'}",
            ]
            exclusions = state.get("exclusions") or []
            if exclusions:
                lines.append("확인한 후보: " + "; ".join(
                    f"{item.get('name')} - {item.get('reason')}" for item in exclusions
                ))
            lines.append(MEDICAL_NOTICE)
            answer = "\n".join(lines)
        notice = self._rollover_notice(state.get("parsed_request") or {})
        if notice:
            answer = f"{notice}\n{answer}"
        self._log(
            state,
            event_type=EventType.RESPONSE_GENERATED,
            stage="generate_response",
            payload={
                "selected": bool(state.get("selected_candidate")),
                "needs_input": bool(state.get("clarification")),
                "replan_count": state.get("replan_count") or 0,
                "stop_reason": state.get("stop_reason") or None,
            },
        )
        return {"final_answer": answer}

    def run(
        self,
        *,
        session_id: str,
        message: str,
        request_id: str | None = None,
    ) -> PlannerState:
        return self.graph.invoke(
            {
                "session_id": session_id,
                "request_id": request_id or uuid4().hex,
                "user_message": message,
            },
            config={
                "configurable": {"thread_id": session_id},
                "recursion_limit": max(30, self.settings.replan_limit * 5 + 15),
            },
        )

    def graph_mermaid(self) -> str:
        return self.graph.get_graph().draw_mermaid()
