"""Validation of the LLM's turn judgment, date arithmetic, and the rule fallback.

The LLM decides what a message means in the conversation. Code here checks that
decision against what the service showed (candidate numbers, the question being
answered) and against evidence in the message, and computes dates. The explicit
rule extraction runs only when the LLM is unavailable or fails; it never
overrides a validated LLM judgment.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Sequence

from . import departments, travel_modes


SEOUL = timezone(timedelta(hours=9), name="Asia/Seoul")


MAX_TRAVEL_MINUTES = 180

# ``창원 권역 내에서`` describes a search scope, not a departure point.
_SCOPE_SUFFIX = re.compile(r"(?:내|안|근처|주변|권역|일대|쪽|부근)$")

# Time, date and situation words that often precede the place in one clause:
# ``오늘 밤 10시에 서면역에서``, ``공휴일인데 해운대역에서``.
_LEADING_NOISE = re.compile(
    r"(?:(?:오늘|내일|모레|지금|바로|당장|이따|이따가|밤|저녁|새벽|오전|오후|아침|낮|정오|자정)"
    r"(?:에|엔)?|"
    r"\d{1,2}(?::\d{2})?시?(?:\d{1,2}분)?(?:반)?(?:에|쯤|경)?|반(?:에|쯤)?|"
    r"(?:공휴일|주말|평일|휴일)(?:인데|이라|이라서|이니까|에)?)"
)

# A place the planner cannot resolve without asking (``집에서``, ``회사에서``).
_DEICTIC_PLACES = {
    "집", "우리집", "우리 집", "내 집", "회사", "사무실", "학교", "여기", "거기",
    "이곳", "저기", "현재 위치", "내 위치", "현위치",
    # Generic institution words are destinations, not a resolvable origin.
    "병원", "약국", "의원", "응급실",
}

# Clause connectives inside one long phrase: ``갈 건데 서울역에서`` keeps 서울역.
_CONNECTIVE_TOKEN = re.compile(
    r"\S*(?:건데|는데|인데|은데|해서|가서|와서|하고|되고|없고|있고|거고|하는데|려고)"
)

# Endings that close the origin inside a labelled clause:
# ``출발지는 수원역이고``, ``청주역입니다``, ``마산역으로 바꿔줘``.
_CLAUSE_ENDING = re.compile(r"(.+?)(?:이고요|이고|이며|이야|입니다|이에요|예요|이요|야)")
_DIRECTION_ENDING = re.compile(r"(.+?)(?:으로|로)")
_CHANGE_VERB = re.compile(r"(?:바꿔|바꾸|변경|수정|재설정|초기화|해\s*줘|할게|할래)")
_RESET_ORIGIN = re.compile(
    r"(?:(?:음+|아|아니|그럼|그냥|잠깐|저기)[,\s]+)*"
    r"(?:(?:거기|여기|그\s*(?:곳|장소))\s*(?:말고|말구|대신)\s*)?"
    r"출발\s*(?:지|위치|장소)(?:를|을|는|만)?\s*"
    r"(?:(?:다시|새로|다른\s*곳으로)\s*)?"
    r"(?:(?:재설정|초기화|설정|변경|수정)(?:할래|하고\s*싶어|해\s*줘|해|할게)?|"
    r"바꾸고\s*싶어|바꿀래|바꿔(?:\s*줘)?)"
    r"(?:요)?[.!?]*"
)


def requests_origin_reset(message: str) -> bool:
    return _RESET_ORIGIN.fullmatch(message.strip()) is not None
# Conjugated forms only, so place names such as 가산디지털단지역, 갈매역 and
# 이동읍 are not mistaken for verbs.
_STOP_VERB = re.compile(
    r"(?:바꿔|바꾸|변경|수정|재설정|초기화|찾아|알려)\S*|갈(?:거|게|래|건|까)\S*|가(?:려|고|요|는)\S*|"
    r"출발(?:할|해|하)\S*|이동(?:할|해|하)\S*|해줘\S*"
)

_HOSPITAL_WORDS = (
    r"병원|병[·ㆍ]?의원|의원|소아청소년과|소아과|치과|내과|외과|이비인후과|피부과|안과|"
    r"산부인과|비뇨기과|비뇨의학과|신경과|정신건강의학과|가정의학과|한의원|응급실"
)
_PHARMACY_WORDS = r"약국|약\s*(?:사|타|받)(?:러|야|려|고|을)|처방약"
_INSTITUTION_WORD = rf"(?:{_PHARMACY_WORDS}|{_HOSPITAL_WORDS})"
# ``약국 말고 병원``, ``병원 아니고 약국``: the negated mention is not the target.
_NEGATION_AFTER = re.compile(r"\s*(?:은|는|이|가|으로|로)?\s*(?:말고|대신|아니고|아니라|빼고|말구)")
# ``병원에서 받은 처방전``: a mention used as a location is not the destination.
_LOCATION_AFTER = re.compile(r"\s*에서")
_NEAR_PATTERN = re.compile(
    r"([^.,!?\n]+?)\s*(?:근처|주변|인근|부근)(?:에|에서|의)?\s*(?:있는\s*)?"
    + _INSTITUTION_WORD
)
_CHULBAL_PATTERN = re.compile(r"([^.,!?\n]+?)\s+출발(?=\s|$|[,.!?])")
_LABEL_PATTERN = re.compile(
    r"출발\s*(?:지|위치|장소)\s*(?:는|은|가|를|을|이)?\s*[:=]?\s*([^,.!?\n]+)"
)
_DURATION = (
    r"(?:(\d{1,2}|한|두|세|네)\s*시간(?:\s*(반)|\s*(\d{1,2})\s*분)?|(\d{1,3})\s*분)"
)
_DURATION_PATTERN = re.compile(_DURATION)
_LIMIT_PREFIX = r"(?:최대|(?:이동|주행)\s*시간(?:은|는|이|을)?\s*(?:최대)?)\s*[:：]?\s*"
_LABELLED_LIMIT = re.compile(_LIMIT_PREFIX + _DURATION)
_RELATIVE_TIME = re.compile(
    r"(?<!\w)" + _DURATION + r"\s*(?:뒤|후|있다가|지나서)(?:에)?(?!\w)"
)


def _strip_leading_noise(value: str) -> str:
    tokens = value.split()
    while tokens and _LEADING_NOISE.fullmatch(tokens[0]):
        tokens.pop(0)
    return " ".join(tokens)


def _ends_like_a_request(value: str) -> bool:
    """True for a phrase that ends as a sentence (``다시 정할래``, ``골라 줘``).

    Checks the grammatical shape of the last word, not a list of verbs: a
    syllable with a final ㄹ followed by 래/게/까, or a 줘 ending.
    """

    last = value.split()[-1] if value.split() else ""
    last = re.sub(r"요$", "", last)
    if last.endswith("줘"):
        return True
    if len(last) >= 2 and last[-1] in "래게까":
        code = ord(last[-2]) - 0xAC00
        return 0 <= code < 11172 and code % 28 == 8  # final consonant ㄹ
    return False


def _clean_origin(raw: str) -> str | None:
    value = raw.strip(" ,.!?\"'“”")
    value = re.sub(r"^(?:나는|저는|제가|우리는)\s+", "", value)
    value = re.sub(r"^(?:출발지는?|장소는?)\s*", "", value)
    value = _RELATIVE_TIME.sub(" ", value)
    value = _strip_leading_noise(value)
    tokens = value.split()
    connectives = [i for i, token in enumerate(tokens) if _CONNECTIVE_TOKEN.fullmatch(token)]
    if connectives and connectives[-1] < len(tokens) - 1:
        value = " ".join(tokens[connectives[-1] + 1 :])
    if not value or len(value) > 30 or len(value.split()) > 6:
        return None
    if _ends_like_a_request(value):
        return None
    if _LABELLED_LIMIT.search(value):
        return None
    if _SCOPE_SUFFIX.search(value) or value in _DEICTIC_PLACES or _DURATION_PATTERN.fullmatch(value):
        return None
    return value


def _cut_labelled_clause(text: str) -> str:
    """Keep the place part of ``수원역이고 약 사러 갈 거야`` or ``마산역으로 바꿔줘``."""

    tokens = text.split()
    kept: list[str] = []
    for index, token in enumerate(tokens):
        if _STOP_VERB.fullmatch(token):
            break
        ending = _CLAUSE_ENDING.fullmatch(token)
        if ending:
            kept.append(ending.group(1))
            break
        direction = _DIRECTION_ENDING.fullmatch(token)
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        # ``판교역로 160`` is a road address; only cut ``로`` before a change verb.
        if direction and (not following or _CHANGE_VERB.match(following)):
            kept.append(direction.group(1))
            break
        kept.append(token)
    return " ".join(kept)


def _origin_query(message: str) -> str | None:
    # 1) A phrase ending in a locative ``에서`` within one clause.
    for match in re.finditer(r"([^.,!?\n]+?)에서(?=\s|$)", message):
        value = _clean_origin(match.group(1))
        if value:
            return value
    # 2) An explicit label: ``출발지는 수원역이고``, ``출발 위치를 김해공항으로 변경``.
    label = _LABEL_PATTERN.search(message)
    if label:
        value = _clean_origin(_cut_labelled_clause(label.group(1)))
        if value:
            return value
    # 3) ``목포역 주변 병원``: a place right before a nearby-institution phrase.
    near = _NEAR_PATTERN.search(message)
    if near:
        value = _clean_origin(near.group(1))
        if value:
            return value
    # 4) ``동대구역 출발``: no ``에서``, but the departure noun follows the place.
    chulbal = _CHULBAL_PATTERN.search(message)
    if chulbal:
        return _clean_origin(chulbal.group(1))
    return None


_NOT_A_PLACE = re.compile(
    rf"\d|시간|{_INSTITUTION_WORD}|오늘|내일|모레|지금|바로|즉시|찾아|알려|추천|도와|어디|뭐|"
    r"안녕|감사|고마|\?"
)


# Yes/no and filler replies are never a place name (``네``, ``아니요``, ``좋아요``).
_SHORT_REPLY = re.compile(
    r"(?:네|넵|예|응|웅|어|아니|아니요|아뇨|좋아|좋아요|괜찮아|괜찮아요|그래|그래요|오케이|ㅇㅇ|ㄴㄴ|몰라|모르겠어)(?:요)?"
)


_KOREAN_COUNTS = {"한": 1, "두": 2, "세": 3, "네": 4}
# ``20분 안에``, ``15분 내로``, ``1시간 반 이내``, ``20분 거리``.
_LIMIT_AFTER = re.compile(r"\s*(?:정도\s*|쯤\s*)?(?:안|이내|이하|내|거리)")
_LIMIT_BEFORE = re.compile(_LIMIT_PREFIX + r"$")
_OFFSET_AFTER = re.compile(r"\s*(?:뒤|후|있다가|지나서)")
# A reply that is only a duration: ``20분``, ``한 시간이요``, ``차로 30분 정도``.
_BARE_DURATION = re.compile(
    r"\s*(?:차로\s*)?" + _DURATION + r"\s*(?:이요|요|정도|쯤|까지)?\s*[.!]?\s*"
)


def _duration_minutes(match: re.Match[str], *, capped: bool = True) -> int:
    hours, half, extra, minutes = match.groups()
    if minutes is not None:
        total = int(minutes)
    else:
        total = (_KOREAN_COUNTS.get(hours) or int(hours)) * 60
        total += 30 if half else int(extra or 0)
    return min(total, MAX_TRAVEL_MINUTES) if capped else total


def ambiguous_time_pair(message: str) -> list[int]:
    """Find two adjacent durations whose roles the sentence leaves unspecified."""
    matches = list(_DURATION_PATTERN.finditer(message))
    if len(matches) != 2 or _CLOCK_EVIDENCE.search(message):
        return []
    first, second = matches
    if not re.fullmatch(r"[\s,，/·]*", message[first.end():second.start()]):
        return []
    for match in matches:
        after = message[match.end():]
        if _LIMIT_BEFORE.search(message[:match.start()]) or _LIMIT_AFTER.match(after) or _OFFSET_AFTER.match(after):
            return []
    return [_duration_minutes(match, capped=False) for match in matches]


def time_choice_fields(message: str, minutes: list[int], now: datetime) -> dict[str, Any]:
    # Allow an institution in the same reply ("병원, 둘 다요").
    label = re.sub(r"(?:병원|약국)(?:으로요|으로|이요)?", "", message)
    label = re.sub(r"[\s,.!?，]", "", label)
    label = re.sub(r"(?:이에요|예요|이요|요)$", "", label)
    choice = {
        "1": 1, "1번": 1, "이동": 1, "이동시간": 1, "이동시간만": 1,
        "2": 2, "2번": 2, "출발": 2, "출발시간": 2, "출발시각": 2, "출발만": 2,
        "3": 3, "3번": 3, "둘다": 3, "둘모두": 3, "모두": 3,
    }.get(label)
    fields: dict[str, Any] = {}
    if choice in (1, 3):
        fields["max_travel_seconds"] = min(minutes[0], MAX_TRAVEL_MINUTES) * 60
    if choice in (2, 3):
        fields["departure_at"] = now + timedelta(minutes=minutes[1])
    return fields


def _travel_limit_minutes(message: str, awaiting: Sequence[str]) -> int | None:
    for match in _DURATION_PATTERN.finditer(message):
        after = message[match.end() :]
        if _OFFSET_AFTER.match(after):
            continue
        if _LIMIT_AFTER.match(after) or _LIMIT_BEFORE.search(message[:match.start()]):
            return _duration_minutes(match)
    # Decision 2026-11-23: a bare ``20분`` is a travel limit only when the
    # previous turn asked for one; otherwise leave it empty and ask.
    if "max_travel_seconds" in awaiting:
        # One reply can list several requested fields: "병원, 20분뒤 출발, 20분".
        for clause in re.split(r"[,，\n]", message):
            bare = _BARE_DURATION.fullmatch(clause)
            if bare:
                return _duration_minutes(bare)
    return None


def _institution_type(message: str, origin: str | None) -> str | None:
    """Return the last institution kind the user asks for, ignoring negated mentions.

    The origin text is removed first so ``한마음병원에서 출발해서 약국`` asks for a
    pharmacy.
    """

    text = message.replace(origin, " ") if origin else message
    mentions: list[tuple[int, str]] = []
    for kind, pattern in (("hospital", _HOSPITAL_WORDS), ("pharmacy", _PHARMACY_WORDS)):
        for match in re.finditer(pattern, text):
            rest = text[match.end() :]
            if _NEGATION_AFTER.match(rest) or _LOCATION_AFTER.match(rest):
                continue
            mentions.append((match.start(), kind))
    if not mentions:
        return None
    return max(mentions)[1]


def _bare_place(message: str) -> str | None:
    """Treat a short message that is only a place name as the origin.

    Used only while no origin is known yet, so follow-up questions such as
    ``30분 뒤에 출발하면?`` never overwrite an existing origin.
    """

    text = message.strip(" ,.!?\"'“”")
    if (
        not text
        or len(text) > 30
        or _SHORT_REPLY.fullmatch(text)
        or _NOT_A_PLACE.search(text)
        or requests_origin_reset(text)
        or _ends_like_a_request(text)
    ):
        return None
    return text


def _explicit_date(message: str, now: datetime) -> date | None:
    if "모레" in message:
        return (now + timedelta(days=2)).date()
    if "내일" in message:
        return (now + timedelta(days=1)).date()
    if "오늘" in message or "지금" in message or "즉시" in message:
        return now.date()
    iso_match = re.search(r"(20\d{2})[-./년]\s*(\d{1,2})[-./월]\s*(\d{1,2})일?", message)
    if iso_match:
        try:
            return date(*(int(part) for part in iso_match.groups()))
        except ValueError:
            return None
    month_day = re.search(r"(?<!\d)(\d{1,2})월\s*(\d{1,2})일", message)
    if month_day:
        try:
            return date(now.year, int(month_day.group(1)), int(month_day.group(2)))
        except ValueError:
            return None
    return None


# Past departures within this window are treated as "now-ish", not tomorrow.
PAST_DEPARTURE_GRACE = timedelta(minutes=10)


def _explicit_clock(message: str) -> tuple[time, str] | None:
    """Return the stated clock time and how firmly it was stated.

    kind: ``fixed`` (오전·오후 등 또는 24시간 표기), ``ambiguous`` (``9시``처럼
    오전·오후가 없는 1~11시), ``midnight`` (다음 날 00:00을 뜻하는 자정·밤 12시).
    """

    if "자정" in message:
        return time(0, 0), "midnight"
    if "정오" in message:
        return time(12, 0), "fixed"
    # ``시(?!간)`` keeps ``1시간 안에`` from being read as 1 o'clock.
    match = re.search(
        r"(?:(오전|오후|아침|낮|저녁|밤|새벽)\s*)?(\d{1,2})\s*시(?!간)"
        r"(?:\s*(\d{1,2})\s*분|\s*(반))?",
        message,
    )
    if not match:
        colon = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", message)
        if not colon:
            return None
        return time(int(colon.group(1)), int(colon.group(2))), "fixed"
    qualifier, raw_hour, raw_minute, half = match.groups()
    hour = int(raw_hour)
    minute = 30 if half else int(raw_minute or 0)
    if hour > 24 or minute > 59:
        return None
    if hour == 24 or (qualifier == "밤" and hour == 12):
        return time(0, minute), "midnight"
    if qualifier in {"오후", "저녁", "밤"} and hour < 12:
        hour += 12
    elif qualifier == "낮" and 1 <= hour <= 6:
        hour += 12
    elif qualifier in {"오전", "새벽", "아침"} and hour == 12:
        hour = 0
    kind = "fixed" if qualifier or hour == 0 or hour >= 12 else "ambiguous"
    return time(hour, minute), kind


def _resolve_departure(
    clock: time,
    kind: str,
    explicit_date: date | None,
    current: datetime,
) -> tuple[datetime, bool]:
    """Pick the departure datetime; the flag is True when a past time moved to tomorrow."""

    today = current.date()
    if explicit_date is not None and explicit_date != today:
        day = explicit_date + timedelta(days=1) if kind == "midnight" else explicit_date
        return datetime.combine(day, clock, SEOUL), False
    if kind == "midnight":
        return datetime.combine(today + timedelta(days=1), clock, SEOUL), False
    options = [datetime.combine(today, clock, SEOUL)]
    if kind == "ambiguous":
        options.append(datetime.combine(today, clock.replace(hour=clock.hour + 12), SEOUL))
    for option in options:
        if option >= current - PAST_DEPARTURE_GRACE:
            return option, False
    # Decision 2026-11-23: an already-passed time means the same time tomorrow,
    # and the response tells the user about that assumption.
    return datetime.combine(today + timedelta(days=1), options[0].timetz()), True


def _previous_departure(previous: Mapping[str, Any]) -> datetime | None:
    value = previous.get("departure_at")
    if isinstance(value, datetime):
        return value.astimezone(SEOUL) if value.tzinfo else value.replace(tzinfo=SEOUL)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.astimezone(SEOUL) if parsed.tzinfo else parsed.replace(tzinfo=SEOUL)
    return None


def extract_explicit_fields(
    message: str,
    *,
    previous: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    awaiting: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Extract fields explicitly present in the latest message.

    ``awaiting`` lists the fields the previous turn asked for, so a short reply
    such as ``20분`` can be read in that context.

    Missing fields are omitted, allowing the caller to preserve the previous
    session context without confusing omission with deletion.
    """

    current = (now or datetime.now(SEOUL)).astimezone(SEOUL)
    prior = previous or {}
    fields: dict[str, Any] = {}
    origin = _origin_query(message)
    if origin is None and not prior.get("origin_query") and not travel_modes.fields_from(message):
        # A reply such as ``차 말고 걸어서`` answers the travel mode, not a place.
        origin = _bare_place(message)
        if origin is None and "origin" in (awaiting or ()) and re.fullmatch(
            r"(?:[\w·.-]+\s+)*[\w·.-]+(?:로|길|동|리)\s+\d+(?:-\d+)?(?:번지)?", message.strip()
        ):
            origin = message.strip()
    if origin and "같은 곳" not in origin:
        fields["origin_query"] = origin

    institution_type = _institution_type(message, origin)
    if institution_type:
        fields["institution_type"] = institution_type

    department = departments.requested(message, origin)
    if department and fields.get("institution_type") != "pharmacy":
        fields["department"] = department
        fields["institution_type"] = "hospital"
    elif "department" in (awaiting or ()) and departments.says_any(message):
        fields["department"] = departments.ANY

    travel_minutes = _travel_limit_minutes(message, tuple(awaiting or ()))
    if travel_minutes is not None:
        fields["max_travel_seconds"] = travel_minutes * 60
    elif re.search(
        r"이동\s*시간[은는이가도]?\s*(?:상관\s*없|무관|제한\s*없|신경\s*안)",
        message,
    ):
        # "No limit" maps to the same upper bound the LLM schema accepts.
        fields["max_travel_seconds"] = MAX_TRAVEL_MINUTES * 60

    offset_match = re.search(r"(\d{1,3})\s*분\s*(?:뒤|후)", message)
    if offset_match:
        base = _previous_departure(prior) or current
        fields["departure_at"] = base + timedelta(minutes=int(offset_match.group(1)))
        fields["departure_rolled_over"] = False
    elif re.search(r"지금|바로|즉시", message):
        fields["departure_at"] = current.replace(microsecond=0)
        fields["departure_rolled_over"] = False
    else:
        explicit_clock = _explicit_clock(message)
        if explicit_clock is not None:
            departure, rolled = _resolve_departure(
                *explicit_clock,
                _explicit_date(message, current),
                current,
            )
            fields["departure_at"] = departure
            fields["departure_rolled_over"] = rolled
        else:
            explicit_date = _explicit_date(message, current)
            previous_departure = _previous_departure(prior)
            if explicit_date is not None and previous_departure is not None:
                fields["departure_at"] = datetime.combine(
                    explicit_date,
                    previous_departure.timetz().replace(tzinfo=None),
                    SEOUL,
                )

    if "공휴일" in message:
        fields["is_public_holiday"] = True
    fields.update(travel_modes.fields_from(message))
    return fields


