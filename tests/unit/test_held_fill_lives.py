"""보류의 수명: 걸고 푸는 자리의 전수 표와 그 칸 (#3903, 스펙 18 5.4절).

표는 ``contracts/test_fill_report_sites.py`` 의 ``LIVES`` 에 있다.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.bot.exceptions import BotStateConflict
from ante.broker.exceptions import IncompleteListError
from ante.broker.fill_scheduler import business_date_kst
from ante.core import clock
from ante.eventbus.events import NotificationEvent
from tests.unit._budget_overlap_rig import BUY_RATE
from tests.unit._revised_rig import Revised, fresh, revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Desk,
    Hands,
    Placed,
    hands,
    signal,
    within,
)
from tests.unit._unfinished_rig import NOTICE, bind
from tests.unit._unfit_rig import (
    DAY,
    FREED,
    HELD,
    PRICE,
    READ,
    TOLD,
    UNREAD,
    place,
    polled,
    put,
    seen,
    shift,
    unpriced,
)

__all__ = ["hands"]

RESERVED, CASH = 10_001.5, 1_000_000.0


def reasons(at: Revised) -> list[str]:
    return [h.unfit.reason for h in at.desk.tracker.held_fills(ACCOUNT)]


async def _unread(hands: Hands) -> tuple[Revised, dict[str, Any]]:
    """체결 수량을 읽지 못한 4주의 체결로 보류된 매수."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    assert reasons(at) == ["체결 수량을 모른다"]
    return at, row


async def _delete(at: Revised) -> None:
    assert at.desk.manager is not None
    await within(at.desk.manager.delete_bot(BOT))


# ── 날짜 없는 행 ──


async def test_a_dayless_row_is_answered_once(hands: Hands) -> None:
    """하루의 조회가 정한 답을 다음 본 조회가 뒤집지 않는다. 다음 폴에 만료된다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["ord_dt"] = ""
    await at.poll()
    at.exchange.close()
    hands.clock.advance(DAY)
    seen_states = []
    for _ in range(6):
        await at.poll()
        seen_states.append(((await at.record()).status, len(reasons(at))))
    assert seen_states[0] == ("partially_filled", 1)
    assert seen_states[2:] == [("expired", 0)] * 4
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.reserved() == {}
    assert at.desk.titles().count(HELD) == 0


async def test_a_dayless_row_with_a_new_fill_is_asked_again(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["ord_dt"] = ""
    hands.clock.advance(DAY)
    await at.poll()
    await within(at.desk.poller._poll_and_apply())
    assert (await at.record()).recorded_filled_qty == 4.0
    at.exchange.fill(2.0, PRICE)
    await within(at.desk.poller._poll_and_apply())
    assert reasons(at) == ["날짜를 모른다"]
    await at.poll()
    assert (await at.record()).recorded_filled_qty == 6.0


async def test_a_dayless_row_that_cannot_be_read_is_told(hands: Hands) -> None:
    """하루를 물어도 정해지지 않으면 보류가 이어지고 세 번째 폴에 알린다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row.update(ord_dt="", tot_ccld_qty="")
    hands.clock.advance(DAY)
    counts = []
    for _ in range(3):
        await at.poll()
        counts.append(at.desk.titles().count(HELD))
    assert counts == [0, 0, 1]


