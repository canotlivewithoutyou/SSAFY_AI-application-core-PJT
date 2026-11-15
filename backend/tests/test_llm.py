from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from backend.app.agents.llm import OpenAIAnalyzer
from backend.app.config import get_settings
from backend.app.tools import build_registry


class FakeMessage:
    content = ""
    tool_calls = [{"name": "search_place", "args": {"query": "성남 판교역"}}]


class FakeBoundModel:
    def __init__(self, parent):
        self.parent = parent

    def invoke(self, message):
        self.parent.message = message
        return FakeMessage()


class FakeModel:
    def __init__(self):
        self.tools = None
        self.tool_choice = None
        self.message = None

    def bind_tools(self, tools, tool_choice=None):
        self.tools = tools
        self.tool_choice = tool_choice
        return FakeBoundModel(self)


class LLMToolSelectionTests(unittest.TestCase):
    def test_probe_registers_tool_schemas_and_reports_selected_name(self) -> None:
        settings = replace(
            get_settings(),
            openai_api_key="test-openai",
            openai_model="test-model",
        )
        model = FakeModel()
        analyzer = OpenAIAnalyzer(settings, model=model)
        result = analyzer.probe("성남 판교역에서 출발할래", build_registry(settings))

        self.assertEqual(model.tool_choice, "auto")
        self.assertEqual(len(model.tools), 4)
        self.assertEqual(result["tool_calls"][0]["name"], "search_place")
        search_schema = next(
            item for item in model.tools if item["function"]["name"] == "search_place"
        )
        self.assertIn("출발지", search_schema["function"]["description"])


class AnalysisPromptTests(unittest.TestCase):
    def test_prompt_carries_previous_question_and_context_only(self) -> None:
        now = datetime(2026, 11, 23, 14, 0, tzinfo=timezone(timedelta(hours=9)))
        prompt = OpenAIAnalyzer.build_prompt(
            "20분",
            previous={"origin_query": "창원중앙역", "origin_longitude": 128.6},
            now=now,
            awaiting=["max_travel_seconds"],
            dialogue={
                "last_question": "최대 이동시간 정보가 필요해요.",
                "origin_choices": [{"name": "마산로봇랜드", "address": "경남 창원시 마산합포구", "longitude": 128.5}],
                "pending_durations": [20, 20],
            },
        )

        self.assertIn("아직 확인 중인 항목: 최대 이동시간", prompt)
        self.assertIn("직전 질문 원문: 최대 이동시간 정보가 필요해요.", prompt)
        self.assertIn("1번. 마산로봇랜드 (경남 창원시 마산합포구)", prompt)
        self.assertIn("뜻을 확인 중인 시간 값", prompt)
        self.assertNotIn("128.5", prompt)
        self.assertIn("창원중앙역", prompt)
        self.assertNotIn("128.6", prompt)
        self.assertIn("2026-11-23 14:00 (월요일)", prompt)
        self.assertIn("최신 메시지: 20분", prompt)


if __name__ == "__main__":
    unittest.main()
