"""Travel modes the planner can time with a real route API (decision 2026-11-26).

Driving uses Kakao Mobility directions and walking uses TMAP pedestrian routes.
Public transit and bicycles have no route API that fits this service, so they
are recognized only to say they are not supported. The vocabulary is short and
explicit, so rules own this field on both the LLM and the rule path.
"""

from __future__ import annotations

import re
from typing import Any

CAR = "car"
WALK = "walk"
LABELS = {CAR: "자차", WALK: "도보"}
# Words used in time questions: "차로 최대 20분", "걸어서 최대 20분".
ADVERBS = {CAR: "차로", WALK: "걸어서"}

# Button order: driving first, it is expected to be the most common.
REPLIES = [
    {"label": "🚗 자차", "value": "차로 갈게요"},
    {"label": "🚶 도보", "value": "걸어서 갈게요"},
]

TRAVEL_REPLIES = {
    CAR: [
        {"label": "15분", "value": "최대 15분"},
        {"label": "30분", "value": "최대 30분"},
        {"label": "1시간", "value": "최대 1시간"},
        {"label": "상관없음", "value": "이동시간은 상관없음"},
    ],
    WALK: [
        {"label": "10분", "value": "최대 10분"},
        {"label": "20분", "value": "최대 20분"},
        {"label": "30분", "value": "최대 30분"},
        {"label": "상관없음", "value": "이동시간은 상관없음"},
    ],
}

UNSUPPORTED_NOTICE = "지금은 자차와 도보 이동시간만 계산할 수 있어요."
CAR_ONLY_NOTICE = "도보 계산은 설정되지 않아 자차 기준으로 안내해요."

# ``교차로`` is a place word, not "by car".
_CAR = re.compile(r"(?<!교)차로|차\s*(?:를\s*)?타고|자동차|자차|자가용|운전|택시")
_WALK = re.compile(r"걸어|걸을|걷|도보")
_UNSUPPORTED = re.compile(r"버스|지하철|전철|대중교통|자전거|따릉이|킥보드")
# A value that is only a mode word is never a place (``차로`` → origin ``차``).
_MODE_ONLY = re.compile(r"(?:차|자차|자동차|자가용|택시|도보|걸어서?|버스|지하철|자전거)(?:로|으로|요)?")


def _last(pattern: re.Pattern[str], message: str) -> int:
    positions = [match.start() for match in pattern.finditer(message)]
    return positions[-1] if positions else -1


def fields_from(message: str) -> dict[str, Any]:
    """Return ``travel_mode`` (or ``travel_mode_unsupported``) stated in the message.

    The last supported mode mentioned wins, so ``차 말고 걸어서`` is walking.
    An unsupported mode only counts when no supported mode is mentioned.
    """

    car, walk = _last(_CAR, message), _last(_WALK, message)
    if car >= 0 or walk >= 0:
        return {"travel_mode": CAR if car > walk else WALK}
    if _UNSUPPORTED.search(message):
        return {"travel_mode_unsupported": True}
    return {}


def is_mode_only(text: str) -> bool:
    return bool(_MODE_ONLY.fullmatch(re.sub(r"\s+", "", text)))
