"""번호를 받고도 추적하지 못한 매수의 행이 보이지 않는 동안의 끝의 길 전부의 표 (#3945).

어댑터의 꼴, 증권사의 사실, 끝의 길, 행이 보이는 때의 곱이다. 때마다 예약, 관문, 대사,
알림, 장부를 적는다. 봇 관리자, 규칙, 자금, 게이트웨이, 추적기, 폴러, 대사와 DB가
실제이고 증권사의 HTTP와 시계만 가짜다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지
않는다.

``fixtures/unseen_ends_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._unseen_ends <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any, cast

from ante.account.errors import AccountSuspendedError
from ante.bot.exceptions import BotError
from ante.broker.base import HistoryProof
from ante.eventbus.events import (
    OrderCancelEvent,
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from tests.unit._fill_verdicts import SAME, SIZE, judged, use
from tests.unit._reservation_table import _copied
from tests.unit._revive_table import ORDERS, filled, happen, happened, ledger, place
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, within
from tests.unit._unanswered_rig import DAY, World
from tests.unit.test_unanswered_books import book, reconcile

SHAPES: dict[str, tuple[Any, bool]] = {
    "국내 실전": (None, False),
    "국내 모의": (None, True),
    "해외 실전, 근거 없음": (frozenset(), False),
    "해외 실전, 근거 있음": (frozenset(HistoryProof), False),
    "해외 모의": (frozenset(), True),
}
"어댑터가 쓰는 근거의 목록과 모의투자인지. 실제 어댑터는 ``test_revive_shown.py`` 다."
FACTS = {"없는 주문": None, "열림": 0.0, "일부 체결": 4.0, "전부 체결": 10.0}
NEVER, SAME_DAY, NEXT_DAY = "끝내 보이지 않음", "그날 보임", "다음 날 보임"
WHENS = (NEVER, SAME_DAY, NEXT_DAY)
ABOUT = "접수 여부"
LATE = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요"


async def _nothing(_: World) -> None:
    """날이 지나 만료된다."""


async def _strategy(at: World) -> None:
    await at.desk.bus.publish(
        OrderCancelEvent(
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            order_id=at.order_id,
            reason="test",
        )
    )


async def _person(at: World) -> None:
    """앱에서 한 취소."""
    if (order := at.exchange.orders.get(at.number)) is not None:
        order.open = False
        order.row["cncl_yn"] = "Y"


async def _stop(at: World) -> None:
    await at.desk.stop()


async def _halt(at: World) -> None:
    """킬 스위치가 부르는 계좌의 정지."""
    await at.desk.suspend()


async def _delete(at: World) -> None:
    assert at.desk.manager is not None
    with contextlib.suppress(BotError):
        await within(at.desk.manager.remove_bot(BOT))


async def _shutdown(at: World) -> None:
    await _reboot(at)


async def _die(at: World) -> None:
    at.hands.path = _copied(at)
    await _reboot(at)


async def _reboot(at: World) -> None:
    broker = at.desk.broker
    await at.reboot()
    at.desk.broker.history_proofs = broker.history_proofs
    at.desk.broker.is_paper = broker.is_paper
    at.desk.broker.backfills_from_holdings = broker.backfills_from_holdings  # type: ignore[method-assign]


ENDS: dict[str, Callable[[World], Awaitable[None]]] = {
    "만료": _nothing,
    "전략의 취소": _strategy,
    "사람의 취소": _person,
    "봇의 정지": _stop,
    "킬 스위치": _halt,
    "봇의 삭제": _delete,
    "정상 종료": _shutdown,
    "죽음": _die,
}
AFTER = "정산의 뒤에 "
CUT_ENDS = ("열림", "취소됨", "만료됨", f"{AFTER}취소됨", f"{AFTER}만료됨")
CUT_FILLS = {"일부": (300.0, 0.0), "전부": (900.0, 0.0), "답의 뒤에 더": (300.0, 400.0)}
"끊긴 답에 든 체결과, 그 답과 반영의 사이에 더 난 체결."
CUT_WAYS = ("다음 폴에 온전함", "이어서 끊김")
CUT_CELLS = [
    " / ".join(cell) for cell in product(SHAPES, CUT_ENDS, CUT_FILLS, CUT_WAYS)
]
"온전하지 않은 목록에 못 본 주문의 행이 먼저 오는 칸."
REVISIONS: dict[str, dict[str, float]] = {
    "가격을 내림": {"quantity": 10.0, "price": 990.0},
    "가격을 올림": {"quantity": 10.0, "price": 1010.0},
    "수량을 줄임": {"quantity": 5.0, "price": 990.0},
    "수량을 적지 않음": {"price": 990.0},
}
REVISED = [f"{kind} {side}" for kind, side in ORDERS]
REVISED_CELLS = [" / ".join(cell) for cell in product(SHAPES, REVISED, REVISIONS)]
"못 본 주문의 정정의 칸. 유형은 주문의 것이다(정정의 요청에는 유형이 없다)."
CELLS = [" / ".join(cell) for cell in product(SHAPES, FACTS, ENDS, WHENS)]
STEPS = (
    ["첫 폴", "끝의 길", "그 뒤의 폴", "그날의 셋째 폴"]
    + [f"{day}일째의 {poll}" for day in (1, 2, 3) for poll in ("폴", "둘째 폴", "저녁")]
    + ["봇의 정지", "그 뒤의 폴"]
)
type Seen = dict[str, Any]


async def _seen(at: World) -> Seen:
    """지금의 그 주문의 예약과 두 물음과 장부. 알림은 앞의 때부터다."""
    desk = at.desk
    gone = desk.treasury.get_budget(BOT) is None
    use(desk, SIZE, 90000.0)
    at.repeat()
    shut = True if gone else bool(await judged(desk, SAME))
    rows = await desk.db.fetch_all(
        "SELECT COALESCE(SUM(quantity), 0) AS n FROM trades"
        " WHERE order_id = ? AND status = 'filled'",
        (at.order_id,),
    )
    told = [n.title for n in at.told if at.order_id in n.message]
    at.told.clear()
    held = desk.treasury.get_reservations(BOT).get(at.order_id, 0.0)
    return {
        "reserved": round(held, 4),
        "shut": shut or gone,
        "rests": desk.tracker.known_doubt(ACCOUNT, SYMBOL) is not None,
        "booked": float(rows[0]["n"]),
        "book": await book(at),
        "told": sorted(t for t in told if ABOUT in t or t == LATE),
        "gone": gone,
    }


def _dress(at: World, shape: str) -> None:
    """그 꼴의 어댑터로 입힌다."""
    proofs, paper = SHAPES[shape]
    at.desk.broker.history_proofs = proofs
    at.desk.broker.is_paper = paper
    at.desk.broker.backfills_from_holdings = lambda: paper and proofs is None  # type: ignore[method-assign]


async def walked(at: World, cell: str) -> dict[str, Any]:
    """그 칸을 끝까지 걷는다."""
    shape, fact, end, when = cell.split(" / ")
    _dress(at, shape)
    await place(at, "limit", "buy")
    if FACTS[fact]:
        happen(at, fact)
    real = happened(at)
    if fact == "없는 주문":
        del at.exchange.orders[at.number]
        real = 0.0
    at.exchange.hidden = {at.number}
    at.told.clear()
    seen = []

    async def poll() -> None:
        at.hands.clock.advance(60.0)
        await at.poll()
        seen.append(await _seen(at))

    await poll()
    await ENDS[end](at)
    seen.append(await _seen(at))
    await poll()
    if when == SAME_DAY:
        at.exchange.hidden = set()
    await poll()
    for day in (1, 2, 3):
        at.exchange.close()
        at.hands.clock.advance(DAY - 7 * 3600.0)
        await poll()
        if when == NEXT_DAY:
            at.exchange.hidden = set()
        await poll()
        if at.desk.treasury.get_budget(BOT) is not None and day < 3:
            await reconcile(at)
        at.hands.clock.advance(6.5 * 3600.0)
        await poll()
    if at.desk.treasury.get_budget(BOT) is not None:
        manager = at.desk.manager
        assert manager is not None
        with contextlib.suppress(BotError, AccountSuspendedError):
            await within(manager.start_bot(BOT))
            await at.desk.stop()
    seen.append(await _seen(at))
    await poll()
    assert len(seen) == len(STEPS)
    broker = at.exchange.holdings().get(SYMBOL, (0.0, 0.0))[0]  # type: ignore[attr-defined]
    return {"real": real, "broker": broker, "seen": seen}


async def cut_first(at: World, cell: str) -> dict[str, Any]:
    """끊긴 목록의 체결이 먼저 온 뒤의 정산과, 바로 이은 매수의 답과, 그 뒤의 돈."""
    shape, end, fills, way = cell.split(" / ")
    desk, poller = at.desk, cast(Any, at.desk.poller)
    _dress(at, shape)
    at.repeat()
    await place(at, "limit", "buy", size=900.0)
    at.exchange.hidden = {at.number}
    await at.poll()
    first, later = CUT_FILLS[fills]
    at.exchange.fill(first, 1000.0, at.number)
    at.exchange.hidden, at.exchange.cut = set(), {at.sent_on}
    ask = poller._ask

    async def close() -> None:
        if end.endswith("취소됨"):
            await desk.stop()
        elif end.endswith("만료됨"):
            await desk.tracker.mark_terminal(at.order_id, "expired")

    async def asked(*day: Any, **more: Any) -> Any:
        answer = await ask(*day, **more)
        poller._ask = ask
        at.exchange.fill(later, 1000.0, at.number)
        if not end.startswith(AFTER):
            await close()
        return answer

    seen: list[Any] = []

    async def note() -> None:
        held = desk.reserved().get(at.order_id, 0.0)
        got = await filled(at)
        unknown = desk.tracker.known_doubt(ACCOUNT, SYMBOL) is not None
        seen.append([round(held), round(desk.available()), got, unknown])

    if later:
        poller._ask = asked
    elif not end.startswith(AFTER):
        await close()
    await at.poll()
    await note()
    if end.startswith(AFTER):
        await close()
        await desk.treasury._release_expired_reservations()
        await note()
    manager = desk.manager
    assert manager is not None
    if end.endswith("취소됨"):
        await within(manager.start_bot(BOT))
    sent, mine = len(at.exchange.placed), (at.order_id, at.number)
    await place(at, "limit", "buy", tracked=True, size=600.0)
    bought = len(at.exchange.placed) > sent
    at.order_id, at.number = mine
    if way == CUT_WAYS[0]:
        at.exchange.cut = set()
    for _ in range(2):
        at.hands.clock.advance(60.0)
        await at.poll()
        await desk.treasury._release_expired_reservations()
        await note()
    return {"real": first + later, "bought": bought, "seen": seen}


async def cut_table(folder: Path, cells: list[str]) -> dict[str, Any]:
    found = {}
    for i, cell in enumerate(cells):
        async with ledger(folder, f"cut-{i}") as at:
            found[cell] = await cut_first(at, cell)
    return found


async def revised(at: World, cell: str, *, tracked: bool = False) -> dict[str, Any]:
    """그 주문의 정정이 증권사로 나간 수와 전략이 받은 답. 행이 보이기 앞과 뒤다."""
    shape, order, change = cell.split(" / ")
    kind, side = order.split(" ")
    _dress(at, shape)
    await place(at, kind, side, tracked=tracked)
    heard: list[str] = []
    for told in (OrderModifyExecutedEvent, OrderModifyRejectedEvent):
        at.desk.bus.subscribe(
            told, lambda e: heard.append(getattr(e, "reason", "") or type(e).__name__)
        )
    ask = partial(
        OrderModifyEvent,
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        order_id=at.order_id,
        symbol=SYMBOL,
        side=side,
    )
    seen = []
    at.exchange.hidden = {at.number}
    for _ in range(2):
        await at.poll()
        at.exchange.sent.clear()
        heard.clear()
        await within(at.desk.bus.publish(ask(**REVISIONS[change])))
        seen.append([len(at.exchange.sent), list(heard)])
        at.exchange.hidden = set()
    return {"unseen": seen[0], "seen": seen[1]}


async def revised_table(
    folder: Path, cells: list[str], *, tracked: bool = False
) -> dict[str, Any]:
    found = {}
    for i, cell in enumerate(cells):
        async with ledger(folder, f"revised-{tracked}-{i}") as at:
            found[cell] = await revised(at, cell, tracked=tracked)
    return found


async def table(folder: Path, cells: list[str]) -> dict[str, Any]:
    found = {}
    for i, cell in enumerate(cells):
        async with ledger(folder, str(i)) as at:
            found[cell] = await walked(at, cell)
    return found


def packed(found: dict[str, Any]) -> dict[str, Any]:
    """같은 때를 한 번만 적은 꼴."""
    lines: dict[str, int] = {}
    cells = {
        cell: [
            made["real"],
            made["broker"],
            [
                lines.setdefault(json.dumps(at, ensure_ascii=False), len(lines))
                for at in made["seen"]
            ],
        ]
        for cell, made in found.items()
    }
    return {"lines": [json.loads(text) for text in lines], "cells": cells}


def unpacked(given: dict[str, Any]) -> dict[str, Any]:
    return {
        cell: {"real": r, "broker": b, "seen": [given["lines"][i] for i in at]}
        for cell, (r, b, at) in given["cells"].items()
    }


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as folder:
        found = packed(asyncio.run(table(Path(folder), CELLS)))
        found["cut"] = asyncio.run(cut_table(Path(folder), CUT_CELLS))
        found["revised"] = asyncio.run(revised_table(Path(folder), REVISED_CELLS))
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