_LLM_DAYS = {"today": 0, "tomorrow": 1, "day_after": 2}


def _llm_departure(
    spec: Mapping[str, Any],
    previous: Mapping[str, Any],
    current: datetime,
) -> tuple[datetime, bool] | None:
    """Turn the model's departure components into a datetime with the same
    policy the rule path uses (next occurrence, midnight, past → tomorrow)."""

    kind = spec.get("kind")
    if kind == "now":
        return current.replace(microsecond=0), False
    if kind == "relative":
        offset = spec.get("offset_minutes")
        if not isinstance(offset, int) or offset <= 0:
            return None
        base = _previous_departure(previous) or current
        return base + timedelta(minutes=offset), False
    if kind != "clock":
        return None
    hour, minute = spec.get("hour"), spec.get("minute") or 0
    day_offset = _LLM_DAYS.get(str(spec.get("day")))
    if hour is None and day_offset is not None:
        # ``내일 같은 시간이면?``: keep the previous clock time on the new day.
        base = _previous_departure(previous)
        if base is None:
            return None
        day = current.date() + timedelta(days=day_offset)
        return datetime.combine(day, base.timetz().replace(tzinfo=None), SEOUL), False
    if not isinstance(hour, int) or not 0 <= hour <= 23 or not 0 <= int(minute) <= 59:
        return None
    clock = time(hour, int(minute))
    explicit_date = (
        current.date() + timedelta(days=day_offset) if day_offset is not None else None
    )
    if hour == 0 and minute == 0:
        clock_kind = "midnight"
    elif not spec.get("am_pm_stated") and 1 <= hour <= 11:
        clock_kind = "ambiguous"
    else:
        clock_kind = "fixed"
    return _resolve_departure(clock, clock_kind, explicit_date, current)


