"""대사가 미룬 종목의 매수를 규칙마다 판정한 표 (#4000 PR 3b의 W1).

칸은 대사가 미룬 까닭과 그동안의 외부의 매매의 곱이고, 칸마다 때에서 규칙의 열마다
매수 셋과 매도 하나의 판정을 적는다. ``fixed`` 는 장부를 증권사의 보유로 고치고 까닭을
보지 않을 때의 판정이다. 표지에 기대지 않고 「대사가 고쳤으면 막혔을 매수」를 가른다.
봇 관리자, 규칙, 자금, 게이트웨이, 추적기, 반영, 폴러, 주기 대사, 국내 어댑터와 DB가
실제이다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/rested_gate_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를 두고
``PYTHONPATH=src:. python -m tests.unit._rested_gate <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Awaitable, Callable
from itertools import product
from pathlib import Path
from typing import Any

from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.broker.exceptions import IncompleteListError
from ante.core import clock
from ante.core.fill_report import UnfitFill
from ante.eventbus.events import PositionMismatchEvent
from ante.trade.reconciler import PositionReconciler
from tests.unit import _unanswered_rig as rig
from tests.unit._fill_verdicts import (
    BOT_APART,
    SAME,
    SELL,
    SYMBOL_APART,
    judged,
    use,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, signal, within
from tests.unit._unanswered_readers import COLUMNS, Ledger, _row, _written, opened
from tests.unit._unanswered_rig import World, lose

QUESTIONS = (SAME, SYMBOL_APART, BOT_APART, SELL)
ASKED = [(q, rule, limit) for (rule, limit), q in product(COLUMNS, QUESTIONS)]
OUTSIDE = {"외부 없음": "", "외부의 매수": "buy", "외부의 매도": "sell"}

HELD, UNLOOKED = "보류", "못 읽은 날의 보류"
NAMELESS, UNSEEN, UNREAD = "번호 없는 체결", "기동 뒤 못 읽음", "마지막 이력"
MINE, GONE = "그 봇의 모르는 매수", "지운 봇의 모르는 매수"
SENDING, OPEN = "보내는 중", "보내는 중에 미룬 뒤 열린 채"
RACED, BROKEN = "쓰기의 바로 앞", "까닭을 읽지 못함"
DELAYED, UNSOLD = "기동의 첫 대사", "줄이는 보정의 예외"
NOTHING = "까닭 없음"
WHYS = (
    HELD,
    UNLOOKED,
    NAMELESS,
    UNSEEN,
    UNREAD,
    MINE,
    GONE,
    SENDING,
    OPEN,
    RACED,
    BROKEN,
    DELAYED,
    UNSOLD,
    NOTHING,
)
CELLS = [" / ".join(cell) for cell in product(WHYS, OUTSIDE)]
DURING, ENDED, AGAIN, FIXED = (
    "미룬 동안",
    "까닭이 끝난 뒤",
    "열린 주문으로 설명된 대사의 뒤",
    "다시 판정한 대사의 뒤",
)

SHORT = {
    "exceed": "x",
    "holding_quote_unavailable: ": "q",
    "held_fill": "H",
    "unseen_day": "S",
    "unowned_fill": "N",
    "unanswered_order": "A",
    "history_overdue": "R",
    "reconcile_pending": "M",
}
"판정의 글자. 통과는 o다."


def letter(reason: str) -> str:
    if not reason:
        return "o"
    [found] = [short for word, short in SHORT.items() if word in reason]
    return found


def scheduler(at: World, **over: Any) -> ReconcileScheduler:
    """실제 봇 관리자를 보는 주기 대사."""
    desk = at.desk
    assert desk.manager is not None
    made = PositionReconciler(
        trade_service=desk.trades,
        eventbus=desk.bus,
        order_tracker=desk.tracker,
        account_service=desk.accounts,
    )
    return ReconcileScheduler(
        made, desk.broker, desk.manager, desk.bus, broker_account_id=ACCOUNT, **over
    )


async def reconcile(at: World, *, cut: bool = False, **over: Any) -> None:
    """대사 한 회. ``cut`` 이면 보유가 끝까지 오지 않아 받은 행만 견준다."""
    broker: Any = at.desk.broker
    real = broker.get_account_positions

    async def received() -> Any:
        error = IncompleteListError("fake", query="q", received=await real())
        error.whole_rows = True
        raise error

    if cut:
        broker.get_account_positions = received
    try:
        await within(scheduler(at).run_once(**over))
    finally:
        broker.get_account_positions = real


def outside(at: World, side: str) -> None:
    """앱에서 사람이 낸 매매. 빈 글이면 없다."""
    if side:
        code = "02" if side == "buy" else "01"
        at.exchange.extra.append(
            _row(at, "0000000077", 3.0, ord_qty="3", sll_buy_dvsn_cd=code)
        )


def held(at: World) -> float:
    """증권사에 실제로 있는 수량."""
    ledger: Any = at.exchange
    return float(ledger.holdings().get(SYMBOL, (0.0, 0.0))[0])


async def book(at: World) -> float:
    now = await at.desk.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
    return float(now["quantity"])


async def _put(at: World, quantity: float) -> None:
    await at.desk.trades.correct_position(
        bot_id=BOT, symbol=SYMBOL, quantity=quantity, reason="t", account_id=ACCOUNT
    )


type End = Callable[[], Awaitable[Any]]


async def _held(at: World, reason: str) -> End:
    tracker, number = at.desk.tracker, list(at.exchange.orders)[-1]
    [found] = await tracker.orders_by_number(ACCOUNT, number)
    unfit = UnfitFill(number, at.sent_on, reason, False)
    tracker.hold_fill(found.record, unfit)

    async def end() -> None:
        tracker.release_fill(found.record.order_id, unfit.key)

    return end


async def _unpolled(at: World, *, boot: bool, side: str = "buy") -> End:
    """체결이 더 올 수 있는 끝난 주문이 있고 이력을 읽지 못한다."""
    [order_id] = await at.desk.give(signal("limit", side))
    await at.desk.tracker.mark_terminal(order_id, "cancelled")
    ledger: Any = at.exchange
    ledger.down = True
    if boot:
        await at.reboot()
    await at.poll()

    async def end() -> None:
        ledger.down = False
        at.hands.clock.advance(61.0)
        await at.poll()

    return end


async def began(at: World, why: str) -> End:
    """그 까닭을 세우고, 그것을 끝내는 함수를 준다."""
    tracker, store = at.desk.tracker, at.desk.tracker.submissions
    if why in (HELD, UNLOOKED):
        unread = "그 날의 내역을 끝까지 보지 못했다"
        return await _held(at, unread if why == UNLOOKED else "까닭")
    if why in (UNSEEN, BROKEN):
        return await _unpolled(at, boot=True)
    if why in (UNREAD, UNSOLD):
        return await _unpolled(at, boot=False, side="sell" if why == UNSOLD else "buy")
    if why == MINE:
        await lose(at, "limit", "buy", None)
    elif why == GONE:
        await _written(at, "gone", sent=True)
    elif why in (SENDING, OPEN):
        await _written(at, BOT, sent=False)
    elif why == NAMELESS:
        tracker.saw_nameless(ACCOUNT, at.sent_on, frozenset({SYMBOL}))

    async def end() -> None:
        if why in (MINE, GONE):
            await store.end([at.order_id], "2026-12-29T01:00:00")
        elif why == SENDING:
            await store.close(at.order_id, alive=False, number=None)
        elif why == OPEN:
            await opened_late(at)
        tracker.drop_nameless(ACCOUNT, at.sent_on)

    return end


async def opened_late(at: World) -> None:
    """보내던 그 매수가 접수돼 열린 채 추적에 적힌다."""
    await at.desk.tracker.open(
        order_id=at.order_id,
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id="0000000088",
        symbol=SYMBOL,
        side="buy",
        order_type="limit",
        ordered_qty=10.0,
        submitted_date=at.sent_on,
        submitted_at=clock.now(None).isoformat(),
        order_price=1000.0,
    )


async def first_round(at: World, why: str) -> None:
    """까닭이 선 채 도는 대사 한 회."""
    tracker: Any = at.desk.tracker
    if why == RACED:

        def seen(_: PositionMismatchEvent) -> None:
            tracker.saw_nameless(ACCOUNT, at.sent_on, frozenset({SYMBOL}))

        at.desk.bus.subscribe(PositionMismatchEvent, seen)
        await reconcile(at)
        at.desk.bus.unsubscribe(PositionMismatchEvent, seen)
        return
    real = tracker._may_fill

    async def broken(*_: Any) -> Any:
        raise RuntimeError("fake")

    if why == BROKEN:
        tracker._may_fill = broken
    try:
        await reconcile(at, cut=why == UNSOLD, skip_external_buy=why == DELAYED)
    finally:
        tracker._may_fill = real


async def _letters(at: World) -> str:
    desk = at.desk
    await within(desk.treasury._do_sync(desk.broker, desk.positions))
    found = ""
    for question, rule, limit in ASKED:
        use(desk, rule, limit)
        found += letter(await judged(desk, question))
    desk.engine.clear_rules()
    return found


async def look(at: World, when: str) -> dict[str, Any]:
    """그때의 판정과, 장부를 고쳤을 때의 판정과, 두 수량."""
    desk, engine = at.desk, at.desk.engine
    desk.treasury._sync_interval_seconds = 10**9
    engine._allow_unrecovered_buy_overlap_default = True
    ours, letters = await book(at), await _letters(at)
    looks: Any = engine._doubts
    engine._doubts = lambda _: []  # type: ignore[method-assign]
    await _put(at, held(at))
    fixed = await _letters(at)
    await _put(at, ours)
    engine._doubts = looks  # type: ignore[method-assign]
    return {
        "when": when,
        "letters": letters,
        "fixed": fixed,
        "book": ours,
        "held": held(at),
        "doubts": sorted({d.kind.name for d in desk.tracker.doubts(ACCOUNT)}),
    }


async def walked(at: World, cell: str) -> list[dict[str, Any]]:
    """그 칸을 때마다 걷고 적은 것을 준다."""
    why, traded = cell.split(" / ")
    at.sent_on = clock.now(rig.KST).strftime("%Y%m%d")
    end = await began(at, why)
    outside(at, OUTSIDE[traded])
    await first_round(at, why)
    seen = [await look(at, DURING)]
    await end()
    seen.append(await look(at, ENDED))
    if why == OPEN:
        for _ in range(2):
            await reconcile(at)
        seen.append(await look(at, AGAIN))
        await at.desk.tracker.mark_terminal(at.order_id, "cancelled")
    await reconcile(at)
    seen.append(await look(at, FIXED))
    return seen


async def table(folder: Path, cells: list[str]) -> dict[str, Any]:
    """그 칸들의 표. 칸마다 시계를 처음부터 센다."""
    found: dict[str, Any] = {}
    for i, cell in enumerate(cells):
        manual = Hands(folder / "clock").clock
        with clock.use_clock(manual):
            async with opened(folder / f"{i}.db", manual) as at:
                assert isinstance(at.exchange, Ledger)
                found[cell] = await walked(at, cell)
    return found


def _main(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder), CELLS))
    lines = [f"{json.dumps(c)}: {json.dumps(v)}" for c, v in found.items()]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
