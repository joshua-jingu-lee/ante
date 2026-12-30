"""보류된 체결의 예약과 그 끝 (#3903, 스펙 18 5.4절, V3와 V10).

예약은 만료, 취소, 봇의 정지, 계좌의 정지, 만료의 회수, 재기동으로 풀리지 않고, 뒤에
온전한 행이 오면 끝의 예산과 보유가 처음부터 온전했던 때와 같다. 봇의 삭제가 끝낸다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.bot.exceptions import BotStateConflict
from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.broker.exceptions import APIError, IncompleteListError
from ante.broker.fill_scheduler import business_date_kst
from ante.broker.unfinished_lists import uncounted
from ante.core import clock
from ante.eventbus.events import NotificationEvent, PositionMismatchEvent
from ante.trade.reconciler import PositionReconciler
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import BUY_RATE
from tests.unit._leftover_rig import listed, restored
from tests.unit._revised_rig import Revised, fresh, revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Desk,
    Hands,
    hands,
    signal,
    within,
)
from tests.unit._unfinished_rig import (
    HISTORY,
    NO_KEYS,
    NOTICE,
    RECOVERED,
    CutExchange,
    bind,
)
from tests.unit._unfit_rig import (
    DAY,
    FREED,
    HELD,
    PRICE,
    READ,
    UNREAD,
    place,
    polled,
    seen,
    unpriced,
)

__all__ = ["hands"]

RESERVED = 10_001.5
CASH = 1_000_000.0
type Act = Callable[[Revised, Hands], Awaitable[None]]


async def _nothing(at: Revised, _: Hands) -> None:
    """폴만 이어진다."""


async def _cancel(at: Revised, _: Hands) -> None:
    await at.cancel()


async def _stop(at: Revised, _: Hands) -> None:
    await at.desk.stop()


async def _suspend(at: Revised, _: Hands) -> None:
    await at.desk.suspend()


async def _expire(at: Revised, hands: Hands) -> None:
    hands.clock.advance(DAY)
    for _ in range(3):
        await at.poll()


async def _reclaim(at: Revised, hands: Hands) -> None:
    await at.cancel()
    await at.desk.treasury._release_expired_reservations()


async def _reboot(at: Revised, hands: Hands) -> None:
    at.desk = await hands.reboot()


ACTS: dict[str, Act] = {
    "폴만": _nothing,
    "취소": _cancel,
    "봇의 정지": _stop,
    "계좌의 정지": _suspend,
    "만료의 때": _expire,
    "취소와 회수": _reclaim,
    "재기동": _reboot,
}


async def _held(hands: Hands, kind: str = "limit") -> tuple[Revised, dict[str, Any]]:
    """체결 수량을 읽지 못한 4주의 체결로 보류된 매수."""
    at = await revised(hands)
    row = await place(at, kind)
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    assert [h.unfit.reason for h in at.desk.tracker.held_fills(ACCOUNT)] == [
        "체결 수량을 모른다"
    ]
    return at, row


@pytest.mark.parametrize("name", ACTS)
async def test_the_reservation_stays_until_a_whole_row(hands: Hands, name: str) -> None:
    at, row = await _held(hands)
    await ACTS[name](at, hands)
    assert at.desk.reserved() == {at.order_id: RESERVED}
    await at.poll()
    assert at.desk.reserved() == {at.order_id: RESERVED}

    row["tot_ccld_qty"] = "4"
    await at.poll()
    await at.poll()
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    await at.desk.treasury._release_expired_reservations()
    end = await seen(at)
    assert end["trades"] == [[4.0, PRICE]] and end["holding"][0] == 4.0
    paid = 4 * PRICE * (1 + BUY_RATE)
    left = {} if end["status"] in ("cancelled", "expired") else RESERVED - paid
    assert end["reserved"] == pytest.approx(left or 0.0)
    assert end["available"] == pytest.approx(CASH - paid - (left or 0.0))


@pytest.mark.parametrize("name", ["취소", "봇의 정지", "만료의 때"])
async def test_a_row_without_a_fill_frees_all_of_it(hands: Hands, name: str) -> None:
    """체결을 보지 못한 보류는 체결 0의 행이 풀고, 남은 예약은 회수가 푼다."""
    at, row = await _held(hands)
    await ACTS[name](at, hands)
    row["tot_ccld_qty"], row["tot_ccld_amt"] = "0", "0"
    await at.poll()
    await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert (await seen(at))["available"] == CASH


async def test_a_seen_fill_is_not_freed_by_an_empty_row(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "market")
    at.exchange.fill(4.0, PRICE)
    unpriced()(row)
    await at.poll()
    row["tot_ccld_qty"] = "0"
    await at.poll()
    assert len(at.desk.tracker.held_fills(ACCOUNT)) == 1
    del at.exchange.orders[row["odno"]]
    await at.poll()
    assert len(at.desk.tracker.held_fills(ACCOUNT)) == 1


async def test_days_of_a_hold_do_not_touch_the_others(
    tmp_path: Path, hands: Hands
) -> None:
    """나흘 이어진 보류에서 다른 주문의 만료와 회수와 본 조회의 기간이 그대로다."""
    ends = []
    for held in (False, True):
        async with fresh(tmp_path / f"{held}.db", hands) as at:
            row = await place(at, "limit")
            at.exchange.fill(4.0, PRICE)
            if held:
                row["tot_ccld_qty"] = ""
            await at.poll()
            desk, days = at.desk, []
            spans = _spans(desk)
            for n in range(4):
                name = f"other-{n}"
                assert await desk.treasury.reserve_for_order(BOT, name, 1_000.0)
                await desk.tracker.open(
                    order_id=name,
                    account_id=ACCOUNT,
                    bot_id=BOT,
                    strategy_id="s1",
                    broker_order_id=f"9{n}",
                    symbol=SYMBOL,
                    side="buy",
                    order_type="limit",
                    ordered_qty=1.0,
                    submitted_date=business_date_kst(clock.now(UTC)),
                )
                hands.clock.advance(DAY)
                await at.poll()
                await desk.treasury._release_expired_reservations()
                days.append(
                    (spans[0], await desk.status(name), name in desk.reserved())
                )
                assert len(spans) == 1 + held
                spans.clear()
            ends.append(days[1:])
            assert (at.order_id in desk.reserved()) is held
            assert await desk.status(at.order_id) == ("open" if held else "expired")
    assert ends[0] == ends[1] == [(2, "expired", False)] * 3


def _spans(desk: Desk) -> list[int]:
    """이력의 조회마다 첫날과 끝날의 사이의 날의 수."""
    real, spans = desk.broker.get_order_history, []

    async def noted(from_date: str, to_date: str) -> Any:
        first, last = date.fromisoformat(from_date), date.fromisoformat(to_date)
        spans.append((last - first).days)
        return await real(from_date=from_date, to_date=to_date)

    desk.broker.get_order_history = noted
    return spans


async def test_a_held_order_never_expires(hands: Hands) -> None:
    """사흘이 지나도 열린 채다. 풀린 뒤의 폴이 만료로 적는다."""
    at, row = await _held(hands)
    for _ in range(3):
        hands.clock.advance(DAY)
        await at.poll()
        assert (await at.record()).status == "open"
    row["tot_ccld_qty"], row["tot_ccld_amt"] = "0", "0"
    await at.poll()
    await at.poll()
    assert (await at.record()).status == "expired"


async def test_an_unsettled_fill_does_not_shrink_what_a_hold_keeps(
    hands: Hands,
) -> None:
    """정산을 기다리는 2주와 보류가 함께 있어도 취소와 환수가 남은 예약 전부를 둔다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(2.0, PRICE)
    await within(at.desk.poller._poll_and_apply())
    at.exchange.fill(2.0, PRICE)
    row["tot_ccld_qty"] = ""
    await within(at.desk.poller._poll_and_apply())
    assert len(await at.desk.outbox.fetch_unpublished()) == 1
    await at.cancel()
    assert at.desk.reserved() == {at.order_id: RESERVED}
    before = at.desk.treasury.unallocated
    await _delete(at.desk)
    assert at.desk.treasury.unallocated == pytest.approx(before + CASH - RESERVED)


