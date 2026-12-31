"""답 없는 매수가 이어지는 동안 차단기가 막는 것의 표 (#3945, 스펙 18 4.7절과 10).

매수 열둘을 사이마다 폴 하나를 두고 낸다. 매수마다 나갔는지와, 차단기를 읽는 자리의
답을 적는다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/breaker_runs_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._breaker_runs <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

from tests.unit import _unseen_ends as ends
from tests.unit._attach_ends import FAKES, dressed
from tests.unit._revive_table import ledger
from tests.unit._stop_limit_rig import signal
from tests.unit._unanswered_rig import DAY, OTHER, World

NOWHERE, TAKEN, MIXED = "접수되지 않음", "접수되고 답을 잃음", "번갈아"
ALONE, BESIDE, OLD = "혼자", "추적된 다른 주문", "지난 날의 모르는 주문"
OLD_FILLED = "지난 날의 체결된 모르는 주문"
GAPS = {"5초": 5.0, "20초": 20.0, "40초": 40.0, "60초": 60.0}
CELLS = [
    " / ".join(cell)
    for cell in product(
        (*ends.SHAPES, *FAKES),
        (ALONE, BESIDE, OLD, OLD_FILLED),
        (NOWHERE, TAKEN, MIXED),
        GAPS,
    )
]


async def walked(at: World, cell: str) -> dict[str, Any]:
    shape, beside, fate, gap = cell.split(" / ")
    exchange, desk = at.exchange, at.desk
    ends._dress(at, shape)
    at.repeat()
    at.hands.clock.advance(DAY)
    if beside in (OLD, OLD_FILLED):
        exchange.losing = beside == OLD_FILLED
        exchange.refusals = [] if exchange.losing else [TimeoutError] * 8
        await desk.give(replace(signal("limit"), symbol="000270"))
        if exchange.losing:
            exchange.fill(4.0, 995.0)
            exchange.close()
        exchange.losing = False
        exchange.refusals.clear()
        at.hands.clock.advance(DAY)
    breaker = desk.broker.circuit_breaker
    breaker.record_success()
    other = ""
    if beside == BESIDE:
        await desk.give(replace(signal("limit"), symbol=OTHER))
        other = list(exchange.orders)[-1]
    out, seen = "", []
    for n in range(12):
        lost = fate == TAKEN or (fate == MIXED and n % 2 == 1)
        exchange.refusals = [] if lost else [TimeoutError] * 8
        exchange.losing = lost
        before = len(exchange.placed)
        await desk.give(signal("limit", "buy", 1.0 + n))
        exchange.losing = False
        exchange.refusals.clear()
        out += "O" if len(exchange.placed) > before else "."
        at.hands.clock.advance(GAPS[gap])
        await at.poll()
        state, count = str(breaker.state), breaker.failure_count
        seen.append(f"{state} {count} {breaker.opened_by_queries()}")
    before = len(exchange.placed)
    await desk.give(signal("limit", "sell", 1.0))
    sold = len(exchange.placed) > before
    await desk.stop()
    sent = {body["ORGN_ODNO"] for body in exchange.cancel_bodies}
    return {"out": out, "seen": seen, "sold": sold, "cancelled": other in sent}


async def table(folder: Path, cells: list[str]) -> dict[str, Any]:
    found = {}
    with dressed():
        for i, cell in enumerate(cells):
            async with ledger(folder, f"runs-{i}") as at:
                found[cell] = await walked(at, cell)
    return found


def packed(found: dict[str, Any]) -> dict[str, Any]:
    """같은 답을 한 번만 적는다."""
    lines = list(dict.fromkeys(json.dumps(v) for v in found.values()))
    cells = {cell: lines.index(json.dumps(v)) for cell, v in found.items()}
    return {"answers": [json.loads(line) for line in lines], "cells": cells}


def unpacked(given: dict[str, Any]) -> dict[str, Any]:
    return {cell: given["answers"][i] for cell, i in given["cells"].items()}


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as folder:
        found = packed(asyncio.run(table(Path(folder), CELLS)))
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
