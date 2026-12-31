"""되살린 주문의 체결을 반영하기 앞에 base보다 약해지는 칸 (#3945 PR 5b-1)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.bot.desired_store import DesiredStore
from ante.bot.lifecycle import Desired
from ante.core import clock
from ante.core.fill_report import Stage
from ante.eventbus.events import OrderCancelledEvent, OrderSubmittedEvent
from ante.trade.order_submissions import untracked_reservations
from ante.trade.reconciler import PositionReconciler
from ante.treasury import Treasury
from tests.unit._fill_verdicts import SAME, SIZE, judged, use
from tests.unit._halt_mark_table import ENDED, NO, UNTRACKED, Parked, parking
from tests.unit._leftover_rig import relisted, rounds
from tests.unit._revive_table import (
    DELETE,
    GONE,
    OPEN,
    PART,
    WHOLE,
    Turn,
    filled,
    happen,
    happened,
    ledger,
    place,
    wrong,
)
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Hands,
    signal,
    stop_limit,
    within,
)
from tests.unit._unanswered_rig import DAY, TITLE, World, lose
from tests.unit.test_revive_provisional import _outside
from tests.unit.test_unanswered_books import book, reconcile


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    async with ledger(tmp_path, "one") as made:
        yield made


@pytest.fixture
async def hands(tmp_path: Path) -> AsyncIterator[Hands]:
    made = Hands(tmp_path / "ledger.db")
    with clock.use_clock(made.clock):
        try:
            yield made
        finally:
            for desk in reversed(made.opened):
                if desk.db._writer is not None:
                    await desk.shut()


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("read", ["get_late_fill_watch", "get_open_orders"])
async def test_a_cancel_between_the_reads_of_a_poll_keeps_the_order_unread(
    at: World, side: str, read: str
) -> None:
    """폴이 주문을 읽는 두 조회의 사이에 취소돼도 체결을 반영하기 앞에 빼지 않는다."""
    await place(at, "limit", side)
    happen(at, PART)
    tracker: Any = at.desk.tracker
    real = getattr(tracker, read)

    async def stopped(*given: Any) -> Any:
        found = await real(*given)
        setattr(tracker, read, real)
        await at.desk.stop()
        return found

    setattr(tracker, read, stopped)
    await at.poll()
    assert await at.desk.status(at.order_id) == "cancelled"
    assert wrong(at) == []
    await reconcile(at)
    await at.poll()
    assert await filled(at) == 4.0
    assert await book(at) == (14.0 if side == "buy" else 6.0)


@pytest.mark.parametrize("tracked", [False, True], ids=["revived", "tracked"])
async def test_an_order_cancelled_between_the_reads_is_asked_as_ended_once(
    at: World, tracked: bool
) -> None:
    """열린 주문으로 읽은 뒤 취소된 주문은 늦은 체결의 감시에만 든다."""
    await place(at, "stop_limit", "buy", tracked=tracked)
    tracker, poller = at.desk.tracker, at.desk.poller
    real: Any = tracker.get_open_orders
    watch, seen = poller._watch_stop_limits, []

    async def stopped(account_id: str) -> Any:
        found = await real(account_id)
        tracker.get_open_orders = real  # type: ignore[method-assign]
        await at.desk.stop()
        return found

    async def watched(
        rows: Any, opened: Any, late: Any, *rest: Any, **more: Any
    ) -> Any:
        seen.append(([o.order_id for o in opened], [o.order_id for o in late]))
        return await watch(rows, opened, late, *rest, **more)

    tracker.get_open_orders = stopped  # type: ignore[method-assign]
    poller._watch_stop_limits = watched  # type: ignore[method-assign]
    await at.poll()
    assert await at.desk.status(at.order_id) == "cancelled"
    assert seen == [([], [at.order_id])]


@pytest.mark.parametrize(("side", "outside"), [("buy", -8), ("sell", 6)])
async def test_a_revived_order_is_still_unread_after_a_restart(
    at: World, side: str, outside: int
) -> None:
    """다시 띄운 뒤 이력을 묻기 앞의 수동 대사도 그 종목을 고치지 않는다."""
    await place(at, "limit", side)
    happen(at, PART)
    _outside(at, outside)
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()
    assert await at.desk.status(at.order_id) == "open"
    await at.reboot()
    desk = at.desk
    assert wrong(at) == []
    fixer = PositionReconciler(
        trade_service=desk.trades,
        eventbus=desk.bus,
        order_tracker=desk.tracker,
        account_service=desk.accounts,
    )
    began = fixer.asks(ACCOUNT)
    held = await desk.broker.get_account_positions()
    assert not await fixer.reconcile(BOT, held, account_id=ACCOUNT, began=began)
    assert await book(at) == 10.0
    at.exchange.down = False  # type: ignore[attr-defined]
    await at.poll()
    assert await book(at) == (14.0 if side == "buy" else 6.0)
    await at.poll()
    assert await desk.db.fetch_all("SELECT * FROM order_submissions") == []
    assert desk.tracker.known_doubt(ACCOUNT, SYMBOL) is None


async def test_a_cancel_before_the_fills_are_read_keeps_the_reservation(
    at: World,
) -> None:
    """되살린 매수가 반영의 앞에 취소돼도 체결의 지출이 들 때까지 예약을 둔다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()
    before = at.desk.available()
    await at.desk.stop()
    await at.poll()
    assert await at.desk.status(at.order_id) == "cancelled"
    assert (at.desk.available(), at.order_id in at.desk.reserved()) == (before, True)
    at.exchange.down = False  # type: ignore[attr-defined]
    await at.poll()
    assert await filled(at) == 4.0
    assert at.desk.reserved() == {}


