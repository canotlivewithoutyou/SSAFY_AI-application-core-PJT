"""Conversation endpoint contracts."""

from __future__ import annotations

from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from .plan import PlanCreate


class ChatRequest(BaseModel):
    session_id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=4000)


class QuickReply(BaseModel):
    label: str = Field(description="버튼에 보일 문구")
    value: str = Field(description="버튼을 누르면 사용자 메시지로 보낼 문장")


class ChatResponse(BaseModel):
    session_id: str
    request_id: str | None = Field(
        default=None,
        description="이번 요청의 실행 ID. 실행 trace 조회에 사용합니다.",
    )
    status: Literal["completed", "needs_input", "setup_required", "failed"]
    answer: str
    quick_replies: list[QuickReply] = Field(
        default_factory=list,
        description=(
            "답으로 고를 수 있는 버튼. value를 다음 message로 보낸다. 주로 needs_input 질문에 붙고, "
            "결과에도 다음 행동 제안(예: 도보로 계산)으로 붙을 수 있다."
        ),
    )
    missing_settings: list[str] = Field(default_factory=list)
    tool_calls: list[str] = Field(default_factory=list)
    request_context: dict[str, Any] = Field(default_factory=dict)
    recommendation: dict[str, Any] | None = None
    plan_draft: PlanCreate | None = None
    excluded_candidates: list[dict[str, Any]] = Field(default_factory=list)
    replan_count: int = 0

