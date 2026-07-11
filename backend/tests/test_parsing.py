from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from backend.app.agents import departments, travel_modes
from backend.app.agents.parsing import (
    interpret_llm_turn,
    extract_explicit_fields,
    interpret_llm_output,
    normalize_llm_fields,
    verify_llm_origin,
)


SEOUL = timezone(timedelta(hours=9), name="Asia/Seoul")
NOW = datetime(2026, 11, 23, 14, 0, tzinfo=SEOUL)


def origin(message: str, previous: dict | None = None) -> str | None:
    return extract_explicit_fields(message, previous=previous or {}, now=NOW).get(
        "origin_query"
    )


class OriginExtractionTests(unittest.TestCase):
    def test_eseo_phrase_drops_leading_time_and_situation_words(self) -> None:
        self.assertEqual(origin("오늘 밤 10시에 서면역에서 출발하는데 약국 15분 안에"), "서면역")
        self.assertEqual(origin("공휴일인데 해운대역에서 약국 20분 안에"), "해운대역")
        self.assertEqual(origin("지금 울산역에서 출발해서 약국 15분 안에"), "울산역")

    def test_scope_phrase_is_not_an_origin(self) -> None:
        self.assertIsNone(origin("창원 권역 내에서 문 연 약국 찾아줘"))

    def test_unresolvable_places_are_left_for_a_question(self) -> None:
        self.assertIsNone(origin("집에서 가까운 약국"))
        self.assertIsNone(origin("회사에서 갈 만한 약국 10분 안에"))

    def test_labelled_origin_stops_at_clause_ending(self) -> None:
        self.assertEqual(origin("출발지는 수원역이고 약 사러 갈 거야"), "수원역")
        self.assertEqual(origin("출발지는 청주역입니다. 병원 30분 이내"), "청주역")
        self.assertEqual(origin("출발지는 판교역로 160"), "판교역로 160")

    def test_change_request_replaces_existing_origin(self) -> None:
        previous = {"origin_query": "창원중앙역"}
        self.assertEqual(origin("출발지를 마산역으로 바꿔줘", previous), "마산역")
        self.assertEqual(origin("출발 위치를 김해공항으로 변경", previous), "김해공항")

    def test_place_before_nearby_institution(self) -> None:
        self.assertEqual(origin("창원 중앙역 근처 약국 찾아줘"), "창원 중앙역")
        self.assertEqual(origin("오늘 밤에 목포역 주변 병원 찾아줘"), "목포역")

    def test_place_before_chulbal_without_eseo(self) -> None:
        self.assertEqual(origin("여수엑스포역 출발, 약국"), "여수엑스포역")
        self.assertIsNone(origin("지금 출발"))

    def test_place_names_that_look_like_verbs_are_kept(self) -> None:
        self.assertEqual(origin("출발지는 서울 가산디지털단지역"), "서울 가산디지털단지역")
        self.assertEqual(origin("출발지는 갈매역이고 약국"), "갈매역")
        self.assertEqual(origin("용인 이동읍 출발 병원"), "용인 이동읍")

    def test_bare_place_only_without_existing_origin(self) -> None:
        self.assertEqual(origin("창원중앙역"), "창원중앙역")
        self.assertIsNone(origin("부산역", {"origin_query": "창원중앙역"}))
        self.assertIsNone(origin("안녕하세요"))


def departure(message: str, now: datetime = NOW) -> tuple[str | None, bool | None]:
    fields = extract_explicit_fields(message, previous={}, now=now)
    value = fields.get("departure_at")
    label = value.strftime("%m-%d %H:%M") if value else None
    return label, fields.get("departure_rolled_over")


