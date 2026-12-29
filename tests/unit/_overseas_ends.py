"""해외의 신규 주문의 응답의 격자와, 국내의 요청의 끝을 얼린 표의 틀 (#3963).

격자는 ``_breaker_matrix`` 의 것에 상태 403과 408과 418, 결과 코드 ``0`` , 오류 코드
``APBK0013`` , 객체가 아닌 본문과 빈 본문과 ``EXTRAS`` 를 더한 것이다. 국내의
표는 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
``fixtures/domestic_ends_before_overseas.json`` 을 다시 뜨려면 고치기 전의
``src`` 를 앞에 둔 ``PYTHONPATH`` 로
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
WIDE_STATUSES = (*STATUSES, 403, 408, 418)
WIDE_RESULTS = {**RESULTS, "zero": "0"}
WIDE_CODES = {**CODES, "APBK0013": "APBK0013"}
LIMIT = {"rt_cd": "1", "msg_cd": "EGW00201"}
STRANGE = {"rt_cd": "1", "msg_cd": "ZZZZ0001"}
PERMANENT = {"rt_cd": "1", "msg_cd": "APBK0919"}
NUMBERED = {"output": {"ODNO": "0000001"}}
EXTRAS: dict[str, dict[str, Any]] = {
    "other-name-unsure": {"error_code": "EGW00301"},
    "other-name-unknown": {"error_code": "ZZZZ0001"},
    "other-name-limit": {"error_code": "EGW00201"},
    "other-name-null": {"error_code": None},
    "two-names-limit": {**LIMIT, "error_code": "EGW00201"},
    "two-names-differ": {**LIMIT, "error_code": "EGW00301"},
    "upper-case-name": {"MSG_CD": "EGW00301"},
    "numbered-limit": {**LIMIT, "output": {"ODNO": "0000001"}},
    "numbered-by-int": {**LIMIT, "output": {"ODNO": 1}},
    "numbered-no-code": {"output": {"ODNO": "0000001"}},
    "empty-number": {**LIMIT, "output": {"ODNO": ""}},
    "refused-other-name-301": {"rt_cd": "1", "error_code": "EGW00301"},
    "refused-other-name-302": {"rt_cd": "1", "error_code": "EGW00302"},
    "refused-other-name-padded": {**STRANGE, "error_code": "EGW00301 "},
    "refused-two-names": {**STRANGE, "error_code": "EGW00301"},
    "refused-permanent-two-names": {**PERMANENT, "error_code": "EGW00302"},
    "refused-numbered": {**STRANGE, **NUMBERED},
    "refused-numbered-permanent": {**PERMANENT, **NUMBERED},
    "refused-numbered-no-code": {"rt_cd": "1", **NUMBERED},
    "refused-empty-number": {**PERMANENT, "output": {"ODNO": ""}},
    "refused-plain-two-names": {**STRANGE, "error_code": "ZZZZ0002"},
    **{
        f"padded-{code.strip()}": {"rt_cd": "1", "msg_cd": code}
        for code in ("APBK0919 ", " APBK0013", " EGW00201", "EGW00301 ", " ZZZZ0001 ")
    },
}
"코드의 다른 이름, 주문번호가 실린 답, 앞뒤에 공백이 붙은 코드."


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
        for shape, fields in EXTRAS.items():
            made[f"{status}/{shape}"] = _status(status, json.dumps(fields))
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
