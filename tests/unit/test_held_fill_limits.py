"""보류의 알려진 한계의 짝 테스트 (#3903, 스펙 18 5.4절). 칸마다 이름을 적는다."""

from __future__ import annotations

from datetime import UTC

from ante.broker.fill_scheduler import business_date_kst
from ante.core import clock
from ante.eventbus.events import NotificationEvent
from ante.trade.reconciler import PositionReconciler
from tests.unit._revised_rig import revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Hands,
    Placed,
    hands,
    signal,
)
from tests.unit._unfit_rig import (
    DAY,
    ORDERED,
    PRICE,
    TOLD,
    place,
    polled,
    seen,
    unpriced,
)

__all__ = ["hands"]


async def test_a_true_price_after_the_order_price_changes_nothing(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    unpriced()(row)
    await at.poll()
    assert at.desk.titles().count(TOLD) == 1
    row["tot_ccld_amt"] = "3980"
    await at.poll()
    cell = await seen(at)
    assert cell["trades"] == [[4.0, ORDERED]] and cell["holding"] == [4.0, ORDERED]
    assert at.desk.titles().count(TOLD) == 1


async def test_a_held_sell_leaves_the_holding_to_be_sold_again(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit", "sell")
    at.exchange.fill(10.0, PRICE)
    row["pdno"] = "000660"
    await at.poll()
    assert (await seen(at))["holding"][0] == 10.0
    loss = await at.desk.db.fetch_one("SELECT SUM(realized_pnl) AS pnl FROM positions")
    assert loss == {"pnl": 0.0}
    assert [o.side for o in await at.desk.open_orders()] == ["sell"]
    at.exchange.holding = 0.0
    before = len(at.exchange.placed)
    await at.desk.give(signal("limit", side="sell"))
    assert len(at.exchange.placed) == before + 1


async def test_the_reconciler_before_the_whole_row_leaves_it(hands: Hands) -> None:
    """취소된 주문의 보류된 체결도 대사가 적지 않아 한 번만 든다(#3958)."""
    at = await revised(hands)
    row = await place(at, "limit")
    await at.cancel()
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    desk = at.desk
    reconciler = PositionReconciler(
        trade_service=desk.trades, eventbus=desk.bus, order_tracker=desk.tracker
    )
    await desk.trades.correct_position(
        bot_id=BOT,
        symbol=SYMBOL,
        quantity=1.0,
        avg_price=PRICE,
        reason="t",
        account_id=ACCOUNT,
    )
    broker = [{"symbol": SYMBOL, "quantity": 5.0, "avg_price": PRICE}]
    assert await reconciler.reconcile(BOT, broker, account_id=ACCOUNT) == []
    assert (await seen(at))["holding"][0] == 1.0
    row["tot_ccld_qty"] = "4"
    await at.poll()
    assert (await seen(at))["holding"][0] == 5.0
    await reconciler.reconcile(BOT, broker, account_id=ACCOUNT)
    assert (await seen(at))["holding"][0] == 5.0


async def test_a_reboot_after_the_row_is_gone_expires_the_order(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    hands.clock.advance(DAY)
    await at.poll()
    assert (await at.record()).status == "open"
    del at.exchange.orders[row["odno"]]
    at.desk = await hands.reboot()
    await at.poll()
    await at.desk.treasury._release_expired_reservations()
    assert (await at.record()).status == "expired" and at.desk.reserved() == {}


async def test_a_reboot_after_the_watch_window_asks_no_more(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit")
    await at.cancel()
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    hands.clock.advance(3 * DAY)
    at.desk = await hands.reboot()
    row["tot_ccld_qty"] = "4"
    asked = at.exchange.queries
    await at.poll()
    assert at.exchange.queries == asked
    assert (await seen(at))["trades"] == []


async def test_a_broken_row_rests_the_whole_account(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit")
    first = at.order_id
    await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = "넷"
    hands.clock.advance(DAY)
    assert await polled(at) == "JSONDecodeError"
    assert (await seen(at))["trades"] == []
    assert await at.desk.status(first) == "open"


async def test_a_whole_row_is_applied_beside_an_unfit_one(hands: Hands) -> None:
    """한 주문에 온전한 행과 아닌 행이 함께 오면 온전한 행을 반영하고 보류도 건다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    blank = {**row, "tot_ccld_qty": ""}
    at.exchange.orders["둘째"] = Placed(blank, 0.0, False)
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    assert len(at.desk.tracker.held_fills(ACCOUNT)) == 1
    at.exchange.fill(6.0, PRICE, odno=row["odno"])
    await at.poll()
    assert (await at.record()).status == "filled"
    assert at.desk.tracker.held_fills(ACCOUNT) == [] and at.desk.reserved() == {}


async def test_a_hold_of_today_is_asked_alone_when_many_days_were(
    hands: Hands,
) -> None:
    """어제의 주문의 감시로 본 조회가 이틀이면 오늘의 보류도 다음 폴에 하루로 묻는다."""
    at = await revised(hands)
    old = await place(at, "limit")
    hands.clock.advance(DAY)
    today = business_date_kst(clock.now(UTC))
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
    row = {**old, "odno": "0000000055", "ord_dt": "", "tot_ccld_qty": "4"}
    at.exchange.orders["55"] = Placed({**row, "tot_ccld_amt": "3980"}, 0.0, False)
    at.order_id = "today"
    await at.poll()
    assert (await seen(at))["trades"] == []
    [held] = at.desk.tracker.held_fills(ACCOUNT)
    assert (held.unfit.date, held.unfit.reason) == (today, "날짜를 모른다")
    await at.poll()
    assert (await seen(at))["trades"] == [[4.0, PRICE]]
    assert at.desk.titles().count(TOLD) == 1


async def test_an_order_is_told_once_with_all_the_reasons(hands: Hands) -> None:
    at = await revised(hands)
    row = await place(at, "limit")
    row["pdno"], row["ord_qty"] = "", ""
    for quantity in (2.0, 3.0):
        at.exchange.fill(quantity, PRICE)
        await at.poll()
    assert (await at.record()).recorded_filled_qty == 5.0
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == TOLD]
    assert "종목을 모른다, 주문 수량을 모른다" in told.message
    assert "1234567801" not in told.message