class DepartureExtractionTests(unittest.TestCase):
    def test_half_and_evening_qualifiers(self) -> None:
        self.assertEqual(departure("밤 11시 반에 출발")[0], "11-23 23:30")
        self.assertEqual(departure("저녁 7시에 출발")[0], "11-23 19:00")
        self.assertEqual(departure("낮 2시에 출발")[0], "11-23 14:00")

    def test_midnight_means_the_coming_midnight_without_notice(self) -> None:
        self.assertEqual(departure("자정에 출발"), ("11-24 00:00", False))
        self.assertEqual(departure("밤 12시에 출발"), ("11-24 00:00", False))

    def test_hour_without_am_pm_picks_the_next_occurrence(self) -> None:
        self.assertEqual(departure("9시에 출발"), ("11-23 21:00", False))
        late = NOW.replace(hour=22)
        self.assertEqual(departure("9시에 출발", late), ("11-24 09:00", True))

    def test_past_time_moves_to_tomorrow_with_notice(self) -> None:
        evening = NOW.replace(hour=20)
        self.assertEqual(departure("오후 6시에 출발", evening), ("11-24 18:00", True))
        self.assertEqual(departure("오늘 오후 6시에 출발", evening), ("11-24 18:00", True))
        self.assertEqual(departure("정오에 출발"), ("11-24 12:00", True))

    def test_recent_past_within_grace_stays_today(self) -> None:
        self.assertEqual(departure("오후 1시 55분에 출발"), ("11-23 13:55", False))

    def test_explicit_future_date_is_kept(self) -> None:
        self.assertEqual(departure("내일 오전 9시에 출발"), ("11-24 09:00", False))
        self.assertEqual(departure("내일 자정에 출발")[0], "11-25 00:00")

    def test_hour_count_is_not_a_clock_time(self) -> None:
        self.assertIsNone(departure("1시간 안에 갈 약국")[0])


def institution(message: str) -> str | None:
    return extract_explicit_fields(message, previous={}, now=NOW).get("institution_type")


class InstitutionTypeTests(unittest.TestCase):
    def test_department_names_mean_hospital(self) -> None:
        for message in ("소아과 가려고", "치과 갈 건데", "이비인후과 찾아줘", "정형외과", "한의원"):
            self.assertEqual(institution(message), "hospital", message)

    def test_buying_medicine_means_pharmacy(self) -> None:
        self.assertEqual(institution("약 사러 갈 거야"), "pharmacy")
        self.assertEqual(institution("처방전으로 약 타러 가"), "pharmacy")

    def test_negated_mention_is_ignored(self) -> None:
        self.assertEqual(institution("약국 말고 병원"), "hospital")
        self.assertEqual(institution("약국 대신 병원으로 알아봐줘"), "hospital")
        self.assertEqual(institution("병원 아니고 약국이요"), "pharmacy")

    def test_institution_used_as_location_is_not_the_destination(self) -> None:
        self.assertEqual(institution("병원에서 받은 처방전으로 약 타러 갈 건데"), "pharmacy")
        self.assertEqual(
            institution("창원 한마음병원에서 출발해서 약국 10분 안에"), "pharmacy"
        )

    def test_generic_institution_word_is_not_an_origin(self) -> None:
        self.assertEqual(
            origin("병원에서 받은 처방전으로 약 타러 갈 건데 서울역에서 15분 안에"), "서울역"
        )
        self.assertIsNone(origin("치과"))


def travel(message: str, awaiting: tuple[str, ...] = ()) -> int | None:
    seconds = extract_explicit_fields(
        message, previous={}, now=NOW, awaiting=awaiting
    ).get("max_travel_seconds")
    return seconds // 60 if seconds else None