async def test_a_failed_question_of_a_held_day_stops_nothing(hands: Hands) -> None:
    at, _ = await _held(hands)
    (other,) = await at.desk.give(signal("limit", quantity=1.0))
    hands.clock.advance(DAY)
    real = at.desk.broker.get_order_history
    days: list[str] = []

    async def half(from_date: str, to_date: str) -> Any:
        if from_date == to_date and to_date < days[0]:
            days.append(to_date)
            raise APIError("down")
        return await real(from_date=from_date, to_date=to_date)

    record = await at.record()
    days.append(str(int(record.submitted_date) + 1))
    at.desk.broker.get_order_history = half
    assert await polled(at) == ""
    assert len(days) == 2 and await at.desk.status(other) == "expired"
    assert at.desk.reserved().get(at.order_id) == RESERVED


# ── 알림 ──


async def test_the_notice_and_its_recovery(hands: Hands) -> None:
    at, row = await _held(hands)
    counts = []
    for _ in range(4):
        await at.poll()
        counts.append(at.desk.titles().count(HELD))
    assert counts == [0, 1, 1, 1]
    hands.clock.advance(6 * 60 * 60.0 - 1)
    await at.poll()
    assert at.desk.titles().count(HELD) == 1
    hands.clock.advance(1.0)
    await at.poll()
    assert at.desk.titles().count(HELD) == 2
    row["tot_ccld_qty"] = "4"
    await at.poll()
    await at.poll()
    assert at.desk.titles().count(FREED) == 1