def normalize_llm_fields(
    raw: Mapping[str, Any],
    *,
    previous: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Convert the structured LLM output into planner fields.

    Dates are computed here, never by the model.
    """

    prior = previous or {}
    current = (now or datetime.now(SEOUL)).astimezone(SEOUL)
    normalized: dict[str, Any] = {}
    origin = raw.get("origin_place")
    if isinstance(origin, str) and origin.strip():
        normalized["origin_query"] = origin.strip()
    if raw.get("institution_type") in {"hospital", "pharmacy"}:
        normalized["institution_type"] = raw["institution_type"]
    if raw.get("is_public_holiday") is True:
        normalized["is_public_holiday"] = True
    department = raw.get("department")
    if department in departments.STANDARD or department == departments.ANY:
        normalized["department"] = department

    limit = raw.get("travel_limit")
    if isinstance(limit, Mapping):
        if limit.get("kind") == "no_limit":
            normalized["max_travel_seconds"] = MAX_TRAVEL_MINUTES * 60
        elif isinstance(limit.get("minutes"), int) and limit["minutes"] > 0:
            normalized["max_travel_seconds"] = min(limit["minutes"], MAX_TRAVEL_MINUTES) * 60

    spec = raw.get("departure")
    if isinstance(spec, Mapping):
        resolved = _llm_departure(spec, prior, current)
        if resolved is not None:
            normalized["departure_at"], normalized["departure_rolled_over"] = resolved
    return normalized


_SCOPE_AFTER = r"\s*(?:권역|지역|일대|전체|전역|관내|(?:내|안|쪽)에서)"

# Evidence that the message states a clock time (not ``한 시간``).
_CLOCK_EVIDENCE = re.compile(
    r"(?:\d{1,2}|한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|열한|열두)\s*시(?!간)|자정|정오|\d{1,2}:\d{2}"
)
_AM_PM_EVIDENCE = re.compile(r"오전|오후|아침|저녁|밤|새벽|낮|자정|정오|(?<!\d)(?:1[3-9]|2[0-4])\s*시|(?:1[3-9]|2[0-3]):\d{2}")


def sanitize_llm_analysis(
    raw: Mapping[str, Any],
    message: str,
    pending_minutes: Sequence[int] = (),
    awaiting: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Drop or correct LLM fields the message gives no evidence for.

    ``pending_minutes`` are the durations the previous turn asked about, so an
    answer such as ``둘 다`` may use them without repeating the numbers.

    Returns the corrected raw output and the planner field names that were
    dropped.
    """

    pending = {min(int(value), MAX_TRAVEL_MINUTES) for value in pending_minutes}

    cleaned = dict(raw)
    rejected: list[str] = []

    departure = cleaned.get("departure")
    if isinstance(departure, Mapping) and departure.get("kind") == "relative":
        offset = departure.get("offset_minutes")
        backed = isinstance(offset, int) and (
            min(offset, MAX_TRAVEL_MINUTES) in pending
            or any(
                _duration_minutes(match) == min(offset, MAX_TRAVEL_MINUTES)
                and _OFFSET_AFTER.match(message[match.end() :])
                for match in _DURATION_PATTERN.finditer(message)
            )
        )
        if not backed:
            # ``한 시간 안에`` read as "leave in one hour".
            cleaned["departure"] = None
            rejected.append("departure_at")
    elif isinstance(departure, Mapping) and departure.get("kind") == "clock":
        spec = dict(departure)
        if spec.get("day") is None:
            # The model sometimes drops the day word; take it from the message.
            if "모레" in message:
                spec["day"] = "day_after"
            elif "내일" in message:
                spec["day"] = "tomorrow"
        if spec.get("hour") is not None and not _CLOCK_EVIDENCE.search(message):
            if spec.get("day") is not None:
                # ``내일 같은 시간``: a day without a clock keeps the previous time.
                spec["hour"] = None
                spec["minute"] = None
                cleaned["departure"] = spec
            else:
                # ``한 시간 안에`` read as 1 o'clock.
                cleaned["departure"] = None
                rejected.append("departure_at")
        else:
            hour = spec.get("hour")
            if (
                spec.get("am_pm_stated")
                and isinstance(hour, int)
                and not _AM_PM_EVIDENCE.search(message)
            ):
                # ``9시`` has no 오전/오후; let the next-occurrence rule decide.
                spec["am_pm_stated"] = False
                if 13 <= hour <= 23:
                    spec["hour"] = hour - 12
            cleaned["departure"] = spec

    limit = cleaned.get("travel_limit")
    if isinstance(limit, Mapping) and limit.get("kind") == "minutes":
        minutes = limit.get("minutes")
        backed = isinstance(minutes, int) and (
            min(minutes, MAX_TRAVEL_MINUTES) in pending
            or any(
                _duration_minutes(match) == min(minutes, MAX_TRAVEL_MINUTES)
                and not _OFFSET_AFTER.match(message[match.end() :])
                for match in _DURATION_PATTERN.finditer(message)
            )
        )
        if not backed:
            # ``30분 뒤에 출발`` is a departure offset, not a travel limit.
            cleaned["travel_limit"] = None
            rejected.append("max_travel_seconds")
    elif (
        isinstance(limit, Mapping)
        and limit.get("kind") == "no_limit"
        and "max_travel_seconds" not in awaiting
        and not re.search(r"(?:이동|주행)\s*시간|거리|멀어도|오래\s*걸려도", message)
    ):
        # ``상관없음`` answering the department question is not "any travel time".
        cleaned["travel_limit"] = None
        rejected.append("max_travel_seconds")
    return cleaned, rejected


def interpret_llm_output(
    raw: Mapping[str, Any],
    message: str,
    *,
    previous: Mapping[str, Any],
    now: datetime,
    pending_minutes: Sequence[int] = (),
    awaiting: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Sanitize, normalize and verify one LLM analysis.

    Returns planner fields and the names of fields that were dropped.
    """

    sanitized, rejected = sanitize_llm_analysis(raw, message, pending_minutes, awaiting)
    fields = normalize_llm_fields(sanitized, previous=previous, now=now)
    fields, origin_rejected = verify_llm_fields(fields, message, previous, awaiting)
    return fields, rejected + origin_rejected


_REQUEST_WORDS = re.compile(r"찾아|알려|추천|도와|갈\s*만한|가려|갈래|갈게|가고\s*싶")
# A value that is only an institution kind or department (``내과``, ``소아과로``)
# names the destination; ``한빛내과`` still passes as a place.
_INSTITUTION_ONLY = re.compile(
    rf"(?:{_INSTITUTION_WORD})(?:으로|로|이요|요|은|는|이|가|을|를|쪽(?:으로)?)?"
)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def verify_llm_origin(
    value: Any,
    message: str,
    previous: Mapping[str, Any],
) -> str | None:
    """Accept an LLM-extracted origin only when the message backs it up.

    The model sometimes echoes the whole request (``약국 찾아줘``) as the origin.
    A value is kept when it is the origin already in context, or when it is a
    clean place phrase that appears verbatim in the latest message.
    """

    if not isinstance(value, str) or not value.strip():
        return None
    if value == previous.get("origin_query"):
        return value
    if _RELATIVE_TIME.search(value):
        return None
    # ``집에서 가까운`` → judge the part before 에서.
    if "에서" in value:
        value = value.split("에서", 1)[0]
    cleaned = _clean_origin(value)
    if cleaned is None:
        return None
    if _compact(cleaned) not in _compact(message):
        return None
    if _INSTITUTION_ONLY.fullmatch(_compact(cleaned)) or travel_modes.is_mode_only(cleaned):
        return None
    if _REQUEST_WORDS.search(cleaned):
        return None
    # ``창원 권역 내에서``: the place names a search scope, not a departure point.
    if re.search(re.escape(cleaned) + _SCOPE_AFTER, message):
        return None
    if any(_STOP_VERB.fullmatch(token) for token in cleaned.split()):
        return None
    # The whole message is only an origin when it is a bare place name.
    if _compact(cleaned) == _compact(message.strip(" ,.!?")) and _bare_place(message) is None:
        return None
    return cleaned


def verify_llm_department(
    value: Any,
    message: str,
    *,
    origin: str | None,
    awaiting: Sequence[str] = (),
) -> bool:
    """Keep a department only when the message names it (or answers "any")."""

    if value == departments.ANY:
        return "department" in awaiting and departments.says_any(message)
    return value in departments.STANDARD and value in departments.mentioned(message, origin)


def verify_llm_fields(
    fields: Mapping[str, Any],
    message: str,
    previous: Mapping[str, Any],
    awaiting: Sequence[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Return LLM fields that passed verification and the names that were dropped."""

    verified = dict(fields)
    rejected: list[str] = []
    if "origin_query" in verified:
        origin = verify_llm_origin(verified["origin_query"], message, previous)
        if origin is None:
            verified.pop("origin_query")
            rejected.append("origin_query")
        else:
            verified["origin_query"] = origin
    if "department" in verified:
        keep = verify_llm_department(
            verified["department"],
            message,
            origin=verified.get("origin_query"),
            awaiting=awaiting,
        )
        if not keep or verified.get("institution_type") == "pharmacy":
            verified.pop("department")
            rejected.append("department")
        elif verified["department"] != departments.ANY:
            # A department is a hospital search even if the model left the kind empty.
            verified["institution_type"] = "hospital"
    return verified, rejected



TURN_ROLES = {"conditions", "select_origin", "reset_origin", "unclear_time", "help", "other"}


def _unclear_durations(values: Any, message: str) -> list[int]:
    """Keep the durations the model called unclear only when the message states them."""

    if not isinstance(values, Sequence) or isinstance(values, str):
        return []
    stated = [_duration_minutes(match, capped=False) for match in _DURATION_PATTERN.finditer(message)]
    kept: list[int] = []
    for value in values:
        if isinstance(value, int) and value in stated:
            stated.remove(value)
            kept.append(value)
    return kept if 1 <= len(kept) <= 2 else []


def interpret_llm_turn(
    raw: Mapping[str, Any],
    message: str,
    *,
    previous: Mapping[str, Any],
    now: datetime,
    choice_count: int = 0,
    pending_minutes: Sequence[int] = (),
    has_origin: bool = False,
    awaiting: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate the model's judgment of this turn and return planner-ready values.

    The model decides what the message means; this function only checks that
    the decision fits what the service actually showed and that each value is
    backed by the message (or by the question being answered).
    """

    role = raw.get("turn_role")
    role = role if role in TURN_ROLES else "conditions"
    fields, rejected = interpret_llm_output(
        raw, message, previous=previous, now=now, pending_minutes=pending_minutes,
        awaiting=awaiting,
    )
    # Travel mode is a rule-owned field: its words are few and explicit.
    fields.update(travel_modes.fields_from(message))
    turn: dict[str, Any] = {
        "role": role,
        "fields": fields,
        "choices": [],
        "unclear_durations": [],
        "rejected": rejected,
        # Fields a rule filled because the model's judgment left them empty.
        "rule_filled": [],
    }
    if role == "select_origin":
        numbers = [
            value for value in dict.fromkeys(raw.get("selected_choices") or [])
            if isinstance(value, int) and 1 <= value <= choice_count
        ]
        if numbers:
            turn["choices"] = numbers
            # A displayed candidate is chosen; a free-text origin would start a new search.
            fields.pop("origin_query", None)
        elif "origin_query" not in fields:
            # Nothing valid was selected: ask the same candidates again.
            if choice_count:
                turn["choices"] = []
            else:
                turn["role"] = "conditions"
                # Safety net (decision 2026-11-25): with no candidates shown the
                # model sometimes reads a bare place name (``서대구``) as "pick
                # number 1" and returns nothing else. Only then, and only while no
                # origin is known, the bare-place rule fills the origin.
                place = None if fields or previous.get("origin_query") else _bare_place(message)
                if place:
                    fields["origin_query"] = place
                    turn["rule_filled"] = ["origin_query"]
        else:
            turn["role"] = "conditions"
        if raw.get("selected_choices") and not numbers:
            rejected.append("selected_choices")
    elif role == "reset_origin":
        if not (has_origin or choice_count):
            # There is nothing to reset; keep whatever conditions came with it.
            turn["role"] = "conditions"
    elif role == "unclear_time":
        durations = _unclear_durations(raw.get("unclear_durations"), message)
        if durations:
            turn["unclear_durations"] = durations
            # The roles of these values are what is being asked; do not apply them.
            fields.pop("max_travel_seconds", None)
            if (fields.get("departure_at") is not None and isinstance(raw.get("departure"), Mapping)
                    and raw["departure"].get("kind") == "relative"):
                fields.pop("departure_at", None)
                fields.pop("departure_rolled_over", None)
        else:
            turn["role"] = "conditions"
            if raw.get("unclear_durations"):
                rejected.append("unclear_durations")
    return turn
