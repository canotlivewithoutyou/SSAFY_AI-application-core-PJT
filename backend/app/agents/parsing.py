"""Deterministic extraction used alongside the LLM analysis result.

Rules cover safety-critical numeric and temporal fields so a model omission does
not silently invent a value. The LLM may fill natural-language gaps, while an
explicit value in the user's latest message always wins.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Sequence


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
_CHANGE_VERB = re.compile(r"(?:바꿔|바꾸|변경|수정|해\s*줘|할게|할래)")
# Conjugated forms only, so place names such as 가산디지털단지역, 갈매역 and
# 이동읍 are not mistaken for verbs.
_STOP_VERB = re.compile(
    r"(?:바꿔|바꾸|변경|수정|찾아|알려)\S*|갈(?:거|게|래|건|까)\S*|가(?:려|고|요|는)\S*|"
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


def _strip_leading_noise(value: str) -> str:
    tokens = value.split()
    while tokens and _LEADING_NOISE.fullmatch(tokens[0]):
        tokens.pop(0)
    return " ".join(tokens)


def _clean_origin(raw: str) -> str | None:
    value = raw.strip(" ,.!?\"'“”")
    value = re.sub(r"^(?:나는|저는|제가|우리는)\s+", "", value)
    value = re.sub(r"^(?:출발지는?|장소는?)\s*", "", value)
    value = _strip_leading_noise(value)
    tokens = value.split()
    connectives = [i for i, token in enumerate(tokens) if _CONNECTIVE_TOKEN.fullmatch(token)]
    if connectives and connectives[-1] < len(tokens) - 1:
        value = " ".join(tokens[connectives[-1] + 1 :])
    if not value or len(value) > 30 or len(value.split()) > 6:
        return None
    if _SCOPE_SUFFIX.search(value) or value in _DEICTIC_PLACES:
        return None
    return value


def _cut_labelled_clause(text: str) -> str:
    """Keep the place part of ``수원역이고 약 사러 갈 거야`` or ``마산역으로 바꿔줘``."""

    tokens = text.split()
    kept: list[str] = []
    for index, token in enumerate(tokens):
        if kept and _STOP_VERB.fullmatch(token):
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


_KOREAN_COUNTS = {"한": 1, "두": 2, "세": 3, "네": 4}
_DURATION = (
    r"(?:(\d{1,2}|한|두|세|네)\s*시간(?:\s*(반)|\s*(\d{1,2})\s*분)?|(\d{1,3})\s*분)"
)
_DURATION_PATTERN = re.compile(_DURATION)
# ``20분 안에``, ``15분 내로``, ``1시간 반 이내``, ``20분 거리``.
_LIMIT_AFTER = re.compile(r"\s*(?:정도\s*|쯤\s*)?(?:안|이내|이하|내|거리)")
# A reply that is only a duration: ``20분``, ``한 시간이요``, ``차로 30분 정도``.
_BARE_DURATION = re.compile(
    r"\s*(?:차로\s*)?" + _DURATION + r"\s*(?:이요|요|정도|쯤|까지)?\s*[.!]?\s*"
)


def _duration_minutes(match: re.Match[str]) -> int:
    hours, half, extra, minutes = match.groups()
    if minutes is not None:
        total = int(minutes)
    else:
        total = (_KOREAN_COUNTS.get(hours) or int(hours)) * 60
        total += 30 if half else int(extra or 0)
    return min(total, MAX_TRAVEL_MINUTES)


def _travel_limit_minutes(message: str, awaiting: Sequence[str]) -> int | None:
    for match in _DURATION_PATTERN.finditer(message):
        if _LIMIT_AFTER.match(message[match.end() :]):
            return _duration_minutes(match)
    # Decision 2026-11-23: a bare ``20분`` is a travel limit only when the
    # previous turn asked for one; otherwise leave it empty and ask.
    if "max_travel_seconds" in awaiting:
        bare = _BARE_DURATION.fullmatch(message)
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
    if not text or len(text) > 30 or _NOT_A_PLACE.search(text):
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
    if origin is None and not prior.get("origin_query"):
        origin = _bare_place(message)
    if origin and "같은 곳" not in origin:
        fields["origin_query"] = origin

    institution_type = _institution_type(message, origin)
    if institution_type:
        fields["institution_type"] = institution_type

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
_OFFSET_AFTER = re.compile(r"\s*(?:뒤|후|있다가|지나서)")


def sanitize_llm_analysis(
    raw: Mapping[str, Any],
    message: str,
) -> tuple[dict[str, Any], list[str]]:
    """Drop or correct LLM fields the message gives no evidence for.

    Returns the corrected raw output and the planner field names that were
    dropped.
    """

    cleaned = dict(raw)
    rejected: list[str] = []

    departure = cleaned.get("departure")
    if isinstance(departure, Mapping) and departure.get("kind") == "relative":
        offset = departure.get("offset_minutes")
        backed = any(
            isinstance(offset, int)
            and _duration_minutes(match) == min(offset, MAX_TRAVEL_MINUTES)
            and _OFFSET_AFTER.match(message[match.end() :])
            for match in _DURATION_PATTERN.finditer(message)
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
        backed = any(
            isinstance(minutes, int)
            and _duration_minutes(match) == min(minutes, MAX_TRAVEL_MINUTES)
            and not _OFFSET_AFTER.match(message[match.end() :])
            for match in _DURATION_PATTERN.finditer(message)
        )
        if not backed:
            # ``30분 뒤에 출발`` is a departure offset, not a travel limit.
            cleaned["travel_limit"] = None
            rejected.append("max_travel_seconds")
    return cleaned, rejected


def interpret_llm_output(
    raw: Mapping[str, Any],
    message: str,
    *,
    previous: Mapping[str, Any],
    now: datetime,
) -> tuple[dict[str, Any], list[str]]:
    """Sanitize, normalize and verify one LLM analysis.

    Returns planner fields and the names of fields that were dropped.
    """

    sanitized, rejected = sanitize_llm_analysis(raw, message)
    fields = normalize_llm_fields(sanitized, previous=previous, now=now)
    fields, origin_rejected = verify_llm_fields(fields, message, previous)
    return fields, rejected + origin_rejected


_REQUEST_WORDS = re.compile(r"찾아|알려|추천|도와|갈\s*만한|가려|갈래|갈게|가고\s*싶")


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
    # ``집에서 가까운`` → judge the part before 에서.
    if "에서" in value:
        value = value.split("에서", 1)[0]
    cleaned = _clean_origin(value)
    if cleaned is None:
        return None
    if _compact(cleaned) not in _compact(message):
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


def verify_llm_fields(
    fields: Mapping[str, Any],
    message: str,
    previous: Mapping[str, Any],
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
    return verified, rejected