class TravelLimitTests(unittest.TestCase):
    def test_minutes_with_limit_words(self) -> None:
        self.assertEqual(travel("20분 안에"), 20)
        self.assertEqual(travel("15분 내로"), 15)
        self.assertEqual(travel("40분 안쪽으로"), 40)
        self.assertEqual(travel("차로 20분 거리 약국"), 20)

    def test_hours_and_korean_counts(self) -> None:
        self.assertEqual(travel("한 시간 안에"), 60)
        self.assertEqual(travel("1시간 반 이내"), 90)
        self.assertEqual(travel("두 시간 안에"), 120)
        self.assertEqual(travel("1시간 20분 이내"), 80)

    def test_limit_is_capped(self) -> None:
        self.assertEqual(travel("네 시간 안에"), 180)

    def test_offsets_and_clock_minutes_are_not_limits(self) -> None:
        self.assertIsNone(travel("30분 뒤에 출발하면?"))
        self.assertIsNone(travel("오후 6시10분에 출발"))

    def test_bare_duration_needs_a_previous_question(self) -> None:
        self.assertIsNone(travel("20분"))
        self.assertIsNone(travel("병원 20분"))
        asked = ("departure_at", "max_travel_seconds")
        self.assertEqual(travel("20분", asked), 20)
        self.assertEqual(travel("한 시간이요", asked), 60)
        self.assertEqual(travel("차로 30분 정도", asked), 30)

    def test_duration_reply_is_not_a_place(self) -> None:
        self.assertIsNone(origin("한 시간이요"))


class LlmOriginVerificationTests(unittest.TestCase):
    def test_echoed_request_is_rejected(self) -> None:
        for message in (
            "약국 찾아줘",
            "안녕하세요",
            "집에서 가까운 약국",
            "창원 권역 내에서 문 연 약국 찾아줘",
            "회사에서 갈 만한 약국 10분 안에",
        ):
            self.assertIsNone(verify_llm_origin(message, message, {}), message)

    def test_place_backed_by_the_message_is_kept(self) -> None:
        self.assertEqual(verify_llm_origin("창원중앙역", "창원중앙역", {}), "창원중앙역")
        self.assertEqual(
            verify_llm_origin("창원 중앙역", "창원 중앙역 근처 약국 찾아줘", {}), "창원 중앙역"
        )
        self.assertEqual(
            verify_llm_origin("창원 한마음병원", "창원 한마음병원에서 출발해서 약국", {}),
            "창원 한마음병원",
        )

    def test_institution_or_department_alone_is_rejected(self) -> None:
        previous = {"origin_query": "서대구고속버스터미널"}
        for value, message in (
            ("내과", "일단 내과로 찾아줘"),
            ("소아과로", "소아과로 다시 봐줘"),
            ("치과", "치과는?"),
            ("이비인후과 쪽으로", "이비인후과 쪽으로 알아봐줘"),
        ):
            self.assertIsNone(verify_llm_origin(value, message, previous), value)

    def test_place_named_after_a_clinic_is_kept(self) -> None:
        self.assertEqual(verify_llm_origin("한빛내과", "한빛내과에서 출발하면?", {}), "한빛내과")

    def test_value_missing_from_the_message_is_rejected(self) -> None:
        self.assertIsNone(verify_llm_origin("부산역", "병원으로 바꿔줘", {}))

    def test_origin_kept_from_context_is_accepted(self) -> None:
        previous = {"origin_query": "창원중앙역"}
        self.assertEqual(verify_llm_origin("창원중앙역", "병원으로 바꿔줘", previous), "창원중앙역")


def llm_departure(spec: dict, now: datetime = NOW, previous: dict | None = None):
    fields = normalize_llm_fields({"departure": spec}, previous=previous or {}, now=now)
    value = fields.get("departure_at")
    return (value.strftime("%m-%d %H:%M") if value else None), fields.get("departure_rolled_over")


