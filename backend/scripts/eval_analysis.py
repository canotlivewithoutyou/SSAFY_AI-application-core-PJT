r"""Measure how accurately the analyze_request stage extracts visit conditions.

Runs every case in ``eval_cases.json`` through ``PlannerAgent._analyze_request``
only (no Kakao or NMC calls) with a fixed clock, then reports per-case and
per-field accuracy.

Usage from the repository root::

    python -m backend.scripts.eval_analysis --mode rules
    python -m backend.scripts.eval_analysis --mode llm
    python -m backend.scripts.eval_analysis --mode llm --save   # docs/evidence/eval-analysis-llm.json
    python -m backend.scripts.eval_analysis --mode llm-only

Expected values may be a single value, a list of acceptable values, or an
object keyed by mode (``{"llm": [20, null], "rules": [null]}``). ``null`` means
the field must stay empty so the planner asks the user. A case may override the
global ``now``.

``rules`` ignores the LLM even when a key is configured. ``llm`` runs the
planner's analysis stage, where the model judges the turn and code only
validates it (rules run only if the model call fails). ``llm-only`` checks the
model output plus field verification without the planner. Each LLM case costs
one model call. A case may carry ``last_question``, ``origin_choices`` and
``pending_durations`` to describe the dialogue the message answers.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from backend.app.agents import travel_modes
from backend.app.agents.llm import OpenAIAnalyzer
from backend.app.agents.parsing import SEOUL, interpret_llm_output
from backend.app.agents.planner import PlannerAgent
from backend.app.config import PROJECT_ROOT, get_settings


CASES_PATH = Path(__file__).with_name("eval_cases.json")
FIELDS = ("origin", "type", "departure", "travel", "holiday", "department", "mode")


class _NoTools:
    """The analyze stage never calls Tools; fail loudly if that changes."""

    def invoke(self, name: str, arguments: dict[str, Any]) -> Any:
        raise AssertionError(f"analysis must not call Tool {name}")


class _RecordingAnalyzer:
    """Wrap the real analyzer so a swallowed LLM failure stays visible."""

    def __init__(self, inner: OpenAIAnalyzer) -> None:
        self.inner = inner
        self.last_error: str | None = None
        self.last_raw: dict[str, Any] | None = None

    def analyze(
        self,
        message: str,
        *,
        previous: Any,
        now: datetime,
        awaiting: Any = (),
        dialogue: Any = None,
    ) -> dict[str, Any]:
        self.last_error = None
        self.last_raw = None
        try:
            self.last_raw = self.inner.analyze(
                message, previous=previous, now=now, awaiting=awaiting, dialogue=dialogue
            )
            return self.last_raw
        except Exception as error:
            self.last_error = type(error).__name__
            raise


def _departure_label(value: Any, now: datetime) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    value = value.astimezone(SEOUL)
    if value.replace(microsecond=0) == now.replace(microsecond=0):
        return "now"
    days = (value.date() - now.date()).days
    clock = value.strftime("%H:%M")
    return clock if days == 0 else f"{days:+d} {clock}"


def _actual(parsed: dict[str, Any], now: datetime) -> dict[str, Any]:
    seconds = parsed.get("max_travel_seconds")
    return {
        "origin": parsed.get("origin_query"),
        "type": parsed.get("institution_type"),
        "departure": _departure_label(parsed.get("departure_at"), now),
        "travel": seconds // 60 if isinstance(seconds, int) else None,
        "holiday": parsed.get("is_public_holiday"),
        "department": parsed.get("department"),
        "mode": parsed.get("travel_mode"),
    }


def _accepted(expected: Any, mode: str) -> list[Any]:
    if isinstance(expected, dict):
        # llm-only is still an LLM-judged path, so it shares the llm expectations.
        expected = expected["llm" if mode.startswith("llm") else mode]
    return expected if isinstance(expected, list) else [expected]


def _same(field: str, expected: Any, actual: Any) -> bool:
    if field == "origin" and isinstance(expected, str) and isinstance(actual, str):
        return expected.replace(" ", "") == actual.replace(" ", "")
    return expected == actual


def _matches(field: str, expected: Any, actual: Any, mode: str) -> bool:
    return any(_same(field, option, actual) for option in _accepted(expected, mode))


def _analyze_llm_only(
    recorder: _RecordingAnalyzer, case: dict[str, Any], now: datetime
) -> dict[str, Any]:
    previous = dict(case["previous"])
    try:
        raw = recorder.analyze(
            case["message"],
            previous=previous,
            now=now,
            awaiting=list(case.get("awaiting") or []),
            dialogue={
                "last_question": case.get("last_question") or "",
                "origin_choices": list(case.get("origin_choices") or []),
                "pending_durations": list(case.get("pending_durations") or []),
            },
        )
    except Exception:
        return {"parsed_request": previous, "analysis_source": "llm_failed"}
    fields, _ = interpret_llm_output(
        raw,
        case["message"],
        previous=previous,
        now=now,
        pending_minutes=list(case.get("pending_durations") or []),
        awaiting=list(case.get("awaiting") or []),
    )
    # Travel mode is rule-owned on the LLM path too (planner: interpret_llm_turn).
    mode_fields = travel_modes.fields_from(case["message"])
    merged = {**previous, **fields, **{k: v for k, v in mode_fields.items() if k == "travel_mode"}}
    if mode_fields.get("travel_mode_unsupported"):
        merged.pop("travel_mode", None)
    if merged.get("institution_type") == "pharmacy":
        merged.pop("department", None)
    # Same current-time default the planner applies when only the time is missing.
    if (
        merged.get("departure_at") is None
        and merged.get("origin_query")
        and merged.get("institution_type")
        and merged.get("max_travel_seconds") is not None
    ):
        merged["departure_at"] = now
    return {"parsed_request": merged, "analysis_source": "llm_only"}


def run(mode: str) -> dict[str, Any]:
    spec = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    default_now = datetime.fromisoformat(spec["now"]).astimezone(SEOUL)
    clock = {"now": default_now}
    # Walking is scored as configured, independent of the local .env.
    settings = replace(get_settings(), tmap_app_key="eval")
    recorder: _RecordingAnalyzer | None = None
    if mode in {"llm", "llm-only"}:
        if not (settings.openai_api_key and settings.openai_model):
            raise SystemExit("llm 모드에는 OPENAI_API_KEY와 OPENAI_MODEL이 필요합니다.")
        recorder = _RecordingAnalyzer(OpenAIAnalyzer(settings))
    else:
        settings = replace(settings, openai_api_key="", openai_model="")

    agent = PlannerAgent(
        settings, registry=_NoTools(), analyzer=recorder, now=lambda: clock["now"]
    )
    field_total = {field: 0 for field in FIELDS}
    field_hit = {field: 0 for field in FIELDS}
    results: list[dict[str, Any]] = []
    for case in spec["cases"]:
        now = (
            datetime.fromisoformat(case["now"]).astimezone(SEOUL)
            if case.get("now")
            else default_now
        )
        clock["now"] = now
        if mode == "llm-only":
            update = _analyze_llm_only(recorder, case, now)
        else:
            update = agent._analyze_request(
                {
                    "session_id": f"eval-{case['id']}",
                    "request_id": f"eval-{case['id']}",
                    "user_message": case["message"],
                    "parsed_request": dict(case["previous"]),
                    "missing_fields": list(case.get("awaiting") or []),
                    "clarification": case.get("last_question") or "",
                    "origin_choices": list(case.get("origin_choices") or []),
                    "pending_time_pair": list(case.get("pending_durations") or []),
                }
            )
        actual = _actual(update["parsed_request"], now)
        mismatches = {}
        for field, expected in case["expect"].items():
            field_total[field] += 1
            if _matches(field, expected, actual[field], mode):
                field_hit[field] += 1
            else:
                mismatches[field] = {
                    "expected": _accepted(expected, mode),
                    "actual": actual[field],
                }
        results.append(
            {
                "id": case["id"],
                "group": case.get("group", "dev"),
                "passed": not mismatches,
                "source": update["analysis_source"],
                "llm_error_type": recorder.last_error if recorder else None,
                # Eval data only: shows what the model proposed before verification.
                "llm_origin_raw": (recorder.last_raw or {}).get("origin_place")
                if recorder
                else None,
                "mismatches": mismatches,
            }
        )

    passed = sum(item["passed"] for item in results)
    return {
        "mode": mode,
        "model": settings.openai_model or None,
        "now": spec["now"],
        "cases": len(results),
        "passed": passed,
        "accuracy": round(passed / len(results), 3),
        "field_accuracy": {
            field: f"{field_hit[field]}/{field_total[field]}"
            for field in FIELDS
            if field_total[field]
        },
        "holdout": {
            "cases": sum(item["group"] == "holdout" for item in results),
            "passed": sum(
                item["passed"] for item in results if item["group"] == "holdout"
            ),
        },
        "llm_fallback_cases": sum(
            item["source"] in {"rules_fallback", "llm_failed"} for item in results
        ),
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("rules", "llm", "llm-only"), default="rules")
    parser.add_argument("--save", action="store_true")
    args = parser.parse_args()

    report = run(args.mode)
    for item in report["results"]:
        mark = "PASS" if item["passed"] else "FAIL"
        tag = " H" if item["group"] == "holdout" else "  "
        line = f"[{mark}]{tag} {item['id']:<24} {item['source']}"
        if item["llm_error_type"]:
            line += f" ({item['llm_error_type']})"
        print(line)
        for field, diff in item["mismatches"].items():
            print(f"         {field}: expected={diff['expected']!r} actual={diff['actual']!r}")
        if "origin" in item["mismatches"] and item.get("llm_origin_raw") is not None:
            print(f"         llm origin_place(검증 전)={item['llm_origin_raw']!r}")
    print()
    print(f"mode={report['mode']} model={report['model']} passed={report['passed']}/{report['cases']} ({report['accuracy']:.0%})")
    print("field accuracy:", report["field_accuracy"])
    if report["holdout"]["cases"]:
        print(f"holdout: {report['holdout']['passed']}/{report['holdout']['cases']}")
    if report["llm_fallback_cases"]:
        print(f"주의: {report['llm_fallback_cases']}건이 LLM 실패로 규칙 경로를 탔습니다.")

    if args.save:
        output = PROJECT_ROOT / "docs" / "evidence" / f"eval-analysis-{args.mode}.json"
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"saved: {output.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
