"""요청 하나의 끝을 응답의 꼴마다 고치기 전과 견주는 표의 틀 (#3951).

보낸 수, 쉰 시간, 적힌 실패, 오류의 종류와 코드와 글을 뜬다. 고치기 전의 소스에서도
돌아서 새 이름을 쓰지 않는다. ``fixtures/breaker_counts_before.json`` 을 다시 뜨려면
고치기 전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._breaker_matrix <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from itertools import product
from pathlib import Path
from typing import Any

import aiohttp

from ante.broker.fill_scheduler import business_date_kst
from ante.broker.kis import KISDomesticAdapter
from ante.broker.models import StopLimitTerms
from tests.unit._kis_wire import Wire, adapter
from tests.unit.test_kis_order_outcome_unknown import Outcome, _Ctx, _status

BEFORE = Path(__file__).parents[1] / "fixtures" / "breaker_counts_before.json"
ABSENT = "absent"
MODEL, UNSURE = "ZZZZ0001", ("EGW00301", "EGW00302")
STATUSES = (200, 307, 400, 429, 500, 502, 503, 504)
RESULTS: dict[str, Any] = {
    ABSENT: ABSENT,
    "null": None,
    "empty": "",
    "blank": " ",
    "one": "1",
    "number": 1,
    "object": {},
    "array": ["1"],
}
GATEWAY = ("EGW00002", "EGW00202", "EGW00300", "OPSQ0008", "IGW00099")
"게이트웨이의 계열의 등록되지 않은 코드. ``IGW00099`` 는 지어낸 번호다."
CODES: dict[str, Any] = {
    ABSENT: ABSENT,
    "empty": "",
    "blank": " ",
    "null": None,
    "number": 5,
    **{
        code: code
        for code in (
            MODEL,
            "APBK0919",
            "APBK0600",
            "EGW00201",
            "EGW00133",
            *GATEWAY,
            *UNSURE,
        )
    },
}
type Call = Callable[[KISDomesticAdapter], Awaitable[Any]]
CALLS: dict[str, Call] = {
    "market": lambda a: a.place_order("005930", "buy", 1.0),
    "limit": lambda a: a.place_order("005930", "sell", 1.0, "limit", 1000.0),
    "stop_limit": lambda a: a.place_order(
        "005930", "sell", 1.0, "stop_limit", 1000.0, 990.0
    ),
    "modify": lambda a: a.modify_order("777", price=900.0),
    "cancel": lambda a: a.cancel_order("777"),
    "stop_cancel": lambda a: a.cancel_order(
        "777", stop_limit=StopLimitTerms(1000.0, 990.0)
    ),
    "query": lambda a: a.get_current_price("005930"),
}
ORDERS = ("market", "limit", "stop_limit", "modify")
"접수 여부를 모르는 실패를 다시 보내지 않는 부름."


def body(result: str, code: str) -> str:
    fields = {"rt_cd": RESULTS[result], "msg_cd": CODES[code], "msg1": "fake"}
    return json.dumps({k: v for k, v in fields.items() if v is not ABSENT})


FAILURES: dict[str, Outcome] = {
    "timeout": TimeoutError,
    "reset": ConnectionResetError,
    "cut": aiohttp.ServerDisconnectedError,
    "partial": aiohttp.ClientPayloadError,
}


def answers() -> dict[str, Outcome]:
    """응답의 꼴의 이름과 그 답."""
    made = dict(FAILURES)
    for status in STATUSES:
        made[f"{status}/not-json"] = _status(status, "<html>")
        for result, code in product(RESULTS, CODES):
            made[f"{status}/{result}/{code}"] = _status(status, body(result, code))
    return made


class AnyWire(Wire):
    """조회에도 같은 각본으로 답한다."""

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> _Ctx:
        return self.post(url, headers, params or {})


def ready(wire: Wire, **config: Any) -> KISDomesticAdapter:
    """정정까지 부를 수 있는 어댑터."""
    made = adapter(wire, **config)
    made._krx_fwdg_orgno_cache["777"] = ("00950", business_date_kst())
    return made


async def end(call: Call, answer: Outcome, **config: Any) -> list[Any]:
    """[보낸 수, 쉰 초, 적힌 실패, 오류의 종류, 코드, 상태, 글]."""
    wire = AnyWire(answer)
    made = ready(wire, **config)
    waits: list[float] = []

    async def wait(attempt: int, *_: Any) -> None:
        waits.append(2.0**attempt)

    made._retry_handler.wait_and_log = wait  # type: ignore[method-assign]
    shown: list[Any] = ["ok", "", 0, ""]
    try:
        await call(made)
    except Exception as error:
        code, status = (
            getattr(error, "error_code", ""),
            getattr(error, "status_code", 0),
        )
        shown = [type(error).__name__, code, status, str(error)]
    return [len(wire.sent), sum(waits), made.circuit_breaker.failure_count, *shown]


async def table() -> dict[str, dict[str, list[Any]]]:
    return {
        name: {what: await end(call, answer) for what, call in CALLS.items()}
        for name, answer in answers().items()
    }


def pack(cells: dict[str, dict[str, list[Any]]]) -> str:
    """같은 끝은 한 번만 적고 번호로 가리킨다."""
    ends: dict[str, int] = {}
    rows = {
        name: [
            ends.setdefault(json.dumps(e, ensure_ascii=False), len(ends))
            for e in r.values()
        ]
        for name, r in cells.items()
    }
    shown = ",\n".join(f"{json.dumps(n)}: {json.dumps(r)}" for n, r in rows.items())
    return '{"ends": [\n' + ",\n".join(ends) + '\n],\n"cells": {\n' + shown + "\n}}\n"


def unpack(text: str) -> dict[str, dict[str, list[Any]]]:
    raw = json.loads(text)
    return {
        name: {w: raw["ends"][i] for w, i in zip(CALLS, row, strict=True)}
        for name, row in raw["cells"].items()
    }


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    Path(sys.argv[1]).write_text(pack(asyncio.run(table())), encoding="utf-8")