async def test_an_unsaved_deletion_refuses_a_revival(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """삭제의 저장이 실패해도 삭제 중인 봇의 주문은 되살리지 않는다."""
    await place(at, "limit", "buy")
    save, release = DesiredStore.save, Treasury.release_budget

    async def saved(self: DesiredStore, bot: str, want: Desired, *a: Any, **k: Any):  # type: ignore[no-untyped-def]
        if want is Desired.DELETE:
            raise OSError("disk I/O error")
        await save(self, bot, want, *a, **k)

    async def released(self: Treasury, bot: str) -> float:
        await within(at.desk.poller._unanswered.look())
        return await release(self, bot)

    monkeypatch.setattr(DesiredStore, "save", saved)
    monkeypatch.setattr(Treasury, "release_budget", released)
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    assert at.desk.treasury.get_budget(BOT) is None
    assert await at.desk.tracker.get(at.order_id) is None


@pytest.mark.parametrize("first", [False, True], ids=["살핀 뒤", "살피기 앞"])
async def test_a_refund_on_either_side_of_a_look_leaves_nothing_wrong(
    at: World, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    """폴이 체결의 번호를 본 때를 사이에 두고 환수가 앞이나 뒤에 끝난다."""
    await place(at, "stop_limit", "buy")
    happen(at, PART)
    turn: Any = Turn(at, "쓰기의 안, 봇을 봄", DELETE)
    here, release = turn.here, Treasury.release_budget
    asked, looked, gone = asyncio.Event(), asyncio.Event(), asyncio.Event()
    refunded: list[bool] = []

    async def spot(name: str) -> None:
        mine = turn.fired and name == "쓰기의 앞, 번호를 봄" and not asked.is_set()
        if mine:
            asked.set()
            if first:
                await within(gone.wait())
            refunded.append(at.desk.treasury.get_budget(BOT) is None)
        await here(name)
        if mine:
            looked.set()

    async def released(self: Treasury, bot: str) -> float:
        await within((asked if first else looked).wait())
        freed = await release(self, bot)
        gone.set()
        return freed

    turn.here = spot
    monkeypatch.setattr(Treasury, "release_budget", released)
    await turn.run()
    assert refunded == [first]
    assert turn.seen == []
    assert at.desk.treasury.get_budget(BOT) is None


async def test_a_resume_during_the_cleanup_does_not_open_the_revival(
    hands: Hands,
) -> None:
    """정리 중의 재개가 저장된 표지를 비운 사이에도 없던 주문은 되살리지 않는다."""
    desk = await hands.boot()
    manager: Any = desk.manager
    gateway: Any = desk.gateway
    exchange: Any = desk.exchange
    [left] = await desk.give(signal("limit", "sell"))
    accept, exchange._cancel = exchange._cancel, lambda _: NO
    cancel, entered, go = gateway.cancel_order, asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **more: Any) -> Any:
        entered.set()
        await go.wait()
        return await cancel(*args, **more)

    gateway.cancel_order = held
    work = [asyncio.ensure_future(manager.stop_bot(BOT))]
    try:
        await within(entered.wait())
        with parking(desk, Parked(ENDED, UNTRACKED)):
            await desk.enter("fill", stop_limit("sell"))
        [order] = desk.tracker.submissions.unknown(ACCOUNT)
        await within(desk.poller._unanswered.look())
        work.append(asyncio.ensure_future(manager.start_bot(BOT)))
        async with asyncio.timeout(10.0):
            while (await manager._desired.load(BOT)).desired is not Desired.RUN:
                await asyncio.sleep(0.001)
        await within(desk.poller._unanswered.look())
        work.append(asyncio.ensure_future(manager.stop_bot(BOT)))
        await asyncio.sleep(0)
    finally:
        go.set()
        await within(asyncio.gather(*work, return_exceptions=True))
    await within(desk.poller._unanswered.look())
    assert await desk.tracker.get(order.order_id) is None
    again = await relisted(hands)
    await within(again.poller._unanswered.look())
    assert await again.tracker.get(order.order_id) is None
    exchange._cancel = accept
    await rounds(again, hands, 2)
    assert await again.status(left) == "cancelled"


# ── 다시 띄운 뒤 이력을 묻기 앞의 수동 대사와 매수 ──


async def _fixed(at: World) -> Any:
    """사람이 부른 고치는 대사가 고친 것."""
    desk = at.desk
    fixer = PositionReconciler(
        trade_service=desk.trades,
        eventbus=desk.bus,
        order_tracker=desk.tracker,
        account_service=desk.accounts,
    )
    began = fixer.asks(ACCOUNT)
    held = await desk.broker.get_account_positions()
    return await fixer.reconcile(BOT, held, account_id=ACCOUNT, began=began)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_nothing_is_fixed_or_bought_before_the_history_after_a_restart(
    tmp_path: Path, side: str
) -> None:
    """체결의 양과 사람의 매매가 어떻든 되살리지 않은 주문처럼 쉬고 막는다."""
    cells = list(product((PART, WHOLE, GONE), (-8, -6, -3, 0, 3, 6, 12)))
    for i, (fact, outside) in enumerate(cells):
        async with ledger(tmp_path, str(i)) as at:
            await place(at, "limit", side)
            happen(at, fact)
            _outside(at, outside)
            at.exchange.down = True  # type: ignore[attr-defined]
            await at.poll()
            await at.reboot()
            cell = (fact, outside)
            assert wrong(at) == [], cell
            assert not await _fixed(at), cell
            use(at.desk, SIZE, 90000.0)
            at.repeat()
            assert await judged(at.desk, SAME), cell
            at.exchange.down = False  # type: ignore[attr-defined]
            await at.poll()
            assert await filled(at) == happened(at), cell


# ── 남긴 행 ──


async def _alone(at: World) -> None:
    """반영했고 행을 지우기 앞이다."""
    await at.poll()


async def _unread(at: World) -> None:
    """이력을 읽지 못해 아직 반영하지 않았다."""
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()


async def _cancelled(at: World) -> None:
    """취소된 뒤 반영했고 행을 지우기 앞이다."""
    await _unread(at)
    await at.desk.stop()
    at.exchange.down = False  # type: ignore[attr-defined]
    await at.poll()


async def _long_ago(at: World) -> None:
    """취소된 뒤 늦은 체결의 창이 지나도록 서버가 꺼져 있었다."""
    await _cancelled(at)
    at.hands.clock.advance(3 * DAY)


async def _refunded(at: World) -> None:
    """취소된 뒤 반영하지 못한 채 봇을 지웠다."""
    await _unread(at)
    assert at.desk.manager is not None
    await within(at.desk.manager.remove_bot(BOT))
    assert at.desk.treasury.get_budget(BOT) is None


LEFT = (_alone, _unread, _cancelled, _long_ago, _refunded)
KEPT = [(b, f) for b in LEFT for f in (OPEN, PART, WHOLE)]
KEPT.remove((_refunded, WHOLE))
"그때의 처지와 증권사의 사실. 다 체결된 주문은 취소되지 않아 봇을 지우지 못한다."
NOT_FOUND = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"


@pytest.mark.parametrize(("before", "fact"), KEPT)
@pytest.mark.parametrize("again", [False, True], ids=["running", "after-a-restart"])
async def test_an_order_whose_row_comes_is_never_ended_as_not_found(
    at: World, fact: str, before: Callable[[World], Awaitable[None]], again: bool
) -> None:
    """행이 온 주문은 다시 띄우거나 오래 꺼져 있었어도 찾지 못했다고 끝내지 않는다.

    환수한 봇의 것은 되살리지 않은 주문처럼 끝낸다.
    """
    await place(at, "limit", "buy")
    happen(at, fact)
    await before(at)
    rows = "SELECT order_id FROM order_submissions"
    kept = before in (_unread, _refunded)
    assert len(await at.desk.db.fetch_all(rows)) == kept
    if again:
        await at.reboot(bot=before is not _refunded)
    at.exchange.down = False  # type: ignore[attr-defined]
    at.told.clear()
    for _ in range(4):
        await at.poll()
        await at.poll()
        assert at.desk.tracker.submissions.unanswered(ACCOUNT, Stage) == []
        at.exchange.close()
        at.hands.clock.advance(DAY)
    await at.poll()
    assert at.desk.tracker.doubts(ACCOUNT) == []
    assert (NOT_FOUND in [n.title for n in at.told]) is (before is _refunded)
    assert await at.desk.db.fetch_all(rows) == []
    assert at.desk.reserved() == {}


async def test_a_row_that_could_not_be_dropped_is_dropped_by_the_next_poll(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await place(at, "limit", "buy")
    store = at.desk.tracker.submissions

    async def broken(*_: Any) -> None:
        raise OSError("disk I/O error")

    with monkeypatch.context() as patched:
        patched.setattr(store, "end", broken)
        await at.poll()
    assert await at.desk.db.fetch_all("SELECT * FROM order_submissions") != []
    assert store.unanswered(ACCOUNT, Stage) == []
    await at.poll()
    assert await at.desk.db.fetch_all("SELECT * FROM order_submissions") == []


async def test_the_row_is_kept_even_if_it_was_never_written(at: World) -> None:
    """메모리만 알던 주문도 되살릴 때 행을 적어 다시 띄운 뒤까지 모름으로 센다."""
    await place(at, "limit", "sell")
    await at.desk.db.execute("DELETE FROM order_submissions")
    at.exchange.down = True  # type: ignore[attr-defined]
    await at.poll()
    await at.reboot()
    found = at.desk.tracker.submissions.unanswered(ACCOUNT, (Stage.UNKNOWN,))
    assert [(o.order_id, o.broker_order_id) for o in found] == [
        (at.order_id, at.number)
    ]


# ── 취소의 예약 ──


@pytest.mark.parametrize("priority", [3, 0], ids=["추적의 뒤", "통보의 뒤"])
async def test_a_tracked_buy_is_freed_by_its_cancel_at_once(
    at: World, priority: int
) -> None:
    """보통의 주문은 접수의 통보가 아직 돌고 있어도 취소가 곧바로 예약을 푼다."""
    seen: list[dict[str, float]] = []

    async def cancel(event: OrderSubmittedEvent) -> None:
        await at.desk.bus.publish(
            OrderCancelledEvent(
                account_id=ACCOUNT,
                order_id=event.order_id,
                bot_id=BOT,
                strategy_id="s1",
                symbol=SYMBOL,
                side="buy",
                quantity=event.quantity,
            )
        )
        seen.append(at.desk.reserved())

    at.desk.bus.subscribe(OrderSubmittedEvent, cancel, priority=priority)
    await place(at, "limit", "buy", tracked=True)
    assert seen == [{}]


async def test_a_bot_that_is_not_listed_is_judged_by_what_is_saved(
    at: World,
) -> None:
    """목록에 없는 봇도 삭제가 저장되지 않았고 표지가 없으면 되살린다."""
    await place(at, "limit", "buy")
    at.exchange.down = True  # type: ignore[attr-defined]
    manager: Any = at.desk.manager
    bots, manager._bots = manager._bots, {}
    try:
        assert await manager.may_revive(BOT, at.order_id)
    finally:
        manager._bots = bots


# ── 이어지는 알림과 보는 자리 ──


async def _two_unknown(at: World) -> tuple[str, str]:
    """번호를 받은 주문과 답을 잃은 주문. 이어지는 알림의 때가 됐다."""
    at.repeat()
    await place(at, "limit", "buy")
    revived = at.order_id
    await lose(at, "limit", "buy", 0.0)
    at.hands.clock.advance(6 * 3600.0)
    at.told.clear()
    return revived, at.order_id


def _named(at: World) -> str:
    return "\n".join(n.message for n in at.told if n.title == TITLE)


async def test_a_revived_order_is_not_in_the_notice_of_the_poll(at: World) -> None:
    """한 폴러의 묶은 알림에는 되살리지 못한 주문만 든다."""
    revived, lost = await _two_unknown(at)
    await within(at.desk.poller._unanswered.look())
    assert await at.desk.status(revived) == "open"
    assert lost in _named(at) and revived not in _named(at)


async def test_a_revived_order_that_is_not_shown_is_told_like_an_unknown_one(
    at: World,
) -> None:
    """되살린 뒤에도 행이 보이지 않으면 되살리지 않은 주문처럼 이어서 알린다."""
    revived, _ = await _two_unknown(at)
    at.exchange.hidden = set(at.exchange.orders)
    await at.poll()
    assert revived not in _named(at)
    await at.poll()
    assert revived in _named(at)


@pytest.mark.parametrize("again", [False, True], ids=["running", "after-a-restart"])
async def test_a_revived_reservation_is_not_shown_as_untracked(
    at: World, again: bool
) -> None:
    """남긴 행이 있어도 추적 기록이 있으니 보는 자리에 싣지 않는다."""
    revived, lost = await _two_unknown(at)
    at.exchange.down = True  # type: ignore[attr-defined]

    async def shown() -> dict[str, str]:
        found = await untracked_reservations(at.desk.db, ACCOUNT)
        return {x["order_id"]: x["state"] for x in found.get(BOT, [])}

    assert await shown() == {revived: "unanswered", lost: "unanswered"}
    await at.poll()
    if again:
        await at.reboot()
    rows = await at.desk.db.fetch_all("SELECT order_id FROM order_submissions")
    assert {row["order_id"] for row in rows} == {revived, lost}
    assert at.desk.reserved().keys() == {revived, lost}
    assert await shown() == {lost: "unanswered"}
    at.exchange.down = False  # type: ignore[attr-defined]
    await at.poll()
    assert await shown() == {lost: "unanswered"}


async def test_a_revived_order_is_not_ended_by_a_refund_that_follows(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """되살린 바로 뒤에 예산이 환수됐다고 읽혀도, 찾지 못해 끝냈다고 적지 않는다."""
    await place(at, "limit", "buy")
    at.told.clear()

    async def refunded(_: str) -> bool:
        return True

    monkeypatch.setattr(at.desk.tracker, "_refunded", refunded)
    await within(at.desk.poller._unanswered.look())
    assert await at.desk.status(at.order_id) == "open"
    [row] = await at.desk.db.fetch_all("SELECT absent_at FROM order_submissions")
    assert (row["absent_at"], at.told) == (None, [])