@pytest.mark.parametrize("polls", [1, 2, 3])
async def test_a_delete_ends_at_every_poll_of_a_dayless_row(
    hands: Hands, polls: int
) -> None:
    """걸린 폴, 풀린 폴, 만료된 폴의 어느 뒤에도 삭제가 된다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["ord_dt"] = ""
    await at.poll()
    at.exchange.close()
    hands.clock.advance(DAY)
    for _ in range(polls):
        await at.poll()
    await _delete(at)
    assert (await at.record()).status == "expired" and reasons(at) == []


# ── 반영의 커밋 ──


async def test_a_failed_fill_keeps_the_hold(hands: Hands) -> None:
    """감시의 창을 지난 취소된 주문의 반영이 한 번 실패해도 보류가 남아 다시 묻는다."""
    at, row = await _unread(hands)
    await at.cancel()
    for _ in range(3):
        hands.clock.advance(DAY)
        await at.poll()
    row["tot_ccld_qty"] = "4"
    applier: Any = at.desk.applier
    real, applier._apply_locked = (
        applier._apply_locked,
        AsyncMock(side_effect=RuntimeError("db")),
    )
    await at.poll()
    applier._apply_locked = real
    assert reasons(at) == ["체결 수량을 모른다"]
    assert at.desk.reserved() == {at.order_id: RESERVED}
    assert FREED not in at.desk.titles()
    await at.poll()
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    assert reasons(at) == [] and at.desk.titles().count(FREED) == 1


async def test_the_mismatch_of_the_applier_holds(hands: Hands) -> None:
    """분류와 반영의 사이에 주문이 달라졌으면 반영의 견줌이 건다."""
    at = await revised(hands)
    await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    db, real = at.desk.db, at.desk.applier.apply_cumulative

    async def after_a_change(**given: Any) -> float:
        await db.execute("UPDATE order_tracker SET side = 'sell'")
        return await real(**given)

    at.desk.applier.apply_cumulative = after_a_change  # type: ignore[method-assign]
    await at.poll()
    assert reasons(at) == ["방향이 주문과 다르다"]
    assert (await at.record()).recorded_filled_qty == 0.0


# ── 재기동 ──


@pytest.mark.parametrize("polls", [0, 1])
async def test_a_cancelled_hold_keeps_the_reservation_over_a_reboot(
    hands: Hands, polls: int
) -> None:
    """기동의 회수는 따라잡기의 앞이다. 이력을 아직 보지 않은 취소의 예약은 둔다."""
    at, row = await _unread(hands)
    await at.cancel()
    at.desk = await hands.reboot()
    assert at.desk.reserved() == {at.order_id: RESERVED}
    for _ in range(polls):
        await at.poll()
        assert reasons(at) == ["체결 수량을 모른다"]
    await at.desk.treasury._release_expired_reservations()
    await at.desk.stop()
    assert at.desk.reserved() == {at.order_id: RESERVED}
    row["tot_ccld_qty"] = "4"
    await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.available() == pytest.approx(CASH - 4 * PRICE)


async def _expired(at: Revised, hands: Hands, kind: str) -> dict[str, Any]:
    """만료된 뒤에 온 4주의 체결."""
    row = await place(at, kind)
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    assert (await at.record()).status == "expired"
    at.exchange.fill(4.0, PRICE)
    return row


async def test_an_expired_hold_keeps_the_reservation_over_a_reboot(
    tmp_path: Path, hands: Hands
) -> None:
    """만료된 주문의 예약도 이력을 볼 때까지 둔다. 그 뒤의 답이 끝을 정한다."""
    cells = {
        "수량": put(tot_ccld_qty=""),
        "종목": put(pdno="000660"),
        "체결가": unpriced(),
    }
    for kind in ("market", "limit", "stop_limit"):
        for name, change in cells.items():
            async with fresh(tmp_path / f"{kind}-{name}.db", hands) as at:
                row = await _expired(at, hands, kind)
                change(row)
                await at.poll()
                on_order = name == "체결가" and kind != "market"
                kept = {} if on_order else {at.order_id: RESERVED}
                before = at.desk.available()
                await at.desk.shut()
                desk = Desk(tmp_path / f"{kind}-{name}.db", at.exchange)
                await desk.open(fund=False)
                at.desk = desk
                try:
                    for _ in range(2):
                        await desk.treasury._release_expired_reservations()
                        await at.poll()
                    await desk.treasury._release_expired_reservations()
                    assert (desk.reserved() == kept) is True, (kind, name)
                    assert desk.available() <= before + 1e-6 or on_order
                    row.update(tot_ccld_qty="4", tot_ccld_amt="3980", pdno=SYMBOL)
                    await at.poll()
                    await desk.treasury._release_expired_reservations()
                    assert desk.reserved() == {}, (kind, name)
                    if not on_order:
                        assert desk.available() == pytest.approx(CASH - 4 * PRICE)
                finally:
                    await within(desk.close())


# ── 다시 띄운 뒤 온전한 폴이 없다 ──


async def _blind(hands: Hands) -> tuple[Revised, dict[str, Any], Any]:
    """취소된 보류를 두고 다시 띄운 뒤, 감시의 창이 지나도록 이력의 요청이 실패한다."""
    at, row = await _unread(hands)
    await at.cancel()
    at.desk = await hands.reboot()
    real = at.desk.broker.get_order_history
    at.desk.broker.get_order_history = AsyncMock(side_effect=RuntimeError("down"))
    for _ in range(3):
        await polled(at)
        await at.desk.treasury._release_expired_reservations()
        hands.clock.advance(DAY)
    assert at.desk.reserved() == {at.order_id: RESERVED}
    return at, row, real


async def test_a_day_never_seen_is_asked_until_it_is_answered(hands: Hands) -> None:
    """창이 지나도 보지 않은 날을 본 것으로 치지 않고, 이어지면 알린다."""
    at, row, real = await _blind(hands)
    for _ in range(3):
        await polled(at)
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.reserved() == {at.order_id: RESERVED}
    assert at.desk.titles() == [UNREAD]
    at.desk.broker.get_order_history = real
    row["tot_ccld_qty"] = "4"
    await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert reasons(at) == [] and at.desk.reserved() == {}
    assert at.desk.available() == pytest.approx(CASH - 4 * PRICE)


@pytest.mark.parametrize("gone", [False, True])
async def test_a_day_seen_without_a_fill_ends_the_hold(
    hands: Hands, gone: bool
) -> None:
    """그 날의 온전한 답에 체결이 없으면(행이 없어도) 풀리고 더 묻지 않는다."""
    at, row, real = await _blind(hands)
    at.desk.broker.get_order_history = real
    row.update(tot_ccld_qty="0", tot_ccld_amt="0")
    if gone:
        del at.exchange.orders[row["odno"]]
    await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert reasons(at) == [] and at.desk.available() == CASH
    asked = at.exchange.queries
    await at.poll()
    assert at.exchange.queries == asked


async def test_a_cut_answer_does_not_end_the_day(hands: Hands) -> None:
    """끝까지 오지 않은 목록은 그 날을 본 것이 아니다."""
    at, _, _ = await _blind(hands)
    cut = IncompleteListError("cut", query="inquire-daily-ccld", received=[])
    at.desk.broker.get_order_history = AsyncMock(side_effect=cut)
    for _ in range(2):
        await polled(at)
    assert reasons(at) == ["그 날의 내역을 끝까지 보지 못했다"]
    assert at.desk.reserved() == {at.order_id: RESERVED}


async def test_a_day_seen_unfit_is_held_by_its_number(hands: Hands) -> None:
    at, _, real = await _blind(hands)
    at.desk.broker.get_order_history = real
    await at.poll()
    assert reasons(at) == ["체결 수량을 모른다"]
    assert at.desk.reserved() == {at.order_id: RESERVED}


async def test_a_delete_ends_a_day_never_seen(hands: Hands) -> None:
    at, _, _ = await _blind(hands)
    await polled(at)
    assert reasons(at) == ["그 날의 내역을 끝까지 보지 못했다"]
    await _delete(at)
    assert reasons(at) == [] and at.desk.reserved() == {}


async def test_a_day_past_the_watch_is_asked_after_a_reboot(hands: Hands) -> None:
    """감시의 창은 지났고 끝난 지 이틀이 안 된 주문은 첫 폴이 그 날을 묻는다."""
    at, row = await _unread(hands)
    await at.cancel()
    hands.clock.advance(2 * DAY)
    at.desk = await hands.reboot()
    row["tot_ccld_qty"] = "4"
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    assert reasons(at) == []


async def test_a_reboot_two_days_after_the_end_frees_the_reservation(
    hands: Hands,
) -> None:
    """알려진 한계: 끝난 지 이틀이 지난 뒤 다시 띄우면 기동의 회수가 예약을 푼다."""
    at, _ = await _unread(hands)
    await at.cancel()
    hands.clock.advance(3 * DAY)
    assert at.desk.reserved() == {at.order_id: RESERVED}
    at.desk = await hands.reboot()
    assert at.desk.reserved() == {}


async def test_a_look_at_one_account_keeps_the_others(hands: Hands) -> None:
    at, _ = await _unread(hands)
    await at.cancel()
    at.desk = await hands.reboot()
    tracker = at.desk.tracker
    tracker.looked("other", {})
    assert at.order_id in await tracker.awaiting_settlement()
    tracker.looked(ACCOUNT, {})
    assert at.order_id not in await tracker.awaiting_settlement()


# ── 앱에서 정정한 새 번호 ──


BLANKS = {
    "종목 빔": put(pdno=""),
    "종목의 0이 빠짐": lambda row: row.update(pdno=row["pdno"].lstrip("0")),
    "방향 빔": put(sll_buy_dvsn_cd=""),
    "방향의 코드를 모름": put(sll_buy_dvsn_cd="09"),
    "주문 수량 빔": put(ord_qty=""),
    "주문가만 앎": unpriced("990"),
    "날짜 빔": put(ord_dt=""),
    "종목 다름": put(pdno="000660"),
    "체결 수량 빔": put(tot_ccld_qty=""),
}


async def test_a_number_made_in_the_app_is_never_dropped_quietly(
    tmp_path: Path, hands: Hands
) -> None:
    """반영하거나 보류한다. 날짜가 비면 여러 날의 조회에서 보류했다가 하루에 정한다."""
    quiet, cells = [], 0
    for side in ("buy", "sell"):
        for days in (0, 1):
            for name, change in BLANKS.items():
                async with fresh(tmp_path / f"{cells}.db", hands) as at:
                    cells += 1
                    await place(at, "limit", side)
                    number = at.exchange.revise(list(at.exchange.orders)[-1])
                    assert number is not None
                    at.exchange.fill(4.0, 990.0, odno=number)
                    change(at.exchange.orders[number].row)
                    hands.clock.advance(days * DAY)
                    for _ in range(3):
                        assert await polled(at) == ""
                    filled = (await at.record()).recorded_filled_qty == 4.0
                    held = name in ("종목 다름", "체결 수량 빔")
                    if held is filled or bool(reasons(at)) is not held:
                        quiet.append((side, days, name, filled, reasons(at)))
    assert cells == 2 * 2 * len(BLANKS)
    assert quiet == []


async def test_a_dayless_new_number_of_today_beside_an_older_day(hands: Hands) -> None:
    """어제의 주문의 감시로 이틀을 물은 폴에서 오늘의 새 번호의 날짜가 비었다."""
    at = await revised(hands)
    await place(at, "limit")
    hands.clock.advance(DAY)
    at.exchange.close()
    await at.poll()
    today = business_date_kst(clock.now(UTC))
    old = next(iter(at.exchange.orders.values())).row
    await at.desk.tracker.open(
        order_id="today",
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id="0000000055",
        symbol=SYMBOL,
        side="buy",
        order_type="limit",
        ordered_qty=10.0,
        submitted_date=today,
    )
    new = {**old, "odno": "0000000056", "orgn_odno": "0000000055", "ord_dt": ""}
    new.update(tot_ccld_qty="4", tot_ccld_amt="3980")
    at.exchange.orders["56"] = Placed(new, 0.0, False)
    at.order_id = "today"
    await at.poll()
    assert reasons(at) == ["날짜를 모른다"]
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]


async def test_a_blank_original_beside_a_whole_row_loses_nothing(hands: Hands) -> None:
    """온전한 행의 원주문번호를 뒤에 온 온전하지 않은 행의 빈 칸이 지우지 않는다."""
    at = await revised(hands)
    await place(at, "limit")
    number = at.exchange.revise(list(at.exchange.orders)[-1])
    assert number is not None
    at.exchange.fill(4.0, PRICE, odno=number)
    twin = {**at.exchange.orders[number].row, "tot_ccld_qty": "", "orgn_odno": ""}
    at.exchange.orders["둘째"] = Placed(twin, 0.0, False)
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    assert reasons(at) == ["체결 수량을 모른다"]


@pytest.mark.parametrize(("filled", "held"), [("10", 0), ("11", 1), ("15", 1)])
async def test_a_revised_order_never_passes_its_quantity(
    hands: Hands, filled: str, held: int
) -> None:
    """번호가 여럿이어도 한 번호의 누적이 낸 수량을 넘으면 보류한다."""
    at = await revised(hands)
    await at.submit()
    await at.modify()
    row = list(at.exchange.orders.values())[-1].row
    row.update(tot_ccld_qty=filled, tot_ccld_amt=str(int(filled) * 990))
    await at.poll()
    assert len(reasons(at)) == held
    assert (await at.record()).recorded_filled_qty == (0.0 if held else 10.0)


async def test_the_symbol_of_a_later_day_is_compared_as_it_was_sent(
    hands: Hands,
) -> None:
    at = await revised(hands)
    row = await place(at, "limit", symbol=SYMBOL.lstrip("0"))
    at.exchange.fill(4.0, PRICE)
    hands.clock.advance(DAY)
    shift(row, 1)
    await at.poll()
    assert reasons(at) == ["번호의 날짜와 다른 날의 행이다"]


# ── 번호 없는 체결 ──


async def test_a_delete_ends_the_orders_of_a_nameless_day(hands: Hands) -> None:
    """만료는 멈춘 채이고, 봇의 삭제가 그 주문을 보류와 같은 꼴로 닫는다."""
    at = await revised(hands)
    bind(at.desk)
    row = await place(at, "limit")
    nameless = {**row, "odno": "", "tot_ccld_qty": "4", "tot_ccld_amt": "4000"}
    at.exchange.orders["없음"] = Placed(nameless, 0.0, False)
    assert await polled(at) == "IncompleteListError"
    with pytest.raises(BotStateConflict):
        at.exchange.cancels = [TimeoutError] * 40
        await _delete(at)
    at.exchange.cancels = []
    at.exchange.close()
    for _ in range(3):
        hands.clock.advance(DAY)
        assert await polled(at) == "IncompleteListError"
    assert (await at.record()).status == "open" and reasons(at) == []
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == NOTICE][:1]
    for text in ("만료가 멈췄습니다", "증권사 앱에서", "ante bot remove"):
        assert text in told.message
    before = at.desk.treasury.unallocated
    await _delete(at)
    assert (await at.record()).status == "expired"
    assert at.desk.treasury.unallocated == pytest.approx(before + CASH - RESERVED)


# ── 알림의 끝 ──


async def test_a_day_that_never_parses_is_asked_and_told_past_the_watch(
    hands: Hands,
) -> None:
    """읽지 못한 채 감시의 창을 지난 날은 따로 묻고, 읽을 때까지 알림이 이어진다."""
    at = await revised(hands)
    row = await place(at, "limit")
    row["tot_ccld_amt"] = "많음"
    for _ in range(3):
        await polled(at)
    assert at.desk.titles().count(UNREAD) == 1
    await at.cancel()
    for _ in range(3):
        hands.clock.advance(DAY)
        await polled(at)
    told, asked = at.desk.titles().count(UNREAD), at.exchange.queries
    for _ in range(4):
        hands.clock.advance(7 * 60 * 60.0)
        assert await polled(at) == ""
    assert at.exchange.queries == asked + 4
    assert at.desk.titles().count(UNREAD) > told
    row["tot_ccld_amt"] = "0"
    await at.poll()
    assert at.desk.titles()[-1] == READ
    asked = at.exchange.queries
    await at.poll()
    assert at.exchange.queries == asked


async def test_the_stop_of_the_poller_does_not_wait_for_a_notice(hands: Hands) -> None:
    """폴의 도중에 멈추면 알릴 것이 있어도 알림의 발행을 기다리지 않는다."""
    at, _ = await _unread(hands)
    poller = at.desk.poller
    poller._unfit._send = AsyncMock(side_effect=RuntimeError("발행 실패"))
    await at.poll()
    await at.poll()
    sent = AsyncMock()
    poller._unfit._send = sent
    inside, gate = asyncio.Event(), asyncio.Event()

    async def stuck(**_: Any) -> Any:
        inside.set()
        await gate.wait()

    at.desk.broker.get_order_history = stuck
    poller._poll_interval = 0.0
    await poller.start()
    await within(inside.wait())
    await within(poller.stop())
    assert sent.await_count == 0
    assert TOLD not in at.desk.titles()


async def test_a_second_order_is_not_touched(hands: Hands) -> None:
    """보류는 그 주문 하나다. 같은 봇의 다른 주문은 그대로 취소되고 예약이 풀린다."""
    at, _ = await _unread(hands)
    (other,) = await at.desk.give(signal("limit", quantity=1.0))
    await at.cancel(other)
    assert set(at.desk.reserved()) == {at.order_id}


async def _backfilling(at: Revised, average: float) -> None:
    broker = at.desk.broker
    broker.is_paper = True
    broker.get_positions = AsyncMock(
        return_value=[{"symbol": SYMBOL, "quantity": 10.0, "avg_price": average}]
    )


async def test_a_backfill_without_an_average_is_held(hands: Hands) -> None:
    """모의투자의 메우기가 평균가를 모르면 보류하고, 재기동의 첫 폴이 다시 건다."""
    at = await revised(hands)
    row = await place(at, "limit")
    await _backfilling(at, 0.0)
    await at.poll()
    assert reasons(at) == ["잔고의 평균가를 모른다"]
    at.desk = await hands.reboot()
    await _backfilling(at, 0.0)
    await at.poll()
    assert reasons(at) == ["잔고의 평균가를 모른다"]
    await _backfilling(at, PRICE)
    await at.poll()
    assert reasons(at) == ["잔고의 평균가를 모른다"]
    row.update(tot_ccld_qty="10", tot_ccld_amt="9950")
    await at.poll()
    assert reasons(at) == [] and (await at.record()).status == "filled"


async def test_a_hold_is_made_again_by_the_first_poll(hands: Hands) -> None:
    at, _ = await _unread(hands)
    at.desk = await hands.reboot()
    assert reasons(at) == []
    await at.poll()
    assert reasons(at) == ["체결 수량을 모른다"]


async def test_a_held_row_that_fails_to_be_read_makes_nothing(hands: Hands) -> None:
    """이력의 요청이 실패한 폴은 보류를 걸지도 풀지도 않는다."""
    at, _ = await _unread(hands)
    real = at.desk.broker.get_order_history
    at.desk.broker.get_order_history = AsyncMock(side_effect=RuntimeError("down"))
    assert await polled(at) == "RuntimeError"
    assert reasons(at) == ["체결 수량을 모른다"]
    at.desk.broker.get_order_history = real


async def test_a_row_that_disappears_frees_nothing(hands: Hands) -> None:
    """체결을 본 적이 없는 보류도 행이 사라진 것으로는 풀리지 않는다."""
    at, row = await _unread(hands)
    del at.exchange.orders[row["odno"]]
    await at.poll()
    assert reasons(at) == ["체결 수량을 모른다"]


# ── 함께 온 행과 겹친 까닭 ──


async def test_an_empty_row_beside_an_unread_one_frees_nothing(hands: Hands) -> None:
    """체결 0의 행이 와도 같은 조회에 온전하지 않은 행이 있으면 보류와 예약이 남는다."""
    at = await revised(hands)
    row = await place(at, "limit")
    blank = {**row, "tot_ccld_qty": ""}
    at.exchange.orders["둘째"] = Placed(blank, 0.0, False)
    await at.poll()
    at.exchange.close()
    hands.clock.advance(DAY)
    for _ in range(3):
        await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert reasons(at) == ["체결 수량을 모른다"]
    assert (await at.record()).status == "open"
    assert at.desk.reserved() == {at.order_id: RESERVED}


async def test_a_fill_once_seen_is_still_seen_when_held_again(hands: Hands) -> None:
    """체결을 본 뒤 수량을 모르는 행으로 다시 걸려도 체결 0의 행이 풀지 않는다."""
    at = await revised(hands)
    row = await place(at, "market")
    at.exchange.fill(4.0, PRICE)
    kept = dict(row)
    unpriced()(row)
    await at.poll()
    row.update(kept, tot_ccld_qty="")
    await at.poll()
    row.update(tot_ccld_qty="0", tot_ccld_amt="0")
    await at.poll()
    at.exchange.close()
    hands.clock.advance(DAY)
    for _ in range(3):
        await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert len(reasons(at)) == 1
    assert at.desk.reserved() == {at.order_id: RESERVED}


async def test_a_whole_order_drops_the_hold_of_its_other_number(hands: Hands) -> None:
    """다른 번호의 행이 전량을 답하면 그 주문의 보류가 모두 끝난다."""
    at = await revised(hands)
    row = await place(at, "limit")
    number = at.exchange.revise(row["odno"])
    assert number is not None
    at.exchange.fill(2.0, PRICE, odno=number)
    at.exchange.orders[number].row["tot_ccld_qty"] = ""
    await at.poll()
    assert reasons(at) == ["체결 수량을 모른다"]
    row.update(tot_ccld_qty="10", tot_ccld_amt="9950")
    del at.exchange.orders[number]
    await at.poll()
    assert (await at.record()).status == "filled"
    assert reasons(at) == [] and at.desk.reserved() == {}


async def test_a_filled_order_is_never_held(hands: Hands) -> None:
    """전량 체결된 뒤에 온 온전하지 않은 행은 보류를 걸지 않는다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(10.0, PRICE)
    await at.poll()
    (other,) = await at.desk.give(replace(signal("limit"), symbol="000660"))
    row["tot_ccld_qty"] = ""
    for _ in range(3):
        await at.poll()
    assert await at.desk.status(other) == "open"
    assert reasons(at) == [] and HELD not in at.desk.titles()


