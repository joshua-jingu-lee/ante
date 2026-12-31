"""접수 여부를 모르게 된 주문의 뒤를 며칠 동안 따라가는 표 (#3945 V3).

틀은 ``_unanswered_rig.py`` 다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/unanswered_table_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 위에서
``PYTHONPATH=src:. python -m tests.unit._unanswered_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.unit._stop_limit_rig import (
    BOT,
    SYMBOL,
    Hands,
    signal,
    within,
)
from tests.unit._unanswered_rig import (
    DAY,
    ORDERS,
    OTHER,
    WORLDS,
    Raw,
    World,
    lose,
    undropped,
    world,
)

LEDGER = ("reserved", "budget", "positions", "trades", "tracked", "sent", "updates")
"고치기 전과 같아야 하는 칸."
FREE = ("record", "notices", "asked", "doubts")
"다를 수 있는 칸."


async def _days(at: World, *names: str) -> None:
    """같은 날의 폴, 날이 바뀐 폴 둘, 그다음 날의 폴 둘."""
    await at.note("보냄")
    await at.poll()
    await at.note("같은 날의 폴")
    for name in names or ("다음 날", "그다음 날"):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        for turn in ("첫 폴", "둘째 폴"):
            await at.poll()
            await at.note(f"{name}의 {turn}")
            at.hands.clock.advance(60.0)


async def _plain(at: World) -> None:
    await _days(at)


async def _rebooted(at: World) -> None:
    """서버가 멈춘 동안 날이 바뀐다."""
    await at.note("보냄")
    at.hands.clock.advance(DAY)
    await at.reboot()
    await _days(at, "이틀 뒤", "사흘 뒤")


async def _rebooted_same_day(at: World) -> None:
    await at.reboot()
    await _days(at)


async def _rebooted_after_the_end(at: World) -> None:
    await _days(at, "다음 날")
    await at.reboot()
    at.hands.clock.advance(DAY)
    await at.poll()
    await at.note("다시 띄운 뒤")


async def _beside_an_order_of_today(at: World) -> None:
    """날마다 열린 주문이 있어 본 조회도 돈다."""
    await at.note("보냄")
    for name in ("다음 날", "그다음 날"):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.desk.give(replace(signal("limit"), symbol=OTHER))
        await at.poll()
        await at.note(name)


async def _nameless_today(at: World) -> None:
    """본 조회는 번호 없는 체결로 온전하지 않고 지난 날은 온전하다."""
    at.hands.clock.advance(DAY)
    await at.desk.give(replace(signal("limit"), symbol="000270"))
    at.exchange.fill(1.0, 995.0)
    at.exchange.row_of()["odno"] = ""
    for turn in range(3):
        await at.poll()
        await at.note(f"폴 {turn}")
    at.hands.clock.advance(DAY)
    for turn in range(2):
        await at.poll()
        await at.note(f"그다음 날의 폴 {turn}")


def _stray(at: World, **over: Any) -> Raw:
    """그 날의 번호 없는 체결의 행."""
    return {
        "ord_dt": at.sent_on, "odno": "", "orgn_odno": "", "pdno": SYMBOL,
        "sll_buy_dvsn_cd": "02", "ord_qty": "3", "tot_ccld_qty": "3",
        "tot_ccld_amt": "2985", "ord_unpr": "995", "stpm_cndt_pric": "0",
        "rjct_qty": "0", "cncl_yn": "", "cncl_cfrm_qty": "0", **over,
    }  # fmt: skip


def _with_a_stray(**over: Any) -> Any:
    async def arranged(at: World) -> None:
        at.exchange.extra = [_stray(at, **over)]
        await _days(at)

    return arranged


async def _failing(at: World) -> None:
    at.exchange.broken = {at.sent_on}
    await _days(at, "다음 날")
    at.exchange.broken = set()
    await at.poll()
    await at.note("나은 뒤")


async def _cut(at: World) -> None:
    at.exchange.cut = {at.sent_on}
    await _days(at, "다음 날")
    at.exchange.cut = set()
    await at.poll()
    await at.note("나은 뒤")


async def _appears(at: World) -> None:
    """끝낼 때는 이력에 없고 그다음 날에 나타난다."""
    at.exchange.hidden = {at.number}
    await _days(at, "다음 날")
    at.exchange.hidden = set()
    at.hands.clock.advance(DAY)
    for turn in range(2):
        await at.poll()
        await at.note(f"나타난 뒤의 폴 {turn}")


async def _removed(at: World) -> None:
    """봇을 지워 예산을 환수한다. 이력은 이어서 실패한다."""
    at.exchange.broken = {at.sent_on}
    await at.note("보냄")
    manager = at.desk.manager
    assert manager is not None
    await within(manager.remove_bot(BOT))
    await at.poll()
    await at.note("지운 뒤의 폴")
    at.hands.clock.advance(DAY)
    for turn in range(2):
        await at.poll()
        await at.note(f"다음 날의 폴 {turn}")


async def _reused(at: World) -> None:
    """뒤의 날의 다른 주문이 그 번호를 다시 쓴다."""
    await at.note("보냄")
    at.hands.clock.advance(DAY)
    old = dict(at.exchange.orders)
    at.exchange.orders.clear()
    at.exchange.extra = [o.row for o in old.values()]
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    at.exchange.fill(2.0, 995.0)
    for turn in range(2):
        await at.poll()
        await at.note(f"다음 날의 폴 {turn}")


async def _traded(at: World) -> None:
    """모르는 주문의 날이 지난 폴의 앞과 뒤에 정정, 취소, 매도, 매수, 정지를 한다."""
    at.hands.clock.advance(DAY)
    at.repeat()
    desk, script = at.desk, at.desk.script
    [first] = await desk.give(replace(signal("limit", quantity=1.0), symbol=OTHER))
    [second] = await desk.give(signal("limit", quantity=1.0))
    script.modifies = [(first, 990.0)]
    await desk.step()
    await at.poll()
    await at.note("정정 뒤의 폴")
    script.cancels = [first]
    await desk.step()
    await desk.give(signal("limit", side="sell", quantity=2.0))
    await at.poll()
    await at.note("취소와 매도 뒤의 폴")
    await desk.stop()
    await at.poll()
    await at.note("정지 뒤의 폴")
    assert first != second


PATHS = {
    "이어서 돎": _plain,
    "멈춘 동안 날이 바뀜": _rebooted,
    "같은 날에 다시 띄움": _rebooted_same_day,
    "끝낸 뒤 다시 띄움": _rebooted_after_the_end,
    "오늘의 주문과 함께": _beside_an_order_of_today,
    "본 조회만 번호 없는 체결": _nameless_today,
    "그 날에 같은 종목의 번호 없는 체결": _with_a_stray(),
    "그 날에 다른 종목의 번호 없는 체결": _with_a_stray(pdno=OTHER),
    "그 날에 종목을 모르는 번호 없는 체결": _with_a_stray(pdno=""),
    "그 날에 체결을 모르는 행": _with_a_stray(
        odno="77", ord_qty="10", ord_unpr="1000", tot_ccld_qty="", tot_ccld_amt=""
    ),
    "그 날의 조회가 실패하다 나음": _failing,
    "그 날의 목록이 끊기다 나음": _cut,
    "끝낸 뒤 나타남": _appears,
    "봇을 지움": _removed,
    "번호가 다시 쓰임": _reused,
    "정정과 취소와 매도와 정지": _traded,
}
REFUSED = "거부된 기록을 지우지 못한 채 다시 띄움"
CELLS = [" / ".join(c) for c in product(PATHS, ORDERS, WORLDS)] + [REFUSED]
"지나는 길, 주문, 증권사의 사실."


async def walked(at: World, cell: str) -> list[dict[str, Any]]:
    """그 칸을 끝까지 걷고 때마다 적은 것을 준다."""
    if cell == REFUSED:
        await undropped(at)
        await _days(at)
        return at.seen
    path, order, world = cell.split(" / ")
    kind, side = ORDERS[order]
    await at.desk.hold()
    at.told.clear()
    at.asked = len(at.exchange.asked)
    await lose(at, kind, side, WORLDS[world])
    await PATHS[path](at)
    return at.seen


async def table(folder: Path, cells: list[str]) -> dict[str, list[dict[str, Any]]]:
    """그 칸들의 표. 칸마다 시계를 처음부터 센다. 내역의 주문은 붙이지 않는다."""
    found = {}
    for i, cell in enumerate(cells):
        manual = Hands(folder / "clock").clock
        with clock.use_clock(manual):
            async with world(folder / f"{i}.db", manual) as at:
                at.reclaims = False
                at.keep_unrevived()
                found[cell] = await walked(at, cell)
    return found


def packed(found: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """같은 장부를 한 번만 적은 꼴."""
    books: dict[str, int] = {}
    cells = {}
    for cell, seen in found.items():
        lines = []
        for at in seen:
            book = json.dumps([at[name] for name in LEDGER], ensure_ascii=False)
            number = books.setdefault(book, len(books))
            lines.append([at["when"], number, *(at[name] for name in FREE)])
        cells[cell] = lines
    return {"books": list(books), "cells": cells}


def unpacked(given: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """``packed`` 를 되돌린 표."""
    return {
        cell: [
            {
                "when": when,
                **dict(zip(LEDGER, json.loads(given["books"][number]), strict=True)),
                **dict(zip(FREE, free, strict=True)),
            }
            for when, number, *free in lines
        ]
        for cell, lines in given["cells"].items()
    }


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        found = packed(asyncio.run(table(Path(folder), CELLS)))
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
