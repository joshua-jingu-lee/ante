"""해외의 신규 주문의 응답의 격자와, 국내의 요청의 끝을 얼린 표의 틀 (#3963).

격자는 ``_breaker_matrix`` 의 것에 상태 403과 408, 결과 코드 ``0`` , 오류 코드
``APBK0013`` , 객체가 아닌 본문과 빈 본문을 더한 것이다. 국내의 표는 고치기 전의
소스에서도 돌아서 새 이름을 쓰지 않는다. ``fixtures/domestic_ends_before_overseas.json``
을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._overseas_ends <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from itertools import product
from pathlib import Path
from typing import Any

from tests.unit._breaker_matrix import (
    ABSENT,
    CALLS,
    CODES,
    FAILURES,
    RESULTS,
    STATUSES,
    end,
    pack,
)
from tests.unit.test_kis_order_outcome_unknown import Outcome, _status

BEFORE = Path(__file__).parents[1] / "fixtures" / "domestic_ends_before_overseas.json"
WIDE_STATUSES = (*STATUSES, 403, 408)
WIDE_RESULTS = {**RESULTS, "zero": "0"}
WIDE_CODES = {**CODES, "APBK0013": "APBK0013"}


def _body(result: str, code: str) -> str:
    fields = {"rt_cd": WIDE_RESULTS[result], "msg_cd": WIDE_CODES[code], "msg1": "fake"}
    return json.dumps({k: v for k, v in fields.items() if v is not ABSENT})


def wide_answers() -> dict[str, Outcome]:
    """응답의 꼴의 이름과 그 답."""
    made = dict(FAILURES)
    for status in WIDE_STATUSES:
        made[f"{status}/not-json"] = _status(status, "<html>")
        made[f"{status}/array"] = _status(status, "[]")
        made[f"{status}/nothing"] = _status(status, "")
        for result, code in product(WIDE_RESULTS, WIDE_CODES):
            made[f"{status}/{result}/{code}"] = _status(status, _body(result, code))
    return made


async def domestic_ends(*, is_paper: bool) -> dict[str, dict[str, list[Any]]]:
    """국내의 부름마다의 끝. 모의투자와 실전은 거래 코드만 다르다."""
    return {
        name: {
            what: await end(call, answer, is_paper=is_paper)
            for what, call in CALLS.items()
            if not (is_paper and what == "stop_limit")
        }
        for name, answer in wide_answers().items()
    }


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    cells = asyncio.run(domestic_ends(is_paper=False))
    Path(sys.argv[1]).write_text(pack(cells), encoding="utf-8")
