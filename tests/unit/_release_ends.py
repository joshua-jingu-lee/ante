"""매수의 예약이 풀리는 때를 고치기 전과 때마다 견주는 두 표 (#3945 W4).

첫 표는 주문의 종류(처음부터 추적된, 되살린, 답을 잃은)마다 어댑터의 꼴과 사실과
끝의 길과 행이 보이는 때를 걷는다. 걷는 법은 ``_unseen_ends.py`` 의 것이다. 둘째 표는
답을 잃은 매수를 끝내는 날과 마지막으로 묻는 날의 목록에 무엇이 있는지를 걷는다. 고치기
전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/release_ends_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._release_ends <낼 파일>`` 을 돌린다.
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
from unittest.mock import patch

from ante.core import clock
from tests.unit import _attach_ends as lost
from tests.unit import _unseen_ends as ends
from tests.unit._attach_money import USUAL, placing
from tests.unit._fill_verdicts import SAME, SIZE, judged, use
from tests.unit._reservation_table import DEAD, _copied, buy
from tests.unit._revive_table import ledger
from tests.unit._stop_limit_rig import BOT, Hands, signal, within
from tests.unit._unanswered_rig import DAY, OTHER, World, world
from tests.unit._unanswered_table import _stray

TRACKED, REVIVED, LOST = "처음부터 추적된", "되살린", "답을 잃은"
KINDS = (TRACKED, REVIVED, LOST)
CELLS = [" / ".join(cell) for cell in product(KINDS, ends.CELLS)]

NOTHING = "다른 주문의 행뿐"
KNOWN = "아는 번호"
EXACT = {"ord_qty": "10", "tot_ccld_qty": "4", "ord_unpr": "1000"}
MINE: dict[str, dict[str, str]] = {
    "맞는 체결": EXACT,
    "수량이 다른 체결": {"ord_qty": "7"},
    "가격이 다른 체결": {"ord_unpr": "900"},
    "모르는 원주문의 정정의 체결": {"orgn_odno": "55"},
    "번호 없는 체결": {"odno": ""},
}
"그 매수의 것일 수 있는 체결의 행."
OTHERS: dict[str, dict[str, str]] = {
    "체결이 없는 행": {"tot_ccld_qty": "0", "ord_qty": "7"},
    "매도의 체결": {"sll_buy_dvsn_cd": "01"},
    "다른 종목의 체결": {"pdno": OTHER},
    "아는 원주문의 정정의 체결": {"orgn_odno": KNOWN, "ord_qty": "7"},
}
SIGHTS = (NOTHING, *MINE, *OTHERS)
FIRST, LAST, BOTH = "끝내는 날에만", "마지막 물음에만", "두 날 모두"
PLAIN, STOPPED, DIED = "그대로", "끝낸 뒤의 정지", "끝낸 뒤 서버의 죽음"
SIGHT_CELLS = [
    " / ".join(cell)
    for cell in product(
        ("답 없음", DEAD), SIGHTS, (FIRST, LAST, BOTH), (PLAIN, STOPPED, DIED)
    )
]


async def walked(at: World, cell: str) -> dict[str, Any]:
    """때마다의 (예약, 매수가 막히는지)와 끝의 장부."""
    kind, rest = cell.split(" / ", 1)
    if kind == LOST:
        found = await lost.walked(at, f"{lost.ALONE} / {rest}")
    elif kind == TRACKED:
        with patch.object(ends, "place", placing(USUAL)):
            found = await ends.walked(at, rest)
    else:
        found = await ends.walked(at, rest)
    return {
        "real": found["real"],
        "held": [[s["reserved"], s["shut"], s["booked"]] for s in found["seen"]],
    }


async def looked(at: World, cell: str) -> dict[str, Any]:
    """되살리지도 붙이지도 않는 매수. 그 날에 전부 체결된 다른 종목의 주문이 있다."""
    ending, sight, when, way = cell.split(" / ")
    at.reclaims = False
    at.keep_unrevived()
    at.repeat()
    await buy(at, "limit", ending, "접수되지 않음")
    await at.desk.give(replace(signal("limit", "buy", 1.0), symbol=OTHER))
    known = list(at.exchange.orders)[-1]
    at.exchange.fill(1.0, 995.0, known)
    at.hands.clock.advance(60.0)
    await at.poll()
    use(at.desk, SIZE, 90000.0)
    seen: list[list[Any]] = []

    async def note() -> None:
        held = round(sum(at.desk.treasury.get_reservations(BOT).values()), 4)
        seen.append([held, bool(await judged(at.desk, SAME))])

    async def look(shown: bool) -> None:
        over = {**MINE, **OTHERS}.get(sight)
        if over is not None:
            over = {k: known if v == KNOWN else v for k, v in over.items()}
        row = None if over is None else _stray(at, **{"odno": "77", **over})
        at.exchange.extra = [row] if row is not None and shown else []
        await at.poll()
        await note()
        await at.desk.treasury._release_expired_reservations()
        await note()

    async def day() -> None:
        at.exchange.close()
        at.hands.clock.advance(DAY)

    await day()
    await look(when != LAST)
    if way == DIED:
        at.hands.path = _copied(at)
        await at.reboot()
        use(at.desk, SIZE, 90000.0)
    elif way == STOPPED:
        await at.desk.stop()
        assert at.desk.manager is not None
        await within(at.desk.manager.start_bot(BOT))
    await day()
    await look(when != FIRST)
    at.hands.clock.advance(60.0)
    await look(when != FIRST)
    await day()
    await look(when != FIRST)
    return {"held": seen}


async def table(folder: Path, cells: list[str]) -> dict[str, Any]:
    found = {}
    for i, cell in enumerate(cells):
        async with ledger(folder, f"ends-{i}") as at:
            found[cell] = await walked(at, cell)
    return found


async def sights(folder: Path, cells: list[str]) -> dict[str, Any]:
    found = {}
    for i, cell in enumerate(cells):
        manual = Hands(folder / "clock").clock
        with clock.use_clock(manual):
            async with world(folder / f"sights-{i}.db", manual) as at:
                found[cell] = await looked(at, cell)
    return found


def packed(found: dict[str, Any]) -> dict[str, Any]:
    """같은 답을 한 번만 적는다."""
    texts = {cell: json.dumps(v) for cell, v in found.items()}
    answers = list(dict.fromkeys(texts.values()))
    cells = {cell: answers.index(text) for cell, text in texts.items()}
    return {"answers": [json.loads(text) for text in answers], "cells": cells}


def unpacked(given: dict[str, Any]) -> dict[str, Any]:
    return {cell: given["answers"][i] for cell, i in given["cells"].items()}


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as folder:
        found = {
            "ends": packed(asyncio.run(table(Path(folder), CELLS))),
            "sights": packed(asyncio.run(sights(Path(folder), SIGHT_CELLS))),
        }
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