# ── 봇의 삭제 ──


async def _delete(desk: Desk) -> None:
    assert desk.manager is not None
    await within(desk.manager.delete_bot(BOT))


@pytest.mark.parametrize("state", ["지난 날의 열린 것", "취소된 것", "예약이 풀린 것"])
async def test_a_delete_ends_the_hold(hands: Hands, state: str) -> None:
    """미할당에 그 주문의 남은 예약이 없다. 예약이 먼저 풀렸으면 뺄 것이 없다."""
    at = await revised(hands)
    row = await place(at, "limit")
    if state == "예약이 풀린 것":
        await at.cancel()
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    if state == "취소된 것":
        await at.cancel()
    elif state == "지난 날의 열린 것":
        at.exchange.close()
        hands.clock.advance(DAY)
        await at.poll()
    before = at.desk.treasury.unallocated
    kept = 0.0 if state == "예약이 풀린 것" else RESERVED
    await _delete(at.desk)
    assert at.desk.treasury.unallocated == pytest.approx(before + CASH - kept)
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    assert (await at.record()).status in ("cancelled", "expired")
    at.desk.forget()
    for _ in range(4):
        await at.poll()
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    assert [t for t in at.desk.titles() if t in (HELD, FREED)] == []

    await at.desk.shut()
    at.desk = Desk(hands.path, at.exchange)
    hands.opened.append(at.desk)
    await at.desk.open()
    await at.poll()
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    row["tot_ccld_qty"] = "4"
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]


async def test_an_open_order_of_today_still_stops_the_delete(hands: Hands) -> None:
    at, _ = await _held(hands)
    at.exchange.cancels = [TimeoutError] * 40
    with pytest.raises(Exception, match="삭제"):
        await _delete(at.desk)
    assert at.desk.reserved() == {at.order_id: RESERVED}


async def test_a_held_order_of_today_is_deleted_once_cancelled(hands: Hands) -> None:
    """오늘의 보류된 주문은 삭제의 취소가 끝나야 지워진다."""
    at, _ = await _held(hands)
    await _delete(at.desk)
    assert (await at.record()).status == "cancelled"
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    assert at.desk.treasury.get_budget(BOT) is None


async def test_an_account_without_a_bot_is_not_reconciled(hands: Hands) -> None:
    """마지막 봇을 지운 계좌는 대사가 돌지 않아 남은 보유를 알리지 않는다."""
    at, _ = await _held(hands)
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    await _delete(at.desk)
    desk = at.desk
    at.desk.forget()
    asked = AsyncMock(return_value=[{"symbol": SYMBOL, "quantity": 4.0}])
    desk.broker.get_account_positions = asked
    events: list[PositionMismatchEvent] = []
    desk.bus.subscribe(PositionMismatchEvent, events.append)
    scheduler = ReconcileScheduler(
        reconciler=PositionReconciler(
            trade_service=desk.trades, eventbus=desk.bus, order_tracker=desk.tracker
        ),
        bot_manager=desk.manager,
        broker=desk.broker,
        eventbus=desk.bus,
        broker_account_id=ACCOUNT,
    )
    for _ in range(3):
        assert await scheduler.run_once() == []
    assert asked.await_count == 0 and events == [] and desk.titles() == []


