from __future__ import annotations

import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from backend.app.agents import travel_modes
from backend.app.agents.logging_agent import subscribe_logging_agent
from backend.app.agents.planner import ROUTE_CHECK_LIMIT, PlannerAgent
from backend.app.config import get_settings
from backend.app.database import initialize_database
from backend.app.events import EventBus
from backend.app.repositories.logs import list_events
from backend.app.services.chat import build_plan_draft
from backend.app.tools.contracts import failure, success


SEOUL = timezone(timedelta(hours=9), name="Asia/Seoul")


class ScriptedAnalyzer:
    """Returns one prepared model judgment per turn and records what it was shown."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.calls = []

    def analyze(self, message, *, previous, now, awaiting=(), dialogue=None):
        self.calls.append({"message": message, "previous": dict(previous), "dialogue": dict(dialogue or {})})
        return {"reason": "테스트 판단", **self.turns.pop(0)}


class EchoAnalyzer:
    """Mimics the model echoing the whole request as the origin."""

    def analyze(self, message, *, previous, now, awaiting=(), dialogue=None):
        return {"reason": "echo", "origin_place": message}


def answer_department(agent, session_id, result, analyzer=None):
    """Answer the department question with 상관없음 so flows about other fields keep their focus."""
    if result.get("missing_fields") != ["department"]:
        return result
    if isinstance(analyzer, ScriptedAnalyzer):
        analyzer.turns.insert(0, {"turn_role": "conditions", "department": "any"})
    return agent.run(session_id=session_id, message="상관없음")


class FailingAnalyzer:
    def analyze(self, message, *, previous, now, awaiting=(), dialogue=None):
        raise PermissionError("simulated LLM rejection")


class FakeRegistry:
    def __init__(self, *, ambiguous=False, candidate_count=2, all_routes_fail=False, no_place=False):
        self.no_place = no_place
        self.ambiguous = ambiguous
        self.candidate_count = candidate_count
        self.all_routes_fail = all_routes_fail
        self.calls = Counter()

    def invoke(self, name, arguments):
        self.calls[name] += 1
        if name == "search_place":
            if self.no_place:
                return failure("NO_RESULT", "일치하는 장소를 찾지 못했습니다.")
            places = [
                {
                    "place_id": "P1",
                    "name": "판교역 신분당선",
                    "address": "경기 성남시 분당구 판교역로 160",
                    "longitude": 127.1111,
                    "latitude": 37.3947,
                }
            ]
            if self.ambiguous:
                places.append(
                    {
                        "place_id": "P2",
                        "name": "판교역",
                        "address": "충남 서천군 판교면",
                        "longitude": 126.68,
                        "latitude": 36.15,
                    }
                )
            return success({"ambiguous": self.ambiguous, "candidates": places})
        if name == "search_nearby_institutions":
            candidates = [
                {
                    "institution_id": f"C{i}",
                    "institution_type": "pharmacy",
                    "name": f"후보{i}약국",
                    "address": f"경기 성남시 테스트로 {i}",
                    "longitude": 127.12 + i / 1000,
                    "latitude": 37.40 + i / 1000,
                }
                for i in range(1, self.candidate_count + 1)
            ]
            return success({"candidates": candidates})
        if name == "get_institution_detail":
            sequence = int(arguments["institution_id"][1:])
            close_at = (
                "2026-11-19T21:04:00+09:00"
                if sequence == 1
                else "2026-11-19T22:30:00+09:00"
            )
            return success(
                {
                    "institution_id": arguments["institution_id"],
                    "name": f"{arguments['institution_id']}약국",
                    "address": "경기 성남시 테스트로",
                    "longitude": 127.12 + sequence / 1000,
                    "latitude": 37.40 + sequence / 1000,
                    "hours_status": "confirmed",
                    "opening_intervals": [
                        {
                            "start": "2026-11-19T09:00:00+09:00",
                            "end": close_at,
                        }
                    ],
                }
            )
        if name == "get_driving_route":
            if self._route_fails(arguments["destination"]):
                return failure("ROUTE_UNAVAILABLE", "차량 경로 코드 104로 이동시간을 확인할 수 없습니다.")
            return success(
                {
                    "mode": "future",
                    "duration_seconds": 185,
                    "distance_meters": 523,
                    "departure_at": arguments["departure_at"],
                }
            )
        if name == "get_driving_routes":
            return success({"mode": "current", "routes": [
                {"key": item["key"], "ok": not self._route_fails(item),
                 "duration_seconds": None if self._route_fails(item) else 185}
                for item in arguments["destinations"]
            ]})
        if name == "get_walking_route":
            if self._route_fails(arguments["destination"]):
                return failure("ROUTE_UNAVAILABLE", "도보 경로를 확인할 수 없습니다 (TMAP 오류 코드 3102).")
            return success({"duration_seconds": 900, "distance_meters": 1100})
        raise AssertionError(name)

    def _route_fails(self, destination):
        return self.all_routes_fail or destination["longitude"] < 127.122


class PlannerGraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        database_path = Path(self.temp.name) / "planner-agent.db"
        initialize_database(database_path)
        self.settings = replace(
            get_settings(),
            database_path=database_path,
            openai_api_key="",
            openai_model="",
            replan_limit=5,
            tmap_app_key="",
        )
        self.now = datetime(2026, 11, 19, 20, 0, tzinfo=SEOUL)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_route_failure_replans_and_selects_next_candidate(self) -> None:
        registry = FakeRegistry()
        bus = EventBus()
        subscribe_logging_agent(bus, self.settings.database_path)
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
            publisher=bus,
        )
        result = agent.run(
            session_id="replan-session",
            message="성남 판교역에서 오늘 21시에 출발해 차로 20분 안에 갈 약국 찾아줘",
        )

        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")
        self.assertEqual(result["replan_count"], 1)
        self.assertEqual(result["exclusions"][0]["code"], "route_unavailable")
        self.assertIn("마감까지 4분", result["exclusions"][0]["reason"])
        self.assertIn("경로 코드 104", result["exclusions"][0]["reason"])
        self.assertIn("제외 후보", result["final_answer"])
        self.assertIn("의료 상담을 대신하지 않습니다", result["final_answer"])

        plan_draft = build_plan_draft(result)
        self.assertIsNotNone(plan_draft)
        self.assertEqual(plan_draft.institution_id, "C2")
        self.assertEqual(plan_draft.travel_duration_seconds, 185)

        events = list_events(self.settings.database_path, session_id="replan-session")
        entered = [event["stage"] for event in events if event["event_type"] == "stage.entered"]
        exited = [event["stage"] for event in events if event["event_type"] == "stage.exited"]
        self.assertTrue(entered)
        self.assertCountEqual(entered, exited)
        self.assertTrue(all(event["duration_ms"] is not None for event in events if event["event_type"] == "stage.exited"))

    def test_missing_departure_defaults_to_current_time_for_representative_flow(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        result = agent.run(
            session_id="default-now-session",
            message="성남 판교역에서 차로 20분 안에 갈 약국 찾아줘",
        )

        self.assertEqual(result["parsed_request"]["departure_at"], self.now)
        self.assertTrue(result["parsed_request"]["departure_was_defaulted"])
        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")

    def test_follow_up_keeps_origin_and_reuses_non_route_results(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        first = agent.run(
            session_id="memory-session",
            message="성남 판교역에서 오늘 21시에 출발해 차로 20분 안에 갈 약국 찾아줘",
        )
        counts_after_first = registry.calls.copy()
        second = agent.run(
            session_id="memory-session",
            message="30분 뒤에 출발하면?",
        )

        self.assertEqual(
            second["parsed_request"]["origin_longitude"],
            first["parsed_request"]["origin_longitude"],
        )
        self.assertEqual(second["parsed_request"]["departure_at"].hour, 21)
        self.assertEqual(second["parsed_request"]["departure_at"].minute, 30)
        self.assertEqual(registry.calls["search_place"], counts_after_first["search_place"])
        self.assertEqual(
            registry.calls["search_nearby_institutions"],
            counts_after_first["search_nearby_institutions"],
        )
        self.assertEqual(
            registry.calls["get_institution_detail"],
            counts_after_first["get_institution_detail"],
        )
        self.assertGreater(
            registry.calls["get_driving_route"],
            counts_after_first["get_driving_route"],
        )

    def test_replan_limit_stops_with_reason(self) -> None:
        registry = FakeRegistry(candidate_count=3, all_routes_fail=True)
        settings = replace(self.settings, replan_limit=1)
        agent = PlannerAgent(
            settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        result = agent.run(
            session_id="limit-session",
            message="성남 판교역에서 오늘 21시에 출발해 차로 20분 안에 갈 약국 찾아줘",
        )
        self.assertEqual(result["replan_count"], 1)
        self.assertEqual(len(result["exclusions"]), 2)
        self.assertIn("재계획 상한 1회", result["stop_reason"])

    def test_ambiguous_place_asks_user_before_institution_search(self) -> None:
        registry = FakeRegistry(ambiguous=True)
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        result = agent.run(
            session_id="ambiguous-session",
            message="판교역에서 출발할래",
        )
        self.assertIn("2번. 판교역 (충남 서천군 판교면)", result["clarification"])
        self.assertEqual(registry.calls["search_place"], 1)
        self.assertEqual(registry.calls["search_nearby_institutions"], 0)

    def test_ambiguous_origin_resumes_only_after_a_valid_selection(self) -> None:
        for reply in ("2번이요", "판교역"):
            with self.subTest(reply=reply):
                registry = FakeRegistry(ambiguous=True)
                agent = PlannerAgent(self.settings, registry=registry, analyzer=None, now=lambda: self.now)
                first = agent.run(session_id="choose", message="판교역에서 오늘 21시에 약국 20분 이내")
                retry = agent.run(session_id="choose", message="9번")
                self.assertEqual(retry["clarification"], first["clarification"])
                self.assertEqual(retry["replan_count"], 0)
                self.assertEqual(registry.calls["search_nearby_institutions"], 0)
                result = agent.run(session_id="choose", message=reply)
                request = result["parsed_request"]
                self.assertEqual(request["origin_place_id"], "P2")
                self.assertEqual(request["origin_longitude"], 126.68)
                self.assertEqual(request["institution_type"], "pharmacy")
                self.assertEqual(request["max_travel_seconds"], 1200)
                self.assertEqual(request["departure_at"].hour, 21)
                self.assertTrue(result["selected_candidate"])
                self.assertEqual(registry.calls["search_place"], 1)
                self.assertEqual(result["origin_choices"], [])

    def test_short_place_name_selects_or_narrows_displayed_candidates(self) -> None:
        for last_name in ("마금산원탕보양온천", "로봇랜드 주차장"):
            with self.subTest(last_name=last_name):
                places = [
                    {"place_id": str(i), "name": name, "address": "경남 창원시",
                     "longitude": 128.5 + i / 100, "latitude": 35.2}
                    for i, name in enumerate(("주남저수지", "마산로봇랜드", last_name))
                ]
                registry = Mock()
                registry.invoke.return_value = success({"ambiguous": True, "candidates": places})
                agent = PlannerAgent(self.settings, registry=registry, analyzer=None, now=lambda: self.now)
                agent.run(session_id="changwon", message="창원")
                result = agent.run(session_id="changwon", message="로봇랜드")
                if last_name == "로봇랜드 주차장":
                    self.assertEqual(result["origin_choices"], places[1:])
                    self.assertNotIn("주남저수지", result["clarification"])
                    self.assertNotIn("origin_place_id", result["parsed_request"])
                    result = agent.run(session_id="changwon", message="1번")
                self.assertEqual(result["parsed_request"]["origin_name"], "마산로봇랜드")
                self.assertEqual(result["parsed_request"]["origin_longitude"], places[1]["longitude"])
                self.assertNotIn("origin", result["missing_fields"])
                registry.invoke.assert_called_once_with("search_place", {"query": "창원", "region_hint": None})

    def test_rule_path_reset_keeps_constraints(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(self.settings, registry=registry, analyzer=None, now=lambda: self.now)
        before = agent.run(session_id="reset", message="판교역에서 오늘 21시에 약국 20분 이내")
        reset = agent.run(session_id="reset", message="음 거기말고 출발지 재설정할래")
        self.assertEqual(reset["missing_fields"], ["origin"])
        self.assertNotIn("origin_query", reset["parsed_request"])
        after = agent.run(session_id="reset", message="판교역")
        for key in ("institution_type", "departure_at", "max_travel_seconds"):
            self.assertEqual(after["parsed_request"][key], before["parsed_request"][key])
        self.assertTrue(after["selected_candidate"])

    def test_explicit_replacement_is_searched_in_same_turn(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(self.settings, registry=registry, analyzer=None, now=lambda: self.now)
        agent.run(session_id="replace", message="마산로봇랜드")
        result = agent.run(session_id="replace", message="출발지를 창원중앙역으로 재설정할래")
        self.assertEqual(result["parsed_request"]["origin_query"], "창원중앙역")
        self.assertEqual(registry.calls["search_place"], 2)

    def test_graph_contains_required_execution_nodes(self) -> None:
        agent = PlannerAgent(
            self.settings,
            registry=FakeRegistry(),
            analyzer=None,
            now=lambda: self.now,
        )
        mermaid = agent.graph_mermaid()
        for node in (
            "analyze_request",
            "build_plan",
            "execute_tools",
            "judge_constraints",
            "replan",
            "generate_response",
        ):
            self.assertIn(node, mermaid)


    def test_bare_place_name_is_used_as_origin_and_asks_remaining_fields(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        result = agent.run(session_id="bare-place-session", message="창원 중앙역")

        self.assertEqual(result["parsed_request"]["origin_query"], "창원 중앙역")
        self.assertEqual(registry.calls["search_place"], 1)
        self.assertEqual(registry.calls["search_nearby_institutions"], 0)
        self.assertCountEqual(
            result["missing_fields"],
            ["institution_type", "departure_at", "max_travel_seconds"],
        )
        self.assertIn("기관 종류", result["clarification"])
        self.assertIn("최대 이동시간", result["clarification"])

    def test_bare_place_then_conditions_completes_search(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        agent.run(session_id="bare-place-follow-up", message="창원 중앙역")
        result = agent.run(
            session_id="bare-place-follow-up",
            message="오늘 21시에 차로 20분 안에 갈 약국",
        )

        self.assertEqual(result["parsed_request"]["origin_query"], "창원 중앙역")
        self.assertEqual(registry.calls["search_place"], 1)
        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")

    def test_message_without_place_lists_every_missing_field(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        result = agent.run(session_id="no-place-session", message="약국 찾아줘")

        self.assertEqual(registry.calls["search_place"], 0)
        self.assertIn("출발지", result["clarification"])
        self.assertIn("최대 이동시간", result["clarification"])
        self.assertNotIn("institution_type", result["missing_fields"])

    def test_explicit_travel_limit_survives_analyzer_timeout(self) -> None:
        cases = (
            ("병원으로, 최대 20분, 20분뒤 출발", 20),
            ("병원으로 최대 35분 20분 뒤 출발", 35),
            ("20분 뒤 출발, 병원으로, 이동시간은 15분", 15),
        )
        for reply, minutes in cases:
            with self.subTest(reply=reply):
                analyzer = Mock()
                analyzer.analyze.side_effect = TimeoutError()
                registry = FakeRegistry()
                agent = PlannerAgent(
                    self.settings, registry=registry, analyzer=analyzer, now=lambda: self.now
                )
                agent.run(session_id="timeout", message="창원중앙역")
                result = answer_department(agent, "timeout", agent.run(session_id="timeout", message=reply))
                request = result["parsed_request"]
                self.assertEqual(request["origin_query"], "창원중앙역")
                self.assertEqual(request["institution_type"], "hospital")
                self.assertEqual(request["departure_at"], self.now + timedelta(minutes=20))
                self.assertEqual(request["max_travel_seconds"], minutes * 60)
                self.assertEqual(result["missing_fields"], [])
                self.assertEqual(registry.calls["search_place"], 1)
                self.assertTrue(result["selected_candidate"])

    def test_llm_failure_records_exception_type_only(self) -> None:
        bus = EventBus()
        subscribe_logging_agent(bus, self.settings.database_path)
        agent = PlannerAgent(
            self.settings,
            registry=FakeRegistry(),
            analyzer=FailingAnalyzer(),
            now=lambda: self.now,
            publisher=bus,
        )
        agent.run(session_id="llm-failure-session", message="창원 중앙역")

        events = list_events(self.settings.database_path, session_id="llm-failure-session")
        analysis = next(
            event for event in events if event["event_type"] == "analysis.completed"
        )
        self.assertEqual(analysis["payload"]["source"], "rules_fallback")
        self.assertEqual(analysis["payload"]["llm_error_type"], "PermissionError")
        self.assertNotIn("simulated", str(analysis["payload"]))


    def test_scope_phrase_with_eseo_does_not_replace_resolved_origin(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        agent.run(session_id="scope-session", message="창원중앙역")
        result = agent.run(
            session_id="scope-session",
            message=(
                "병원에 갈거고 오후 9시에 출발할거야. 이동시간은 상관없고 "
                "창원 권역 내에서 내가 도착했을때 문이열려있는곳을 찾아줘"
            ),
        )
        result = answer_department(agent, "scope-session", result)

        self.assertEqual(result["parsed_request"]["origin_query"], "창원중앙역")
        self.assertEqual(registry.calls["search_place"], 1)
        self.assertEqual(result["parsed_request"]["max_travel_seconds"], 180 * 60)
        self.assertEqual(result["parsed_request"]["institution_type"], "hospital")
        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")


    def test_unknown_place_asks_again_and_keeps_other_conditions(self) -> None:
        registry = FakeRegistry(no_place=True)
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        first = agent.run(
            session_id="unknown-place-session",
            message="없는장소역에서 오늘 21시에 출발해 차로 20분 안에 갈 약국 찾아줘",
        )

        self.assertIn("‘없는장소역’ 장소를 찾지 못했어요", first["clarification"])
        self.assertNotIn("origin_query", first["parsed_request"])
        self.assertEqual(first["parsed_request"]["institution_type"], "pharmacy")
        self.assertEqual(first["missing_fields"], ["origin"])
        self.assertEqual(first["stop_reason"], "")

        registry.no_place = False
        second = agent.run(session_id="unknown-place-session", message="판교역")

        self.assertEqual(second["parsed_request"]["origin_query"], "판교역")
        self.assertEqual(second["parsed_request"]["max_travel_seconds"], 20 * 60)
        self.assertEqual(second["selected_candidate"]["institution_id"], "C2")


    def test_past_departure_moves_to_tomorrow_and_says_so(self) -> None:
        agent = PlannerAgent(
            self.settings,
            registry=FakeRegistry(),
            analyzer=None,
            now=lambda: self.now,
        )
        first = agent.run(
            session_id="rollover-session",
            message="판교역에서 오후 7시에 출발해 차로 20분 안에 갈 약국 찾아줘",
        )

        self.assertEqual(first["parsed_request"]["departure_at"].day, 20)
        self.assertTrue(first["final_answer"].startswith("오늘 19:00은 이미 지나서 내일(11/20)"))

        second = agent.run(session_id="rollover-session", message="병원으로 바꿔줘")
        self.assertEqual(second["parsed_request"]["departure_at"].day, 20)
        self.assertNotIn("이미 지나서", second["final_answer"])


    def test_unlabelled_times_require_confirmation_before_search(self) -> None:
        for choice, delay, travel in (("1번", 0, 20), ("출발만", 20, None), ("둘 다요", 20, 20)):
            with self.subTest(choice=choice):
                registry = FakeRegistry()
                agent = PlannerAgent(self.settings, registry=registry, analyzer=None, now=lambda: self.now)
                agent.run(session_id="times", message="창원중앙역")
                for message in ("20분 20분", "병원 20분"):
                    result = agent.run(session_id="times", message=message)
                    self.assertIn("아니면 둘 다인가요?", result["final_answer"])
                    self.assertEqual(result["tool_calls"], [])
                    self.assertNotIn("departure_at", result["parsed_request"])
                    self.assertNotIn("max_travel_seconds", result["parsed_request"])
                self.assertEqual(registry.calls["search_nearby_institutions"], 0)
                result = agent.run(session_id="times", message=choice)
                request = result["parsed_request"]
                self.assertEqual(request["origin_query"], "창원중앙역")
                self.assertEqual(request["institution_type"], "hospital")
                self.assertEqual(request["departure_at"], self.now + timedelta(minutes=delay))
                self.assertEqual(result["pending_time_pair"], [])
                if travel is None:
                    self.assertEqual(result["missing_fields"], ["max_travel_seconds"])
                    self.assertNotIn("max_travel_seconds", request)
                    self.assertEqual(registry.calls["search_nearby_institutions"], 0)
                else:
                    self.assertEqual(request["max_travel_seconds"], travel * 60)
                    result = answer_department(agent, "times", result)
                    self.assertTrue(result["selected_candidate"])

    def test_explained_times_replace_pending_pair(self) -> None:
        agent = PlannerAgent(self.settings, registry=FakeRegistry(), analyzer=None, now=lambda: self.now)
        result = agent.run(session_id="correct", message="창원중앙역에서 병원 15분, 30분")
        self.assertIn("30분 뒤 출발해서 차로 최대 15분", result["clarification"])
        self.assertEqual(result["tool_calls"], [])
        result = answer_department(
            agent, "correct", agent.run(session_id="correct", message="15분 뒤 출발, 최대 30분")
        )
        self.assertEqual(result["pending_time_pair"], [])
        self.assertEqual(result["parsed_request"]["max_travel_seconds"], 30 * 60)
        self.assertEqual(result["parsed_request"]["departure_at"], self.now + timedelta(minutes=15))
        self.assertTrue(result["selected_candidate"])

    def test_bare_minutes_answer_fills_the_asked_travel_limit(self) -> None:
        registry = FakeRegistry()
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=None,
            now=lambda: self.now,
        )
        first = agent.run(session_id="answer-minutes-session", message="판교역에서 오늘 21시에 약국")
        self.assertEqual(first["missing_fields"], ["max_travel_seconds"])

        second = agent.run(session_id="answer-minutes-session", message="20분")

        self.assertEqual(second["parsed_request"]["max_travel_seconds"], 20 * 60)
        self.assertEqual(second["selected_candidate"]["institution_id"], "C2")

    def test_bare_minutes_without_question_is_not_a_travel_limit(self) -> None:
        agent = PlannerAgent(
            self.settings,
            registry=FakeRegistry(),
            analyzer=None,
            now=lambda: self.now,
        )
        agent.run(
            session_id="no-question-session",
            message="판교역에서 오늘 21시에 출발해 차로 20분 안에 갈 약국 찾아줘",
        )
        second = agent.run(session_id="no-question-session", message="10분")

        self.assertEqual(second["parsed_request"]["max_travel_seconds"], 20 * 60)


    def test_echoed_llm_origin_is_rejected_and_logged(self) -> None:
        registry = FakeRegistry()
        bus = EventBus()
        subscribe_logging_agent(bus, self.settings.database_path)
        agent = PlannerAgent(
            self.settings,
            registry=registry,
            analyzer=EchoAnalyzer(),
            now=lambda: self.now,
            publisher=bus,
        )
        result = agent.run(session_id="echo-session", message="약국 찾아줘")

        self.assertNotIn("origin_query", result["parsed_request"])
        self.assertEqual(registry.calls["search_place"], 0)
        self.assertIn("출발지", result["clarification"])
        events = list_events(self.settings.database_path, session_id="echo-session")
        analysis = next(event for event in events if event["event_type"] == "llm.decision")
        self.assertEqual(analysis["payload"]["llm_rejected_fields"], ["origin_query"])

    def test_bare_place_misread_as_a_pick_still_searches_the_place(self) -> None:
        registry = FakeRegistry()
        bus = EventBus()
        subscribe_logging_agent(bus, self.settings.database_path)
        analyzer = ScriptedAnalyzer({"turn_role": "select_origin", "selected_choices": [1]})
        agent = PlannerAgent(
            self.settings, registry=registry, analyzer=analyzer, now=lambda: self.now, publisher=bus
        )
        result = agent.run(session_id="bare-session", message="판교역")

        self.assertEqual(result["parsed_request"]["origin_query"], "판교역")
        self.assertEqual(registry.calls["search_place"], 1)
        events = list_events(self.settings.database_path, session_id="bare-session")
        analysis = next(event for event in events if event["event_type"] == "llm.decision")
        self.assertEqual(analysis["payload"]["rule_filled_fields"], ["origin_query"])
        self.assertEqual(analysis["payload"]["llm_rejected_fields"], ["selected_choices"])

    def test_department_follow_up_keeps_the_resolved_origin(self) -> None:
        # Session 93d5ce22: after a result, "일단 내과로 찾아줘" came back with
        # 내과 as the origin and a stray candidate number.
        registry = PlacesRegistry()
        bus = EventBus()
        subscribe_logging_agent(bus, self.settings.database_path)
        analyzer = ScriptedAnalyzer(
            conditions(
                origin_place="창원중앙역",
                institution_type="hospital",
                departure={"kind": "now"},
                travel_limit={"kind": "minutes", "minutes": 30},
            ),
            {
                "turn_role": "select_origin",
                "selected_choices": [1],
                "origin_place": "내과",
                "institution_type": "hospital",
            },
        )
        agent = PlannerAgent(
            self.settings, registry=registry, analyzer=analyzer, now=lambda: self.now, publisher=bus
        )
        agent.run(session_id="dept-session", message="창원중앙역에서 병원 30분 안에")

        result = agent.run(session_id="dept-session", message="일단 내과로 찾아줘")

        request = result["parsed_request"]
        self.assertEqual(request["origin_query"], "창원중앙역")
        self.assertEqual(request["origin_longitude"], 128.69)
        self.assertEqual(request["max_travel_seconds"], 1800)
        self.assertEqual(registry.queries, ["창원중앙역"])
        events = list_events(self.settings.database_path, session_id="dept-session")
        # list_events returns the newest event first.
        analysis = next(event for event in events if event["event_type"] == "llm.decision")
        self.assertIn("origin_query", analysis["payload"]["llm_rejected_fields"])


ROBOT_LAND = [
    {"place_id": "R1", "name": "마산로봇랜드", "address": "경남 창원시 마산합포구 구산면 로봇랜드로 250",
     "longitude": 128.57, "latitude": 35.10},
    {"place_id": "R2", "name": "로봇랜드 본사", "address": "인천 서구 로봇랜드로 155-11",
     "longitude": 126.63, "latitude": 37.53},
    {"place_id": "R3", "name": "로봇체험관", "address": "인천 서구 청라대로 10",
     "longitude": 126.64, "latitude": 37.54},
]
CHANGWON = [
    {"place_id": "W1", "name": "주남저수지", "address": "경남 창원시 의창구 동읍 월잠리",
     "longitude": 128.67, "latitude": 35.31},
    {"place_id": "W2", "name": "마산로봇랜드", "address": "경남 창원시 마산합포구 구산면 로봇랜드로 250",
     "longitude": 128.57, "latitude": 35.10},
    {"place_id": "W3", "name": "창원시청", "address": "경남 창원시 성산구 중앙대로 151",
     "longitude": 128.68, "latitude": 35.23},
]
STATION = {"place_id": "S1", "name": "창원중앙역", "address": "경남 창원시 의창구 용동로 107",
           "longitude": 128.69, "latitude": 35.25}


class PlacesRegistry(FakeRegistry):
    """FakeRegistry whose place search returns the listed candidates per query."""

    PLACES = {"로봇랜드": ROBOT_LAND, "창원": CHANGWON, "창원중앙역": [STATION]}

    def invoke(self, name, arguments):
        if name == "search_place":
            self.calls[name] += 1
            self.queries = [*getattr(self, "queries", []), arguments["query"]]
            places = self.PLACES.get(arguments["query"])
            if places is None:
                return failure("NO_RESULT", "일치하는 장소를 찾지 못했습니다.")
            return success({"ambiguous": len(places) > 1, "candidates": places})
        return super().invoke(name, arguments)


def conditions(**values):
    return {"turn_role": "conditions", **values}


class ConversationTurnTests(unittest.TestCase):
    """Representative conversations: the model judges each turn, code validates and runs Tools."""

    def setUp(self) -> None:
        self.settings = replace(get_settings(), openai_api_key="", openai_model="", replan_limit=5, tmap_app_key="")
        self.now = datetime(2026, 11, 19, 20, 0, tzinfo=SEOUL)

    def agent(self, analyzer, registry=None):
        self.registry = registry or PlacesRegistry()
        return PlannerAgent(self.settings, registry=self.registry, analyzer=analyzer, now=lambda: self.now)

    def test_place_name_reply_selects_from_displayed_list_without_new_search(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="창원"),
            {"turn_role": "select_origin", "selected_choices": [2]},
        )
        agent = self.agent(analyzer)
        first = agent.run(session_id="s", message="창원")
        self.assertIn("2번. 마산로봇랜드", first["clarification"])

        result = agent.run(session_id="s", message="로봇랜드")

        request = result["parsed_request"]
        self.assertEqual(request["origin_name"], "마산로봇랜드")
        self.assertEqual(request["origin_longitude"], 128.57)
        self.assertEqual(self.registry.queries, ["창원"])
        seen = analyzer.calls[1]["dialogue"]
        self.assertEqual(seen["origin_choices"], CHANGWON)
        self.assertIn("‘창원’ 검색 결과", seen["last_question"])
        self.assertEqual(result["origin_choices"], [])
        self.assertIn("기관 종류", result["clarification"])

    def test_region_reply_selects_one_or_narrows_to_matching_candidates(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="로봇랜드"),
            {"turn_role": "select_origin", "selected_choices": [1]},
        )
        agent = self.agent(analyzer)
        agent.run(session_id="one", message="로봇랜드")
        result = agent.run(session_id="one", message="창원")
        self.assertEqual(result["parsed_request"]["origin_place_id"], "R1")
        self.assertEqual(self.registry.calls["search_place"], 1)

        analyzer = ScriptedAnalyzer(
            conditions(origin_place="로봇랜드"),
            {"turn_role": "select_origin", "selected_choices": [2, 3]},
            {"turn_role": "select_origin", "selected_choices": [2]},
        )
        agent = self.agent(analyzer)
        agent.run(session_id="two", message="로봇랜드")
        narrowed = agent.run(session_id="two", message="인천")
        self.assertEqual(narrowed["origin_choices"], ROBOT_LAND[1:])
        self.assertIn("1번. 로봇랜드 본사", narrowed["final_answer"])
        self.assertNotIn("마산로봇랜드", narrowed["final_answer"])
        self.assertEqual(narrowed["tool_calls"], [])
        # Numbers now refer to the narrowed list the user just saw.
        result = agent.run(session_id="two", message="체험관 쪽")
        self.assertEqual(analyzer.calls[2]["dialogue"]["origin_choices"], ROBOT_LAND[1:])
        self.assertEqual(result["parsed_request"]["origin_place_id"], "R3")
        self.assertEqual(self.registry.calls["search_place"], 1)

    def test_selection_outside_the_displayed_list_asks_again(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="로봇랜드"),
            {"turn_role": "select_origin", "selected_choices": [7]},
        )
        agent = self.agent(analyzer)
        first = agent.run(session_id="s", message="로봇랜드")
        retry = agent.run(session_id="s", message="그거")
        self.assertEqual(retry["clarification"], first["clarification"])
        self.assertNotIn("origin_place_id", retry["parsed_request"])
        self.assertEqual(self.registry.calls["search_place"], 1)
        self.assertEqual(self.registry.calls["search_nearby_institutions"], 0)

    def test_numbered_reply_selects_without_a_model_call(self) -> None:
        analyzer = ScriptedAnalyzer(conditions(origin_place="로봇랜드", institution_type="pharmacy",
                                               travel_limit={"kind": "minutes", "minutes": 20}))
        agent = self.agent(analyzer)
        agent.run(session_id="s", message="로봇랜드에서 약국 20분 이내")
        result = agent.run(session_id="s", message="1번이요")
        self.assertEqual(len(analyzer.calls), 1)
        self.assertEqual(result["analysis_source"], "choice_number")
        self.assertEqual(result["parsed_request"]["origin_place_id"], "R1")
        self.assertTrue(result["selected_candidate"])

    def test_condition_reply_keeps_origin_and_searches_immediately(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="창원중앙역"),
            conditions(
                institution_type="hospital",
                travel_limit={"kind": "minutes", "minutes": 20},
                departure={"kind": "relative", "offset_minutes": 20},
            ),
        )
        agent = self.agent(analyzer)
        agent.run(session_id="s", message="창원중앙역")
        result = answer_department(
            agent, "s", agent.run(session_id="s", message="병원으로, 최대 20분, 20분 뒤 출발"), analyzer
        )

        request = result["parsed_request"]
        self.assertEqual(request["origin_name"], "창원중앙역")
        self.assertEqual(request["institution_type"], "hospital")
        self.assertEqual(request["max_travel_seconds"], 20 * 60)
        self.assertEqual(request["departure_at"], self.now + timedelta(minutes=20))
        self.assertEqual(self.registry.calls["search_place"], 1)
        self.assertTrue(result["selected_candidate"])

    def test_unclear_minutes_are_confirmed_before_search(self) -> None:
        for answer, turn, delay, travel in (
            ("둘 다", conditions(travel_limit={"kind": "minutes", "minutes": 20},
                                departure={"kind": "relative", "offset_minutes": 20}), 20, 20),
            ("출발 시간이야", conditions(departure={"kind": "relative", "offset_minutes": 20}), 20, None),
            ("이동시간", conditions(travel_limit={"kind": "minutes", "minutes": 20}), 0, 20),
        ):
            with self.subTest(answer=answer):
                analyzer = ScriptedAnalyzer(
                    conditions(origin_place="창원중앙역", institution_type="hospital"),
                    {"turn_role": "unclear_time", "unclear_durations": [20, 20],
                     "travel_limit": {"kind": "minutes", "minutes": 20}},
                    turn,
                )
                agent = self.agent(analyzer)
                agent.run(session_id="s", message="창원중앙역에서 병원")
                asked = agent.run(session_id="s", message="20분 20분")
                self.assertEqual(
                    asked["final_answer"],
                    "차로 최대 20분이라는 뜻인가요, 20분 뒤 출발한다는 뜻인가요, 아니면 둘 다인가요?",
                )
                self.assertNotIn("max_travel_seconds", asked["parsed_request"])
                self.assertEqual(asked["tool_calls"], [])

                result = agent.run(session_id="s", message=answer)
                self.assertEqual(analyzer.calls[2]["dialogue"]["pending_durations"], [20, 20])
                self.assertIn("둘 다인가요", analyzer.calls[2]["dialogue"]["last_question"])
                request = result["parsed_request"]
                self.assertEqual(request["origin_name"], "창원중앙역")
                self.assertEqual(request["departure_at"], self.now + timedelta(minutes=delay))
                self.assertEqual(result["pending_time_pair"], [])
                if travel is None:
                    self.assertEqual(result["missing_fields"], ["max_travel_seconds"])
                    self.assertEqual(self.registry.calls["search_nearby_institutions"], 0)
                else:
                    self.assertEqual(request["max_travel_seconds"], travel * 60)
                    result = answer_department(agent, "s", result, analyzer)
                    self.assertTrue(result["selected_candidate"])
                self.assertEqual(self.registry.calls["search_place"], 1)

    def test_unclear_time_without_the_minutes_in_message_is_ignored(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="창원중앙역"),
            {"turn_role": "unclear_time", "unclear_durations": [30, 30], "institution_type": "hospital"},
        )
        agent = self.agent(analyzer)
        agent.run(session_id="s", message="창원중앙역")
        result = agent.run(session_id="s", message="병원으로 할게")
        self.assertEqual(result["pending_time_pair"], [])
        self.assertEqual(result["parsed_request"]["institution_type"], "hospital")
        self.assertIn("최대 몇 분까지 이동할 수 있으세요?", result["clarification"])

    def test_origin_reset_clears_only_origin_and_next_place_is_searched(self) -> None:
        full = conditions(origin_place="창원중앙역", institution_type="pharmacy",
                          travel_limit={"kind": "minutes", "minutes": 20})
        analyzer = ScriptedAnalyzer(
            full,
            {"turn_role": "reset_origin"},
            conditions(origin_place="로봇랜드"),
            {"turn_role": "select_origin", "selected_choices": [1]},
        )
        agent = self.agent(analyzer)
        before = agent.run(session_id="s", message="창원중앙역에서 약국 20분 이내")
        calls = self.registry.calls.copy()

        reset = agent.run(session_id="s", message="거기 말고 출발지 다시 정할래")
        self.assertEqual(self.registry.calls, calls)
        self.assertEqual(reset["final_answer"], "새로 어디에서 출발할까요? 역 이름이나 주소를 알려 주세요.")
        self.assertEqual(reset["missing_fields"], ["origin"])
        self.assertFalse(any(key.startswith("origin_") for key in reset["parsed_request"]))
        for key in ("institution_type", "departure_at", "max_travel_seconds"):
            self.assertEqual(reset["parsed_request"][key], before["parsed_request"][key])

        agent.run(session_id="s", message="로봇랜드")
        result = agent.run(session_id="s", message="마산")
        self.assertEqual(result["parsed_request"]["origin_place_id"], "R1")
        self.assertEqual(result["parsed_request"]["institution_type"], "pharmacy")
        self.assertTrue(result["selected_candidate"])

    def test_change_with_new_place_is_applied_in_the_same_turn(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="로봇랜드", institution_type="pharmacy",
                       travel_limit={"kind": "minutes", "minutes": 20}),
            {"turn_role": "select_origin", "selected_choices": [1]},
            conditions(origin_place="창원중앙역"),
        )
        agent = self.agent(analyzer)
        agent.run(session_id="s", message="로봇랜드에서 약국 20분 이내")
        before = agent.run(session_id="s", message="창원에 있는 거")
        result = agent.run(session_id="s", message="거기 말고 창원중앙역으로 바꿔줘")
        request = result["parsed_request"]
        self.assertEqual(request["origin_place_id"], "S1")
        self.assertEqual(request["max_travel_seconds"], before["parsed_request"]["max_travel_seconds"])
        self.assertEqual(self.registry.queries, ["로봇랜드", "창원중앙역"])
        self.assertTrue(result["selected_candidate"])

    def test_reset_label_without_an_origin_does_not_erase_conditions(self) -> None:
        analyzer = ScriptedAnalyzer({"turn_role": "reset_origin", "institution_type": "hospital"})
        agent = self.agent(analyzer)
        result = agent.run(session_id="s", message="병원 갈래")
        self.assertEqual(result["parsed_request"]["institution_type"], "hospital")
        self.assertNotIn("새로 어디에서", result["final_answer"])

    def test_resolved_origin_is_reused_on_later_turns(self) -> None:
        analyzer = ScriptedAnalyzer(
            conditions(origin_place="창원중앙역", institution_type="pharmacy",
                       travel_limit={"kind": "minutes", "minutes": 20}),
            conditions(institution_type="hospital"),
            conditions(departure={"kind": "relative", "offset_minutes": 10}),
        )
        agent = self.agent(analyzer)
        agent.run(session_id="s", message="창원중앙역에서 약국 20분 이내")
        answer_department(agent, "s", agent.run(session_id="s", message="병원으로 바꿔줘"), analyzer)
        result = agent.run(session_id="s", message="10분 뒤 출발하면?")
        self.assertEqual(self.registry.calls["search_place"], 1)
        self.assertEqual(result["parsed_request"]["institution_type"], "hospital")
        self.assertTrue(result["selected_candidate"])


class DepartmentRegistry(FakeRegistry):
    """Hospitals with NMC-style departments, hours and per-place drive times.

    ``places`` maps an id to (departments, duty_div_name, lat_offset, close_hhmm, route_seconds);
    route_seconds None means the route lookup fails.
    """

    ORIGIN = (127.1111, 37.3947)

    def __init__(self, places):
        super().__init__()
        self.places = places

    def _coords(self, place_id):
        index = list(self.places).index(place_id) + 1
        return self.ORIGIN[0] + index / 1000, self.ORIGIN[1] + self.places[place_id][2]

    def invoke(self, name, arguments):
        if name == "search_nearby_institutions":
            self.calls[name] += 1
            candidates = []
            for place_id, (_, kind, *_rest) in self.places.items():
                longitude, latitude = self._coords(place_id)
                candidates.append({
                    "institution_id": place_id, "institution_type": "hospital", "name": f"{place_id}의원",
                    "address": "경기 성남시 테스트로", "longitude": longitude, "latitude": latitude,
                    "duty_div_name": kind,
                })
            return success({"candidates": candidates})
        if name == "get_institution_detail":
            self.calls[name] += 1
            place_id = arguments["institution_id"]
            offered, _, _, close_at, _ = self.places[place_id]
            longitude, latitude = self._coords(place_id)
            return success({
                "institution_id": place_id, "name": f"{place_id}의원", "address": "경기 성남시 테스트로",
                "longitude": longitude, "latitude": latitude, "hours_status": "confirmed",
                "opening_intervals": [{"start": "2026-11-19T09:00:00+09:00", "end": f"2026-11-19T{close_at}:00+09:00"}],
                "departments": offered,
            })
        if name in ("get_driving_route", "get_walking_route"):
            self.calls[name] += 1
            place_id = next(
                key for key in self.places if self._coords(key)[0] == arguments["destination"]["longitude"]
            )
            seconds = self.places[place_id][4]
            if seconds is None:
                return failure("ROUTE_UNAVAILABLE", "경로를 확인할 수 없습니다.")
            if name == "get_walking_route":
                seconds *= 5
            return success({"duration_seconds": seconds})
        if name == "get_driving_routes":
            self.calls[name] += 1
            rows = []
            for item in arguments["destinations"]:
                _, _, lat_offset, _, seconds = self.places[item["key"]]
                # Kakao answers 304 for a place outside its 10 km radius.
                ok = seconds is not None and lat_offset < 0.5
                rows.append({"key": item["key"], "ok": ok, "duration_seconds": seconds if ok else None})
            return success({"mode": "current", "routes": rows})
        return super().invoke(name, arguments)


class DepartmentFlowTests(unittest.TestCase):
    """Decision 2026-11-25: ask the department last, with buttons built from reachable, open hospitals."""

    PLACES = {
        "H1": (["가정의학과", "내과"], "의원", 0.001, "23:00", 300),
        "H2": (["구강내과", "치주과"], "치과의원", 0.002, "23:00", 400),
        "H3": (None, "의원", 0.003, "23:00", 200),             # departments unknown
        "H4": (["피부과"], "의원", 0.004, "20:00", 200),        # already closed
        "H5": (["내과"], "의원", 1.0, "23:00", 5400),           # ~110 km away, outside the 10 km batch radius
        "H6": (["소아청소년과", "내과"], "의원", 0.005, "23:00", None),  # route fails
        "H7": (["이비인후과"], "의원", 0.006, "23:00", 2000),   # over the limit
    }

    def setUp(self) -> None:
        self.settings = replace(get_settings(), openai_api_key="", openai_model="", replan_limit=5, tmap_app_key="")
        self.now = datetime(2026, 11, 19, 20, 0, tzinfo=SEOUL)

    def agent(self, registry, analyzer=None):
        return PlannerAgent(self.settings, registry=registry, analyzer=analyzer, now=lambda: self.now)

    def test_buttons_list_only_reachable_open_departments(self) -> None:
        registry = DepartmentRegistry(self.PLACES)
        agent = self.agent(registry)
        asked = agent.run(session_id="d", message="판교역에서 병원 30분 안에")

        self.assertEqual(asked["missing_fields"], ["department"])
        self.assertEqual(
            [reply["value"] for reply in asked["quick_replies"]], ["내과", "가정의학과", "치과", "상관없음"]
        )
        self.assertEqual(asked["quick_replies"][0]["label"], "내과 · 5분")
        # One batch call for all; only the rows it could not answer (H5 outside
        # the radius, H6 without a route) are routed one by one.
        self.assertEqual(registry.calls["get_driving_routes"], 1)
        self.assertEqual(registry.calls["get_driving_route"], 2)
        # Details are read only for places within the limit (H1, H2, H3, H4).
        self.assertEqual(registry.calls["get_institution_detail"], 4)

        result = agent.run(session_id="d", message="치과")

        self.assertEqual(result["parsed_request"]["department"], "치과")
        self.assertEqual(result["selected_candidate"]["institution_id"], "H2")
        # H1 was skipped for its departments without spending the replan budget.
        self.assertEqual(result["replan_count"], 0)
        self.assertIn("진료과: 치과", result["final_answer"])

    def test_any_department_answer_searches_without_filter(self) -> None:
        agent = self.agent(DepartmentRegistry(self.PLACES))
        agent.run(session_id="any", message="판교역에서 병원 30분 안에")
        result = agent.run(session_id="any", message="상관없음")

        self.assertEqual(result["parsed_request"]["department"], "any")
        self.assertEqual(result["selected_candidate"]["institution_id"], "H1")
        self.assertIn("진료과목: 가정의학과, 내과", result["final_answer"])

    def test_departing_now_routes_every_place_in_one_batch_call(self) -> None:
        places = {f"N{i}": (["내과"], "의원", i / 1000, "23:00", 300) for i in range(1, 9)}
        registry = DepartmentRegistry(places)
        asked = self.agent(registry).run(session_id="many", message="판교역에서 병원 30분 안에")

        self.assertEqual([reply["value"] for reply in asked["quick_replies"]], ["내과", "상관없음"])
        self.assertEqual(registry.calls["get_driving_routes"], 1)
        self.assertEqual(registry.calls["get_driving_route"], 0)
        self.assertEqual(registry.calls["get_institution_detail"], 8)

    def test_future_departure_routes_nearest_places_one_by_one(self) -> None:
        # The batch API has no departure time, so a later departure uses
        # future directions for at most ROUTE_CHECK_LIMIT places.
        places = {f"N{i}": (["내과"], "의원", i / 1000, "23:00", 300) for i in range(1, 13)}
        registry = DepartmentRegistry(places)
        asked = self.agent(registry).run(session_id="later", message="판교역에서 21시 출발 병원 30분 안에")

        self.assertEqual([reply["value"] for reply in asked["quick_replies"]], ["내과", "상관없음"])
        self.assertEqual(registry.calls["get_driving_routes"], 0)
        self.assertEqual(registry.calls["get_driving_route"], ROUTE_CHECK_LIMIT)

    def test_department_named_up_front_skips_the_question(self) -> None:
        registry = DepartmentRegistry(self.PLACES)
        result = self.agent(registry).run(session_id="eye", message="판교역에서 안과 30분 안에")

        self.assertEqual(result["parsed_request"]["department"], "안과")
        self.assertEqual(result["quick_replies"], [])
        self.assertFalse(result["selected_candidate"])
        self.assertIn("안과 진료가 확인되는 기관이 더 없습니다", result["stop_reason"])
        self.assertEqual(result["replan_count"], 0)

    def test_travel_question_offers_buttons(self) -> None:
        result = self.agent(DepartmentRegistry(self.PLACES)).run(session_id="t", message="판교역에서 병원")

        self.assertIn("max_travel_seconds", result["missing_fields"])
        self.assertEqual([reply["label"] for reply in result["quick_replies"]], ["15분", "30분", "1시간", "상관없음"])


class TooCloseRegistry(FakeRegistry):
    """C1 sits within 5 m of the origin, so driving to it is not routed."""

    def invoke(self, name, arguments):
        if name == "get_driving_route" and arguments["destination"]["longitude"] < 127.122:
            self.calls[name] += 1
            return failure("ROUTE_TOO_CLOSE", "출발지와 기관이 5m 이내라 차량 경로를 계산하지 않습니다.")
        return super().invoke(name, arguments)


class TravelModeFlowTests(unittest.TestCase):
    """Decision 2026-11-26: ask driving or walking with buttons, time each with its route API."""

    def setUp(self) -> None:
        self.settings = replace(
            get_settings(), openai_api_key="", openai_model="", replan_limit=5, tmap_app_key="test-tmap"
        )
        self.now = datetime(2026, 11, 19, 20, 0, tzinfo=SEOUL)

    def agent(self, registry, settings=None):
        return PlannerAgent(settings or self.settings, registry=registry, analyzer=None, now=lambda: self.now)

    def test_mode_buttons_then_walking_route(self) -> None:
        registry = FakeRegistry()
        agent = self.agent(registry)

        asked = agent.run(session_id="walk", message="판교역에서 약국")
        self.assertEqual(asked["missing_fields"], ["travel_mode"])
        self.assertIn("어떻게 이동하세요?", asked["clarification"])
        self.assertEqual(
            [(reply["label"], reply["value"]) for reply in asked["quick_replies"]],
            [("🚗 자차", "차로 갈게요"), ("🚶 도보", "걸어서 갈게요")],
        )

        time_asked = agent.run(session_id="walk", message="걸어서 갈게요")
        self.assertEqual(time_asked["parsed_request"]["travel_mode"], "walk")
        self.assertIn("최대 몇 분까지 걸을 수 있으세요?", time_asked["clarification"])
        self.assertEqual(
            [reply["label"] for reply in time_asked["quick_replies"]], ["10분", "20분", "30분", "상관없음"]
        )

        # A bare "20분" answers the travel-time question; no confirmation is asked.
        result = agent.run(session_id="walk", message="20분")
        self.assertEqual(result["parsed_request"]["max_travel_seconds"], 1200)
        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")
        self.assertEqual(result["selected_candidate"]["travel_mode"], "walk")
        self.assertGreater(registry.calls["get_walking_route"], 0)
        self.assertEqual(registry.calls["get_driving_route"], 0)
        self.assertIn("예상 이동시간(도보): 15분", result["final_answer"])
        self.assertEqual(build_plan_draft(result).travel_mode, "walk")

    def test_mode_in_the_first_message_is_not_asked(self) -> None:
        result = self.agent(FakeRegistry()).run(session_id="car", message="판교역에서 차로 20분 안에 갈 약국")
        self.assertEqual(result["parsed_request"]["travel_mode"], "car")
        self.assertIn("예상 이동시간(자차)", result["final_answer"])
        self.assertEqual(build_plan_draft(result).travel_mode, "car")

    def test_unsupported_mode_is_explained_and_asked_again(self) -> None:
        result = self.agent(FakeRegistry()).run(session_id="bus", message="판교역에서 버스로 20분 안에 갈 약국")
        self.assertNotIn("travel_mode", result["parsed_request"])
        self.assertEqual(result["missing_fields"], ["travel_mode"])
        self.assertTrue(result["final_answer"].startswith(travel_modes.UNSUPPORTED_NOTICE))
        self.assertEqual(len(result["quick_replies"]), 2)

    def test_switching_mode_keeps_other_conditions(self) -> None:
        registry = FakeRegistry()
        agent = self.agent(registry)
        agent.run(session_id="switch", message="판교역에서 차로 20분 안에 갈 약국")
        result = agent.run(session_id="switch", message="걸어서 가면?")

        self.assertEqual(result["parsed_request"]["travel_mode"], "walk")
        self.assertEqual(result["parsed_request"]["max_travel_seconds"], 1200)
        self.assertEqual(registry.calls["search_place"], 1)
        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")
        self.assertIn("예상 이동시간(도보)", result["final_answer"])

    def test_without_tmap_key_walking_falls_back_to_driving(self) -> None:
        registry = FakeRegistry()
        settings = replace(self.settings, tmap_app_key="")
        result = self.agent(registry, settings).run(session_id="nokey", message="판교역에서 걸어서 20분 안에 갈 약국")

        self.assertEqual(result["parsed_request"]["travel_mode"], "car")
        self.assertTrue(result["final_answer"].startswith(travel_modes.CAR_ONLY_NOTICE))
        self.assertEqual(registry.calls["get_walking_route"], 0)

    def test_too_close_place_offers_walking(self) -> None:
        result = self.agent(TooCloseRegistry()).run(session_id="close", message="판교역에서 차로 20분 안에 갈 약국")

        self.assertEqual(result["selected_candidate"]["institution_id"], "C2")
        self.assertEqual(result["exclusions"][0]["route_error"], "ROUTE_TOO_CLOSE")
        self.assertIn("후보1약국은(는) 출발지 바로 앞(5m 이내)", result["final_answer"])
        self.assertTrue(result["final_answer"].endswith("대신하지 않습니다."))
        self.assertEqual(result["quick_replies"], [{"label": "🚶 도보로 계산", "value": "걸어서 갈게요"}])


if __name__ == "__main__":
    unittest.main()