class LlmFieldNormalizationTests(unittest.TestCase):
    def test_clock_components_follow_rule_path_policy(self) -> None:
        stated = {"kind": "clock", "am_pm_stated": True}
        self.assertEqual(llm_departure({**stated, "hour": 21, "minute": 30}), ("11-23 21:30", False))
        self.assertEqual(llm_departure({**stated, "hour": 0, "minute": 0}), ("11-24 00:00", False))
        self.assertEqual(llm_departure({**stated, "hour": 12}), ("11-24 12:00", True))
        self.assertEqual(
            llm_departure({"kind": "clock", "hour": 9, "am_pm_stated": False}),
            ("11-23 21:00", False),
        )
        self.assertEqual(
            llm_departure({**stated, "hour": 9, "day": "tomorrow"}), ("11-24 09:00", False)
        )

    def test_now_and_relative(self) -> None:
        self.assertEqual(llm_departure({"kind": "now"}), ("11-23 14:00", False))
        previous = {"departure_at": "2026-11-23T21:00:00+09:00"}
        self.assertEqual(
            llm_departure({"kind": "relative", "offset_minutes": 30}, previous=previous)[0],
            "11-23 21:30",
        )

    def test_invalid_components_are_dropped(self) -> None:
        self.assertEqual(llm_departure({"kind": "clock"}), (None, None))
        self.assertEqual(llm_departure({"kind": "relative"}), (None, None))

    def test_travel_limit_and_origin(self) -> None:
        fields = normalize_llm_fields(
            {"origin_place": " 서울역 ", "travel_limit": {"kind": "no_limit"}}, now=NOW
        )
        self.assertEqual(fields["origin_query"], "서울역")
        self.assertEqual(fields["max_travel_seconds"], 180 * 60)
        fields = normalize_llm_fields({"travel_limit": {"kind": "minutes", "minutes": 300}}, now=NOW)
        self.assertEqual(fields["max_travel_seconds"], 180 * 60)


PREVIOUS = {
    "origin_query": "창원중앙역",
    "departure_at": "2026-11-23T21:00:00+09:00",
    "max_travel_seconds": 1200,
}


def interpret(message: str, raw: dict, previous: dict | None = None):
    fields, rejected = interpret_llm_output(raw, message, previous=previous or {}, now=NOW)
    value = fields.get("departure_at")
    if value is not None:
        fields["departure_at"] = value.strftime("%m-%d %H:%M")
    fields.pop("departure_rolled_over", None)
    return fields, rejected


class LlmEvidenceTests(unittest.TestCase):
    def test_hour_count_is_not_a_clock_departure(self) -> None:
        fields, rejected = interpret(
            "인천공항에서 한 시간 안에 갈 수 있는 병원",
            {"departure": {"kind": "clock", "hour": 15, "am_pm_stated": True}},
        )
        self.assertNotIn("departure_at", fields)
        self.assertEqual(rejected, ["departure_at"])

    def test_offset_minutes_are_not_a_travel_limit(self) -> None:
        fields, rejected = interpret(
            "30분 뒤에 출발하면?",
            {
                "departure": {"kind": "relative", "offset_minutes": 30},
                "travel_limit": {"kind": "minutes", "minutes": 30},
            },
            PREVIOUS,
        )
        self.assertEqual(fields, {"departure_at": "11-23 21:30"})
        self.assertEqual(rejected, ["max_travel_seconds"])

    def test_unbacked_am_pm_falls_back_to_next_occurrence(self) -> None:
        for hour in (9, 21):
            fields, _ = interpret(
                "광주역에서 9시에 출발",
                {"departure": {"kind": "clock", "hour": hour, "am_pm_stated": True}},
            )
            self.assertEqual(fields["departure_at"], "11-23 21:00", hour)

    def test_scope_and_deictic_origins_are_rejected(self) -> None:
        self.assertEqual(
            interpret("창원 권역 내에서 문 연 약국 찾아줘", {"origin_place": "창원"}),
            ({}, ["origin_query"]),
        )
        self.assertEqual(
            interpret("집에서 가까운 약국", {"origin_place": "집에서 가까운"}),
            ({}, ["origin_query"]),
        )

    def test_same_time_tomorrow_uses_previous_clock(self) -> None:
        fields, _ = interpret(
            "내일 같은 시간이면?", {"departure": {"kind": "clock", "day": "tomorrow"}}, PREVIOUS
        )
        self.assertEqual(fields["departure_at"], "11-24 21:00")

    def test_backed_values_pass_unchanged(self) -> None:
        fields, rejected = interpret(
            "부산역에서 밤 11시 반에 출발, 15분 이내 약국",
            {
                "origin_place": "부산역",
                "departure": {"kind": "clock", "hour": 23, "minute": 30, "am_pm_stated": True},
                "travel_limit": {"kind": "minutes", "minutes": 15},
            },
        )
        self.assertEqual(
            fields,
            {"origin_query": "부산역", "departure_at": "11-23 23:30", "max_travel_seconds": 900},
        )
        self.assertEqual(rejected, [])