# ── 삭제의 도중에 멈춘 서버 ──


async def _cut_after_the_refund(hands: Hands) -> tuple[Revised, dict[str, Any]]:
    """환수는 저장됐고 보류된 주문을 닫기 앞에서 서버가 멈춘 뒤 다시 띄운 자리."""
    at, row = await _held(hands)
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()

    async def dead(*_: Any) -> None:
        raise RuntimeError("멈춤")

    at.desk.tracker.close_held = dead  # type: ignore[method-assign]
    with pytest.raises(BotStateConflict):
        await _delete(at.desk)
    assert at.desk.treasury.get_budget(BOT) is None
    assert at.desk.tracker.held_fills(ACCOUNT) != []
    await at.desk.shut()
    at.desk = await restored(hands)
    return at, row


async def test_a_stop_in_the_middle_of_a_delete_holds_nothing_again(
    hands: Hands,
) -> None:
    """다시 띄운 첫 폴이 같은 행을 보아도 보류를 걸지 않고, 삭제는 스스로 이어진다."""
    at, _ = await _cut_after_the_refund(hands)
    money = at.desk.treasury.unallocated
    await at.poll()
    held = at.desk.tracker.held_fills(ACCOUNT)
    assert held == []
    assert (await at.record()).status == "expired"
    await listed(at.desk)
    manager = at.desk.manager
    assert manager is not None
    await until(lambda: BOT not in manager._bots, "이어진 삭제의 끝")
    assert at.desk.treasury.unallocated == money
    assert at.desk.treasury.get_budget(BOT) is None and at.desk.reserved() == {}
    for _ in range(4):
        await at.poll()
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    assert HELD not in at.desk.titles()


async def test_a_failed_close_is_finished_by_the_second_delete(hands: Hands) -> None:
    """환수 뒤의 저장이 실패하면 삭제가 멈추고, 다시 지우면 끝난다."""
    at, _ = await _held(hands)
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    db: Any = at.desk.db
    await db.execute(
        "CREATE TRIGGER full BEFORE UPDATE ON order_tracker"
        " BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    with pytest.raises(BotStateConflict):
        await _delete(at.desk)
    money = at.desk.treasury.unallocated
    await db.execute("DROP TRIGGER full")
    await _delete(at.desk)
    assert at.desk.treasury.unallocated == money
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    assert (await at.record()).status == "expired"


@pytest.mark.parametrize(
    ("owned", "written", "reason"),
    [(0.0, 0.0, "미귀속 보유"), (3.0, 7.0, "외부 매수")],
)
async def test_where_the_holding_of_a_deleted_bot_goes(
    hands: Hands, owned: float, written: float, reason: str
) -> None:
    """보류된 매수가 실제로 4주 체결된 것이었을 때의 대사.

    남은 봇이 그 종목을 갖지 않았으면 주인 없는 보유로 알리기만 하고, 가졌으면 그 봇의
    외부 매수로 적힌다. 그래서 알림이 지우기 전에 보유를 정리하라고 적는다.
    """
    at, _ = await _held(hands)
    at.exchange.close()
    hands.clock.advance(DAY)
    for _ in range(3):
        await at.poll()
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == HELD]
    assert "앱에서 이 보유를 정리한 뒤" in told.message
    await _delete(at.desk)
    desk = at.desk
    if owned:
        await desk.trades.correct_position(
            bot_id="other",
            symbol=SYMBOL,
            quantity=owned,
            avg_price=PRICE,
            reason="t",
            account_id=ACCOUNT,
        )
    events: list[PositionMismatchEvent] = []
    desk.bus.subscribe(PositionMismatchEvent, events.append)
    await PositionReconciler(
        trade_service=desk.trades, eventbus=desk.bus, order_tracker=desk.tracker
    ).reconcile(
        bot_id="other",
        broker_positions=[
            {"symbol": SYMBOL, "quantity": owned + 4.0, "avg_price": PRICE}
        ],
        account_id=ACCOUNT,
    )
    assert [e.reason for e in events] == [reason]
    held = await desk.positions.get_current("other", SYMBOL, account_id=ACCOUNT)
    assert held["quantity"] == written


