from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from backend.app.agents.parsing import extract_explicit_fields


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


if __name__ == "__main__":
    unittest.main()