class LlmEvidenceFollowUpTests(unittest.TestCase):
    def test_hour_limit_is_not_a_relative_departure(self) -> None:
        for message, offset in (("인천공항에서 한 시간 안에 갈 수 있는 병원", 60), ("두 시간 안에", 120)):
            fields, rejected = interpret(
                message, {"departure": {"kind": "relative", "offset_minutes": offset}}
            )
            self.assertNotIn("departure_at", fields, message)
            self.assertEqual(rejected, ["departure_at"], message)

    def test_backed_relative_departure_is_kept(self) -> None:
        fields, rejected = interpret(
            "한 시간 뒤에 출발하면?",
            {"departure": {"kind": "relative", "offset_minutes": 60}},
            PREVIOUS,
        )
        self.assertEqual(fields["departure_at"], "11-23 22:00")
        self.assertEqual(rejected, [])

    def test_missing_day_is_taken_from_the_message(self) -> None:
        for raw in (
            {"departure": {"kind": "clock", "hour": 21, "am_pm_stated": True}},
            {"departure": {"kind": "clock"}},
        ):
            fields, _ = interpret("내일 같은 시간이면?", raw, PREVIOUS)
            self.assertEqual(fields["departure_at"], "11-24 21:00", raw)


class LlmTurnValidationTests(unittest.TestCase):
    NOW = datetime(2026, 11, 23, 14, 0, tzinfo=timezone(timedelta(hours=9)))

    def turn(self, raw, message, **kwargs):
        return interpret_llm_turn(raw, message, previous=kwargs.pop("previous", {}), now=self.NOW, **kwargs)

    def test_selected_numbers_must_be_on_the_displayed_list(self) -> None:
        turn = self.turn({"turn_role": "select_origin", "selected_choices": [2, 9, 2]}, "인천", choice_count=3)
        self.assertEqual(turn["choices"], [2])
        turn = self.turn({"turn_role": "select_origin", "selected_choices": [9]}, "그거", choice_count=3)
        self.assertEqual((turn["role"], turn["choices"]), ("select_origin", []))
        self.assertIn("selected_choices", turn["rejected"])
        turn = self.turn({"turn_role": "select_origin", "selected_choices": [1]}, "1번", choice_count=0)
        self.assertEqual(turn["role"], "conditions")
        self.assertNotIn("origin_query", turn["fields"])

    def test_bare_place_misread_as_a_pick_is_filled_by_the_rule(self) -> None:
        # Session 2026-11-25: "서대구" on the first screen came back as select_origin [1].
        misread = {"turn_role": "select_origin", "selected_choices": [1]}
        turn = self.turn(misread, "서대구", choice_count=0)
        self.assertEqual(turn["role"], "conditions")
        self.assertEqual(turn["fields"]["origin_query"], "서대구")
        self.assertEqual(turn["rule_filled"], ["origin_query"])
        self.assertIn("selected_choices", turn["rejected"])
        # Not a place, an origin already known, or candidates on screen: no fill.
        self.assertNotIn("origin_query", self.turn(misread, "네", choice_count=0)["fields"])
        known = self.turn(misread, "서대구", choice_count=0, previous={"origin_query": "부산역"})
        self.assertNotIn("origin_query", known["fields"])
        shown = self.turn(misread | {"selected_choices": [5]}, "서대구", choice_count=3)
        self.assertEqual((shown["role"], shown["rule_filled"]), ("select_origin", []))
        # The model gave some other value: its judgment stands.
        with_type = self.turn(misread | {"institution_type": "pharmacy"}, "서대구 약국", choice_count=0)
        self.assertEqual(with_type["rule_filled"], [])

    def test_yes_no_replies_are_not_bare_places(self) -> None:
        for reply in ("네", "아니요", "좋아요", "응"):
            self.assertNotIn("origin_query", extract_explicit_fields(reply, now=self.NOW), reply)

    def test_answer_to_time_question_may_reuse_the_asked_minutes(self) -> None:
        raw = {"travel_limit": {"kind": "minutes", "minutes": 20},
               "departure": {"kind": "relative", "offset_minutes": 20}}
        answered = self.turn(raw, "둘 다", pending_minutes=[20, 20])
        self.assertEqual(answered["fields"]["max_travel_seconds"], 1200)
        self.assertEqual(answered["fields"]["departure_at"], self.NOW + timedelta(minutes=20))
        unasked = self.turn(raw, "둘 다")
        self.assertNotIn("max_travel_seconds", unasked["fields"])
        self.assertNotIn("departure_at", unasked["fields"])

    def test_unclear_minutes_must_appear_in_the_message(self) -> None:
        turn = self.turn({"turn_role": "unclear_time", "unclear_durations": [20, 20]}, "20분 20분")
        self.assertEqual(turn["unclear_durations"], [20, 20])
        turn = self.turn({"turn_role": "unclear_time", "unclear_durations": [20, 20]}, "병원으로")
        self.assertEqual(turn["role"], "conditions")

    def test_reset_needs_something_to_reset(self) -> None:
        self.assertEqual(self.turn({"turn_role": "reset_origin"}, "다시 할래")["role"], "conditions")
        self.assertEqual(
            self.turn({"turn_role": "reset_origin"}, "다시 할래", has_origin=True)["role"], "reset_origin"
        )

    def test_rule_fallback_never_takes_a_request_sentence_as_origin(self) -> None:
        for message in ("거기 말고 출발지 다시 정할래", "출발지 새로 골라 줘"):
            self.assertNotIn("origin_query", extract_explicit_fields(message, now=self.NOW))