# ── 폴의 도중에 발행이 도는 차례 ──


@pytest.mark.parametrize("filled", ["4", "0"])
@pytest.mark.parametrize("side_row", [False, True])
async def test_a_publisher_running_inside_the_poll_frees_the_rest(
    hands: Hands, filled: str, side_row: bool
) -> None:
    """취소된 뒤 온전한 행이 온 폴에서 커밋마다 발행이 돌아도 끝의 돈이 같다."""
    at, row = await _held(hands)
    await at.cancel()
    await at.desk.publisher.start()
    row["tot_ccld_qty"] = filled
    if filled == "0":
        row["tot_ccld_amt"] = "0"
    if side_row:
        (other,) = await at.desk.give(signal("limit", quantity=1.0))
        at.exchange.fill(1.0, 1000.0)
    await within(at.desk.poller._poll_and_apply())
    outbox = at.desk.outbox

    async def drained() -> bool:
        return not await outbox.fetch_unpublished()

    for _ in range(200):
        if await drained():
            break
        await asyncio.sleep(0.005)
    assert await drained()
    await at.desk.treasury._release_expired_reservations()
    spent = float(filled) * PRICE + (1000.0 if side_row else 0.0)
    assert at.desk.reserved() == {}
    assert at.desk.available() == pytest.approx(CASH - spent)


# ── 알림의 셈 ──


async def test_the_day_question_does_not_clear_the_count_of_the_main_one(
    hands: Hands,
) -> None:
    """본 조회가 이어서 끊기면 그 사이에 보류된 날의 조회가 온전해도 알린다."""
    hands.exchange = exchange = CutExchange()
    desk = await hands.boot()
    bind(desk)
    lists = desk.broker._unfinished_lists
    row_of = desk.broker.get_order_history
    exchange.cut = {HISTORY: NO_KEYS}
    for _ in range(3):
        with pytest.raises(IncompleteListError):
            await row_of("20261229", "20261229")
        exchange.cut = {}
        with uncounted():
            await row_of("20261228", "20261228")
        exchange.cut = {HISTORY: NO_KEYS}
        with uncounted(), pytest.raises(IncompleteListError):
            await row_of("20261228", "20261228")
    assert lists._failures["inquire-daily-ccld"] == 3
    assert desk.titles().count(NOTICE) == 1


async def test_the_nameless_fill_is_counted_apart(hands: Hands) -> None:
    """번호 없는 체결은 따로 센다. 끝까지 온 연속 조회가 그 셈을 지우지 않는다."""
    at = await revised(hands)
    bind(at.desk)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["odno"] = ""
    for n in range(3):
        assert await polled(at) == "IncompleteListError"
        assert at.desk.titles().count(NOTICE) == (n == 2)
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == NOTICE]
    assert "주문번호 없는 체결" in told.message
    assert (await at.record()).status == "open"
    row["odno"] = "0000000001"
    await at.poll()
    assert at.desk.titles().count(RECOVERED) == 1


async def test_a_failed_publish_is_told_again(hands: Hands) -> None:
    at, _ = await _held(hands)
    sends, real = [], at.desk.poller._unfit._send

    async def once(notice: NotificationEvent) -> None:
        sends.append(notice.title)
        if len(sends) == 1:
            raise RuntimeError("발행 실패")
        await real(notice)

    at.desk.poller._unfit._send = once
    for _ in range(4):
        await at.poll()
    assert sends == [HELD, HELD]
    assert at.desk.titles().count(HELD) == 1


async def test_the_parse_error_is_told_and_ends(hands: Hands) -> None:
    """세 번 이어지면 알린다. 요청의 실패는 셈을 바꾸지 않고, 읽히면 회복을 알린다."""
    at = await revised(hands)
    row = await place(at, "limit")
    row["tot_ccld_amt"] = "많음"
    real = at.desk.broker.get_order_history
    for n in range(3):
        assert await polled(at) == "JSONDecodeError"
        assert at.desk.titles().count(UNREAD) == (n == 2)
        at.desk.broker.get_order_history = AsyncMock(side_effect=APIError("down"))
        assert await polled(at) == "APIError"
        at.desk.broker.get_order_history = real
    row["tot_ccld_amt"] = "0"
    await at.poll()
    assert at.desk.titles().count(READ) == 1
