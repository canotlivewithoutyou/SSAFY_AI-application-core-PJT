r"""Check whether the configured OpenAI key can complete one tiny request.

Separates the common 429 causes: ``insufficient_quota`` (no credit or billing)
versus ``rate_limit_exceeded`` (too many requests). Credential values are never
printed.

Usage from the repository root::

    python -m backend.scripts.check_llm
"""

from __future__ import annotations

import os
import sys

from openai import APIStatusError, OpenAI

from backend.app.config import get_settings


def main() -> int:
    settings = get_settings()
    if not settings.openai_api_key or not settings.openai_model:
        print("OPENAI_API_KEY 또는 OPENAI_MODEL이 .env에 없습니다.")
        return 1

    # langchain_openai reads OPENAI_API_BASE implicitly; mirror that here so the
    # check hits the same endpoint the planner uses.
    base_url = os.getenv("OPENAI_API_BASE") or os.getenv("OPENAI_BASE_URL") or None
    print(f"model    : {settings.openai_model}")
    print(f"endpoint : {base_url or 'https://api.openai.com/v1 (기본값)'}")

    client = OpenAI(api_key=settings.openai_api_key, base_url=base_url, timeout=15)
    try:
        client.chat.completions.create(
            model=settings.openai_model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=1,
        )
    except APIStatusError as error:
        print(f"result   : FAIL {type(error).__name__} (HTTP {error.status_code}, code={error.code})")
        hints = {
            "insufficient_quota": "크레딧 또는 결제 수단이 없습니다. Billing에서 충전하세요.",
            "credit_balance_exhausted": "크레딧 잔액이 0입니다. Billing에서 충전하세요.",
            "rate_limit_exceeded": "요청 빈도 제한입니다. 잠시 후 다시 시도하세요.",
            "invalid_api_key": "키가 잘못됐습니다. .env의 OPENAI_API_KEY를 확인하세요.",
            "model_not_found": "이 키로 쓸 수 없는 모델입니다. OPENAI_MODEL을 확인하세요.",
        }
        if error.code in hints:
            print(f"hint     : {hints[error.code]}")
        return 1
    except Exception as error:  # network, timeout
        print(f"result   : FAIL {type(error).__name__}")
        return 1
    print("result   : OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