class DepartmentTests(unittest.TestCase):
    PREVIOUS = {"origin_query": "판교역", "institution_type": "hospital", "max_travel_seconds": 1800}

    def test_user_wording_maps_to_standard_names(self) -> None:
        self.assertEqual(departments.requested("소아과 있는 데"), "소아청소년과")
        self.assertEqual(departments.requested("비뇨기과로 바꿔줘"), "비뇨의학과")
        self.assertEqual(departments.requested("정형외과 가야 해"), "정형외과")
        self.assertEqual(departments.requested("내과 말고 피부과"), "피부과")
        self.assertIsNone(departments.requested("한빛내과에서 출발", origin="한빛내과"))

    def test_nmc_lists_match_by_item_not_substring(self) -> None:
        dental = ["구강내과", "치주과", "소아치과"]
        self.assertEqual(departments.offered(dental, "치과의원"), {"치과"})
        self.assertFalse(departments.offers("내과", dental, "치과의원"))
        self.assertTrue(departments.offers("한의원", ["한방내과"], None))
        self.assertTrue(departments.offers("비뇨의학과", ["비뇨기과"]))
        self.assertEqual(departments.offered(None, "의원"), set())

    def test_rule_path_reads_department_and_any_answer(self) -> None:
        fields = extract_explicit_fields("일단 내과로 찾아줘", previous=self.PREVIOUS, now=NOW)
        self.assertEqual(fields["department"], "내과")
        self.assertEqual(fields["institution_type"], "hospital")
        answer = extract_explicit_fields(
            "상관없음", previous=self.PREVIOUS, now=NOW, awaiting=["department"]
        )
        self.assertEqual(answer["department"], "any")
        self.assertNotIn("max_travel_seconds", answer)
        # Without the department question, 상관없음 is not a department answer.
        self.assertNotIn("department", extract_explicit_fields("상관없음", previous=self.PREVIOUS, now=NOW))
        no_limit = extract_explicit_fields(
            "이동시간은 상관없어", previous=self.PREVIOUS, now=NOW, awaiting=["department"]
        )
        self.assertNotIn("department", no_limit)

    def test_llm_department_needs_evidence(self) -> None:
        def run(raw, message, awaiting=()):
            return interpret_llm_output(
                raw, message, previous=self.PREVIOUS, now=NOW, awaiting=awaiting
            )

        fields, rejected = run({"department": "소아청소년과"}, "소아과로 봐줘")
        self.assertEqual(fields["department"], "소아청소년과")
        self.assertEqual(fields["institution_type"], "hospital")
        fields, rejected = run({"department": "내과"}, "30분 뒤 출발하면?")
        self.assertNotIn("department", fields)
        self.assertEqual(rejected, ["department"])
        fields, _ = run({"department": "any"}, "상관없음")
        self.assertNotIn("department", fields)
        fields, _ = run({"department": "any"}, "상관없음", awaiting=["department"])
        self.assertEqual(fields["department"], "any")

    def test_llm_no_limit_needs_travel_evidence(self) -> None:
        fields, rejected = interpret_llm_output(
            {"department": "any", "travel_limit": {"kind": "no_limit"}},
            "상관없음",
            previous=self.PREVIOUS,
            now=NOW,
            awaiting=["department"],
        )
        self.assertNotIn("max_travel_seconds", fields)
        self.assertIn("max_travel_seconds", rejected)


