"""LLM boundary for structured request analysis and Tool-selection smoke tests."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Mapping, Protocol, Sequence

from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from ..config import Settings
from ..tools import ToolRegistry


FIELD_LABELS = {
    "origin": "출발지",
    "institution_type": "기관 종류(병원 또는 약국)",
    "departure_at": "출발 날짜와 시각",
    "max_travel_seconds": "최대 이동시간",
}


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


class RequestAnalysis(BaseModel):
    intent: Literal["visit_plan", "help", "other"] = "visit_plan"
    origin_place: str | None = Field(
        default=None,
        description=(
            "사용자가 이번 메시지에서 새로 말한 출발 장소 이름만. 메시지에 쓰인 그대로 복사. "
            "'에서', 시간, 기관 종류, 이동시간, 요청 문장은 넣지 않는다. "
            "집·회사·여기처럼 위치를 특정할 수 없는 말이나 '창원 권역 내'처럼 범위를 뜻하는 말은 출발지가 아니다. "
            "이번 메시지에 출발지가 없으면 null"
        ),
    )
    institution_type: Literal["hospital", "pharmacy"] | None = Field(
        default=None,
        description="찾는 목적지 종류. 진료과·응급실은 hospital, 약 사러·처방약은 pharmacy. 'A 말고 B'면 B",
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
    ) -> dict[str, Any]: ...


ANALYSIS_INSTRUCTIONS = """\
너는 야간·휴일 병원·약국 방문 계획 서비스의 요청 분석기다.
사용자의 최신 메시지에서 이번 턴에 새로 말한 조건만 추출한다.

규칙
- 메시지에 없는 값은 만들지 않는다. 이전 대화 값을 다시 적지 않는다. 바뀌지 않은 항목은 null.
- 날짜와 시각을 계산하지 않는다. 사용자가 말한 시·분·날짜 단어만 구성요소로 적는다.
- 직전 질문에 대한 짧은 답이면 그 질문의 항목으로 해석한다. 예: 이동시간을 물었는데 '20분'이라고 답하면 travel_limit.
- 직전 질문 없이 '병원 20분'처럼 숫자만 있어 뜻이 애매하면 그 항목은 null로 둔다.

예시 (평가 세트와 다른 문장)
- '김포공항에서 새벽 1시 40분에 약국 25분 이내' → origin_place '김포공항', pharmacy, clock hour 1 minute 40 am_pm_stated true, minutes 25
- '출발은 노원역으로 할게. 안과 가야 돼' → origin_place '노원역', hospital
- '편의점 앞인데 소화제 사야 해' → origin_place null, pharmacy
"""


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
    ) -> str:
        context = {
            key: (value.isoformat() if isinstance(value, datetime) else value)
            for key, value in previous.items()
            if key in {"origin_query", "institution_type", "departure_at", "max_travel_seconds"}
        }
        asked = ", ".join(FIELD_LABELS.get(field, field) for field in awaiting) or "없음"
        return (
            f"{ANALYSIS_INSTRUCTIONS}\n"
            f"현재 시각(Asia/Seoul): {now.strftime('%Y-%m-%d %H:%M')} ({'월화수목금토일'[now.weekday()]}요일)\n"
            f"이전 대화에서 정해진 조건: {context or '없음'}\n"
            f"직전에 서비스가 물어본 항목: {asked}\n"
            f"최신 메시지: {message}"
        )

    def analyze(
        self,
        message: str,
        *,
        previous: Mapping[str, Any],
        now: datetime,
        awaiting: Sequence[str] = (),
    ) -> dict[str, Any]:
        structured = self.model.with_structured_output(RequestAnalysis)
        prompt = self.build_prompt(message, previous=previous, now=now, awaiting=awaiting)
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
