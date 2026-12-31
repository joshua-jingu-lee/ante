"""되살리기의 이름 붙인 대가와 한계, 이웃과의 맞물림 (#3945 PR 5b-1).

글은 ``treasury/03`` 의 「취소/실패」와 ``broker-adapter/18`` 의 4.8절이다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.bot.exceptions import BotError
from ante.bot.executor import SAVE_DEADLINE_SECONDS
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.core import clock
from ante.eventbus.events import OrderCancelEvent
from ante.trade.order_tracker import FillDoubt
from ante.treasury import Treasury
from tests.unit._async_test_utils import until
from tests.unit._fill_verdicts import SAME, SIZE, judged, use
from tests.unit._revive_table import (
    OPEN,
    PART,
    filled,
    happen,
    ledger,
    money,
    place,
    wrong,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, SYMBOL, within
from tests.unit._unanswered_rig import DAY, World
from tests.unit.test_unanswered_books import reconcile


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    async with ledger(tmp_path, "one") as made:
        yield made


# ── 한 번 반영한 뒤의 취소 ──


async def _stop(at: World) -> None:
    await at.desk.stop()


async def _suspend(at: World) -> None:
    await at.desk.suspend()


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


CANCELS = {"정지": _stop, "계좌의 정지": _suspend, "전략의 취소": _strategy}


async def _cancelled_after_a_list(
    at: World, first: str, cancel: Callable[[World], Awaitable[None]], how: str
) -> list[tuple[Any, ...]]:
    """때마다의 돈. ``how`` 는 처음부터 추적됨, 되살림, 되살리지 않음이다."""
    if how == "되살리지 않음":
        at.keep_unrevived()
    await place(at, "limit", "buy", tracked=how == "추적됨")
    happen(at, first)
    await at.poll()
    seen = [await money(at)]
    at.exchange.fill(3.0, 995.0, at.number)
    if how != "되살리지 않음":
        assert await wrong(at) != []
    seen.append(await money(at))
    await cancel(at)
    if how != "되살리지 않음":
        assert await at.desk.status(at.order_id) == "cancelled"
    seen.append(await money(at))
    await at.poll()
    seen.append(await money(at))
    return seen


@pytest.mark.parametrize("first", [OPEN, PART])
@pytest.mark.parametrize("cancel", CANCELS)
async def test_a_cancel_after_a_list_frees_a_revived_buy_exactly_like_a_tracked_one(
    tmp_path: Path, cancel: str, first: str
) -> None:
    """이르게 풀리는 칸의 닫힌 목록의 셋째다. 되살린 쪽이 보통의 주문보다 이르지 않다.

    나머지 둘(체결의 정산, 만료의 회수)은 ``test_revived_reservations.py`` 가 잠근다.
    """
    found = {}
    for how in ("추적됨", "되살림", "되살리지 않음"):
        async with ledger(tmp_path, how) as at:
            found[how] = await _cancelled_after_a_list(at, first, CANCELS[cancel], how)
    assert found["되살림"] == found["추적됨"]
    held = [seen[1] for seen in found["되살림"]]
    assert held[0] == held[1] != []
    assert held[2:] == [[], []]
    assert found["되살리지 않음"][2][1] != []


# ── 막는 쪽의 대가 ──


async def _blocked_days(at: World) -> int:
    """오늘의 목록만 끊기는 날이 이어질 때, 취소된 주문이 매수를 막은 날의 수."""
    use(at.desk, SIZE, 90000.0)
    at.repeat()

    async def poll() -> None:
        at.exchange.cut = {clock.now(KST).strftime("%Y%m%d")}
        at.hands.clock.advance(60.0)
        await at.poll()

    await place(at, "limit", "buy")
    happen(at, PART)
    await poll()
    await at.desk.stop()
    await poll()
    days = 0
    while [d for d in at.desk.tracker.doubts(ACCOUNT) if _of(d, at)]:
        assert await judged(at.desk, SAME)
        days += 1
        assert days < 9
        at.hands.clock.advance(DAY)
        for _ in range(2):
            await poll()
    return days


def _of(doubt: Any, at: World) -> bool:
    return getattr(doubt.record, "order_id", "") == at.order_id


async def test_only_todays_cut_lists_block_a_revived_order_a_day_longer(
    tmp_path: Path,
) -> None:
    async with ledger(tmp_path, "kept") as at:
        at.keep_unrevived()
        kept = await _blocked_days(at)
        assert await filled(at) == 0.0
    async with ledger(tmp_path, "revived") as at:
        assert await _blocked_days(at) == kept + 1
        assert await filled(at) == 4.0


@pytest.mark.parametrize("how", ["되살림", "추적됨", "되살리지 않음"])
async def test_an_unseen_order_of_yesterday_does_not_hold_the_deletion(
    at: World, how: str
) -> None:
    """추적된 주문은 온전한 목록이 와야 삭제가 끝난다. 못 본 주문은 앞과 같다."""
    if how == "되살리지 않음":
        at.keep_unrevived()
    await place(at, "limit", "buy", tracked=how == "추적됨")
    at.exchange.cut = {at.sent_on}
    await at.poll()
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await at.poll()
    assert at.desk.manager is not None
    if how == "추적됨":
        with pytest.raises(BotError):
            await within(at.desk.manager.remove_bot(BOT))
        assert at.desk.treasury.get_budget(BOT) is not None
        return
    await within(at.desk.manager.remove_bot(BOT))
    assert at.desk.treasury.get_budget(BOT) is None
    if how == "되살림":
        assert await at.desk.status(at.order_id) == "expired"


# ── 알려진 한계 ──


async def test_a_revival_stuck_past_the_deadline_of_a_deletion_is_closed_next_day(
    at: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await place(at, "limit", "buy")
    tracker: Any = at.desk.tracker
    real, asked = tracker._may_revive, 0
    entered, go, refunding = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held(*order: str) -> bool:
        nonlocal asked
        asked += 1
        answer = await real(*order)
        if asked == 2:
            entered.set()
            await go.wait()
        return bool(answer)

    release = Treasury.release_budget

    async def released(self: Treasury, bot_id: str) -> float:
        refunding.set()
        return await release(self, bot_id)

    monkeypatch.setattr(tracker, "_may_revive", held)
    monkeypatch.setattr(Treasury, "release_budget", released)
    assert at.desk.manager is not None
    parked = at.desk.parked
    work = [asyncio.ensure_future(at.desk.poller._unanswered.look())]
    try:
        await within(entered.wait())
        work.append(asyncio.ensure_future(at.desk.manager.remove_bot(BOT)))

        def late() -> None:
            if parked.live(SAVE_DEADLINE_SECONDS):
                parked.fire(SAVE_DEADLINE_SECONDS)

        await until(refunding.is_set, "예산의 환수", each=late)
    finally:
        go.set()
        await within(asyncio.gather(*work, return_exceptions=True))
    assert at.desk.treasury.get_budget(BOT) is None
    assert await at.desk.status(at.order_id) == "open"
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await at.poll()
    assert await at.desk.status(at.order_id) == "expired"
    assert at.desk.tracker.doubts(ACCOUNT) == []


@pytest.mark.parametrize("past", [False, True], ids=["today", "yesterday"])
async def test_an_overlapping_poll_does_not_drop_an_order_it_did_not_ask(
    at: World, past: bool
) -> None:
    """앞의 폴이 열린 주문을 읽은 뒤 다른 폴이 되살렸다. 다음 폴이 반영한다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    if past:
        at.exchange.close()
        at.hands.clock.advance(DAY)
    desk = at.desk
    tracker: Any = desk.tracker
    other = FillReconcileScheduler(
        broker=desk.broker,
        order_tracker=tracker,
        fill_applier=desk.applier,
        account_id=ACCOUNT,
        trade_service=desk.trades,
        eventbus=desk.bus,
        sync_interval=300.0,
        treasury=desk.treasury,
    )
    real = tracker.get_open_orders

    async def read(account_id: str) -> Any:
        found = await real(account_id)
        tracker.get_open_orders = real
        await desk.poller._unanswered.look()
        return found

    tracker.get_open_orders = read
    await within(other._poll())
    assert await desk.status(at.order_id) == "open"
    assert await wrong(at) == []
    await at.poll()
    assert await wrong(at) == []
    assert await filled(at) == 4.0