class TravelModeTests(unittest.TestCase):
    """Decision 2026-11-26: driving and walking only; rules own this field."""

    def test_mode_words(self) -> None:
        cases = {
            "차로 갈게요": {"travel_mode": "car"},
            "창원중앙역에서 차로 20분 약국": {"travel_mode": "car"},
            "택시 타고 갈래": {"travel_mode": "car"},
            "걸어서 갈게요": {"travel_mode": "walk"},
            "도보로 15분": {"travel_mode": "walk"},
            "차 말고 걸어서": {"travel_mode": "walk"},
            "걸어서 말고 차로": {"travel_mode": "car"},
            "버스 타고 갈래": {"travel_mode_unsupported": True},
            "자전거로 갈 거야": {"travel_mode_unsupported": True},
            "교차로 근처 약국": {},
            "창원 가로수길": {},
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(travel_modes.fields_from(message), expected)

    def test_mode_answer_is_not_read_as_an_origin(self) -> None:
        for message in ("걸어서 갈게요", "차 말고 걸어서", "차로"):
            with self.subTest(message=message):
                fields = extract_explicit_fields(message, awaiting=["origin", "travel_mode"])
                self.assertNotIn("origin_query", fields)
        self.assertIsNone(verify_llm_origin("차", "차로 갈게요", {}))
        self.assertIsNone(verify_llm_origin("도보", "도보로 갈게요", {}))

    def test_llm_turn_gets_the_mode_from_rules(self) -> None:
        turn = interpret_llm_turn(
            {"turn_role": "conditions"},
            "걸어서 갈게요",
            previous={"origin_query": "창원중앙역"},
            now=datetime(2026, 11, 19, 20, 0, tzinfo=SEOUL),
            awaiting=["travel_mode"],
        )
        self.assertEqual(turn["fields"], {"travel_mode": "walk"})


if __name__ == "__main__":
    unittest.main()
