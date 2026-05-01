r"""Print how the most recent chat requests were analysed, oldest first.

Use this while testing in the browser: send a message, then run this script to
see whether the LLM was used, which LLM fields were rejected, and what each
request ended with. User messages are not stored in the logs, so match rows to
what you typed by order and time.

Usage from the repository root::

    python -m backend.scripts.recent_analysis          # last 10 requests
    python -m backend.scripts.recent_analysis -n 30
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

from backend.app.config import get_settings


SEOUL = timezone(timedelta(hours=9))
INTERESTING = {
    "llm.decision",
    "analysis.completed",
    "plan.created",
    "tool.responded",
    "response.generated",
    "request.completed",
}


def _kst(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(SEOUL).strftime("%m-%d %H:%M:%S")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-n", type=int, default=10, help="number of recent requests")
    args = parser.parse_args()

    path = get_settings().database_path
    if not path.exists():
        print(f"로그 DB가 없습니다: {path}")
        return 1
    connection = sqlite3.connect(path)
    request_ids = [
        row[0]
        for row in connection.execute(
            "SELECT request_id FROM execution_logs "
            "WHERE event_type = 'request.received' AND request_id IS NOT NULL "
            "ORDER BY id DESC LIMIT ?",
            (args.n,),
        )
    ]
    for request_id in reversed(request_ids):
        rows = connection.execute(
            "SELECT created_at, session_id, event_type, payload_json FROM execution_logs "
            "WHERE request_id = ? ORDER BY id",
            (request_id,),
        ).fetchall()
        if not rows:
            continue
        created_at, session_id = rows[0][0], rows[0][1]
        print(f"== {_kst(created_at)}  session={session_id[:8]}  request={request_id[:8]}")
        for _, _, event_type, payload_json in rows:
            if event_type not in INTERESTING:
                continue
            payload = json.loads(payload_json or "{}")
            if event_type in {"llm.decision", "analysis.completed"}:
                print(
                    f"   분석     source={payload.get('source')}"
                    f" 추출={payload.get('extracted_fields')}"
                )
                if payload.get("llm_error_type"):
                    print(f"            LLM 실패={payload['llm_error_type']}")
                if payload.get("llm_rejected_fields"):
                    print(f"            LLM 값 버림={payload['llm_rejected_fields']}")
                if payload.get("rule_filled_fields"):
                    print(f"            규칙 보완={payload['rule_filled_fields']}")
            elif event_type == "plan.created":
                print(f"   계획     빠진 조건={payload.get('missing_fields')}")
            elif event_type == "tool.responded" and not payload.get("ok"):
                print(f"   도구실패 {payload.get('tool')} {payload.get('error_code')}")
            elif event_type == "response.generated":
                print(
                    f"   응답     선택={payload.get('selected')} 되묻기={payload.get('needs_input')}"
                    f" 재계획={payload.get('replan_count')} 종료사유={payload.get('stop_reason')}"
                )
            elif event_type == "request.completed":
                print(f"   결과     status={payload.get('status')} tools={payload.get('tool_calls')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
