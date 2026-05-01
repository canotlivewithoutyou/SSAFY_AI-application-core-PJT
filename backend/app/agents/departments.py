"""Medical department vocabulary: user wording, NMC naming and matching.

NMC returns departments only in the institution detail (``dgidIdName``, a
comma-separated list such as ``가정의학과,내과,소아청소년과``). The list lookup
carries the institution kind (``dutyDivName``: 의원, 치과의원, 한의원, ...).
"""

from __future__ import annotations

import re
from typing import Iterable, Sequence

ANY = "any"

# Standard names the planner stores. Dentistry and Korean medicine are grouped
# because NMC lists their sub-specialties (구강내과, 치주과, 한방내과, ...).
STANDARD = (
    "내과",
    "소아청소년과",
    "이비인후과",
    "정형외과",
    "외과",
    "신경외과",
    "성형외과",
    "피부과",
    "안과",
    "산부인과",
    "비뇨의학과",
    "신경과",
    "정신건강의학과",
    "가정의학과",
    "재활의학과",
    "마취통증의학과",
    "응급의학과",
    "치과",
    "한의원",
)

# User wording → standard name. Old names (비뇨기과, 소아과) are still common.
SYNONYMS = {
    **{name: name for name in STANDARD},
    "소아과": "소아청소년과",
    "비뇨기과": "비뇨의학과",
    "정신과": "정신건강의학과",
    "통증의학과": "마취통증의학과",
    "부인과": "산부인과",
    "한방": "한의원",
    "한방병원": "한의원",
}

# Longest first so 정형외과 is not read as 외과 and 소아청소년과 not as 소아과.
_MENTION = re.compile("|".join(sorted(map(re.escape, SYNONYMS), key=len, reverse=True)))
_NEGATION_AFTER = re.compile(r"\s*(?:은|는|이|가|으로|로)?\s*(?:말고|대신|아니고|아니라|빼고|말구)")
_LOCATION_AFTER = re.compile(r"\s*에서")
# ``아무 과나``, ``상관없음``: valid only as an answer to the department question.
_ANY_PATTERN = re.compile(r"상관\s*없|아무\s*(?:과|데|곳|거|병원)|무관|다\s*괜찮|어디든")
_NOT_ABOUT_DEPARTMENT = re.compile(r"(?:이동|주행)\s*시간|거리|출발")


def mentioned(message: str, origin: str | None = None) -> list[str]:
    """Standard departments the message asks for, in order, without negated ones."""

    text = message.replace(origin, " ") if origin else message
    found: list[str] = []
    for match in _MENTION.finditer(text):
        rest = text[match.end():]
        if _NEGATION_AFTER.match(rest) or _LOCATION_AFTER.match(rest):
            continue
        found.append(SYNONYMS[match.group(0)])
    return found


def requested(message: str, origin: str | None = None) -> str | None:
    """The last department the message asks for (``내과 말고 피부과`` → 피부과)."""

    found = mentioned(message, origin)
    return found[-1] if found else None


def says_any(message: str) -> bool:
    """True for a "no preference" answer; ``이동시간은 상관없고`` is not one."""

    return bool(_ANY_PATTERN.search(message)) and not _NOT_ABOUT_DEPARTMENT.search(message)


def offered(departments: Sequence[str] | None, duty_div_name: str | None = None) -> set[str]:
    """Standard departments an institution offers, from NMC detail and list fields."""

    names = set()
    kind = duty_div_name or ""
    for item in departments or ():
        item = item.strip()
        if item in SYNONYMS:
            names.add(SYNONYMS[item])
        if item.endswith("치과") or "치의학" in item or item in {"치주과", "구강내과"}:
            names.add("치과")
        if item.startswith("한방") or item.startswith("사상체질"):
            names.add("한의원")
    if "치과" in kind:
        names.add("치과")
    if "한의원" in kind or "한방" in kind:
        names.add("한의원")
    return names


def offers(department: str, departments: Sequence[str] | None, duty_div_name: str | None = None) -> bool:
    return department in offered(departments, duty_div_name)


def ordered(names: Iterable[str]) -> list[str]:
    """Sort standard names in the vocabulary order."""

    rank = {name: index for index, name in enumerate(STANDARD)}
    return sorted(set(names), key=lambda name: rank.get(name, len(rank)))