async def test_an_order_is_dropped_only_by_its_own_row(at: World) -> None:
    """다른 주문의 행이 온 것으로는 모름에서 빼지 않는다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    await at.poll()
    at.desk.tracker.submissions.saw({"another"})
    assert await wrong(at) == []


# ── 보이지 않는 주문의 보류와 날짜의 근거 (#3966) ──


async def test_the_basis_of_the_date_does_not_stop_a_revival(at: World) -> None:
    """날짜의 근거가 없어 내역으로 끝내지 않는 계좌에서도 번호가 있으면 되살린다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy")
    happen(at, PART)
    await at.poll()
    assert ACCOUNT in at.desk.tracker.submissions.undated
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    assert await filled(at) == 4.0


@pytest.mark.parametrize("tracked", [False, True], ids=["revived", "tracked"])
async def test_a_revived_order_that_is_not_shown_stays_unknown(
    at: World, tracked: bool
) -> None:
    """보통의 주문은 이어서 없으면 보류하고, 되살린 주문은 보일 때까지 모름이다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy", tracked=tracked)
    happen(at, PART)
    at.exchange.hidden = {at.number}
    held = []
    for _ in range(4):
        at.hands.clock.advance(60.0)
        await at.poll()
        held.append(at.desk.tracker.known_doubt(ACCOUNT, SYMBOL))
    first, then = (None, FillDoubt.HELD) if tracked else (FillDoubt.UNANSWERED,) * 2
    assert held == [first, first, then, then]
    at.exchange.hidden = set()
    await at.poll()
    await at.poll()
    assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is None
    assert await filled(at) == 4.0


async def test_a_revived_order_of_yesterday_ends_like_an_unknown_one(
    at: World,
) -> None:
    """날짜의 근거가 없는 계좌에서 지난 날의 못 본 주문은 모름으로 남는다."""
    at.desk.broker.history_proofs = frozenset()
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    at.exchange.close()
    for _ in range(3):
        at.hands.clock.advance(DAY)
        await at.poll()
        assert at.desk.tracker.known_doubt(ACCOUNT, SYMBOL) is FillDoubt.UNANSWERED


async def test_a_row_that_first_comes_while_the_refund_ends_is_only_booked(
    at: World,
) -> None:
    """스펙의 알려진 한계다. 지출이 환수한 예산에서 빠지지 않고 끝의 알림이 없다."""
    await place(at, "limit", "buy")
    happen(at, PART)
    at.exchange.hidden = {at.number}
    await at.poll()
    at.exchange.hidden = set()
    poller: Any = at.desk.poller
    treasury, manager, ask = at.desk.treasury, at.desk.manager, poller._ask
    budget = treasury.get_budget(BOT)
    assert manager is not None and budget is not None
    before, given = treasury.unallocated, budget.available + budget.reserved

    async def asked(*day: Any, **more: Any) -> Any:
        answer = await ask(*day, **more)
        poller._ask = ask
        await within(manager.remove_bot(BOT))
        return answer

    poller._ask = asked
    at.told.clear()
    await at.poll()
    assert treasury.get_budget(BOT) is None
    assert await filled(at) == 4.0
    assert treasury.unallocated == pytest.approx(before + given)
    for _ in range(3):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.poll()
    assert [n.title for n in at.told if at.order_id in n.message] == []
    assert [n.title for n in at.told if n.title.startswith("체결 완료")] != []
    await treasury._do_sync(at.desk.broker, at.desk.positions)
    await reconcile(at)
    assert treasury.unallocated == pytest.approx(before + given)
    assert at.desk.tracker.doubts(ACCOUNT) == []