async def test_a_delete_that_stopped_does_not_stop_the_holds(hands: Hands) -> None:
    """삭제가 저장됐어도 예산이 남아 있으면 그 봇의 주문에 보류를 건다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.cancels = [TimeoutError] * 40
    with pytest.raises(BotStateConflict):
        await _delete(at)
    assert at.desk.treasury.get_budget(BOT) is not None
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    at.exchange.close()
    hands.clock.advance(DAY)
    for _ in range(3):
        await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert reasons(at) == ["체결 수량을 모른다"]
    assert at.desk.reserved() == {at.order_id: RESERVED}


async def test_the_refund_takes_the_larger_of_the_cost_and_the_reservation(
    hands: Hands,
) -> None:
    """정산을 기다리는 시장가의 비용이 남은 예약보다 크면 환수가 그 비용을 뺀다."""
    at = await revised(hands)
    row = await place(at, "market")
    at.exchange.fill(4.0, 3000.0)
    await within(at.desk.poller._poll_and_apply())
    at.exchange.fill(1.0, PRICE)
    row["pdno"] = "000660"
    await within(at.desk.poller._poll_and_apply())
    at.exchange.close()
    hands.clock.advance(DAY)
    await within(at.desk.poller._poll_and_apply())
    assert reasons(at) == ["종목이 주문과 다르다"]
    before = at.desk.treasury.unallocated
    await _delete(at)
    freed = at.desk.treasury.unallocated - before
    assert freed == pytest.approx(CASH - 12_000.0 * (1 + BUY_RATE))


async def test_a_failed_fill_of_one_number_keeps_the_hold_of_the_other(
    hands: Hands,
) -> None:
    """한 번호가 전량이어도 그 반영이 실패하면 다른 번호의 보류가 있다."""
    at = await revised(hands)
    row = await place(at, "limit")
    await at.modify()
    number = next(reversed(at.exchange.orders))
    at.exchange.fill(10.0, PRICE, odno=number)
    row["tot_ccld_qty"] = ""
    real = at.desk.applier._apply_locked
    at.desk.applier._apply_locked = AsyncMock(side_effect=RuntimeError("저장 실패"))
    assert await polled(at) == "RuntimeError"
    assert reasons(at) == ["체결 수량을 모른다"]
    await at.cancel()
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.reserved() == {at.order_id: RESERVED}
    at.desk.applier._apply_locked = real
    await at.poll()
    assert reasons(at) == [] and (await seen(at))["trades"] == [[10.0, PRICE]]
