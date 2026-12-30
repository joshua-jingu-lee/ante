"""온전하지 않은 응답이 이어지는 동안의 동작을 사실대로 잠근다 (#3939).

정상의 빈 응답이 행의 자리도 「없음」의 코드도 없이 온다면, 또는 온전한 목록이 꼭 최대
건수이면 이렇게 된다. 칸마다 알림이 났는지와 온전한 응답이 오면 풀리는지를 본다.
"""

from __future__ import annotations

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.eventbus.events import NotificationEvent, OrderRejectedEvent
from ante.strategy import Signal
from tests.unit._holdings_verdicts import RULES, _stamp
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, hands, signal
from tests.unit._unfinished_rig import (
    EMPTY_FIRST,
    FULL_PAGE,
    HISTORY,
    HOLDINGS,
    LOT,
    NO_KEYS,
    NOTICE,
    RECOVERED,
    UNKNOWN_CODE,
    UNSAID,
    CutExchange,
    bind,
    books,
    cut_hands,
    poll_through,
    register,
    sells,
    services,
)
from tests.unit.test_unfinished_lists_consumers import (
    MISMATCH,
    holding,
    reconciling,
)

__all__ = ["hands"]

DAY = 24 * 60 * 60.0
OTHER = "111119"


async def _sync(desk: Desk) -> Exception | None:
    try:
        await desk.treasury._do_sync(desk.broker, desk.positions)
    except IncompleteListError as exc:
        return exc
    return None


async def _held(desk: Desk) -> float:
    return sum(p["quantity"] for p in (await books(desk))["positions"])


# ── 자리 없는 빈 응답 ──


async def test_holdings_that_became_nothing_are_not_reconciled_without_a_slot(
    hands: Hands,
) -> None:
    """보유가 정말 0이어도 대사가 쉰다. 빈 배열이 오면 그 회에 고친다."""
    desk, exchange = await holding(hands)
    exchange.positions = {}
    exchange.slotless = {HOLDINGS: UNKNOWN_CODE}
    scheduler = reconciling(desk)
    for number in range(3):
        assert desk.titles() == [], number
        assert await scheduler.run_once() == []
    assert await _held(desk) == LOT
    assert desk.titles() == [NOTICE]
    assert f"msg_cd={UNKNOWN_CODE}" in desk.seen[NotificationEvent][-1].message

    exchange.slotless = {}
    await scheduler.run_once()
    assert await _held(desk) == 0.0
    assert RECOVERED in desk.titles()


async def _bought(hands: Hands, held: float) -> tuple[Desk, CutExchange, str]:
    """모의투자 계좌에서 산 주문. 보유에는 있고 이력은 행의 자리가 없다."""
    exchange = cut_hands(hands, is_paper=True)
    desk = await hands.boot()
    bind(desk)
    if held:
        await desk.hold(held)
        exchange.holding = None
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.positions = {SYMBOL: held + LOT}
    exchange.hidden = set(exchange.orders)
    exchange.slotless = {HISTORY: UNKNOWN_CODE}
    return desk, exchange, order.order_id


async def test_the_paper_fallback_waits_and_the_order_outlives_its_day(
    hands: Hands,
) -> None:
    """메우기와 만료가 쉬고, 날을 넘기면 같은 종목의 새 매수가 거부된다."""
    desk, exchange, order_id = await _bought(hands, 0.0)
    for number in range(3):
        assert desk.titles() == [], number
        assert type(await poll_through(desk)) is IncompleteListError
        hands.clock.advance(60)
    assert desk.titles() == [NOTICE]
    assert HOLDINGS not in exchange.asked
    assert await _held(desk) == 0.0
    hands.clock.advance(DAY)
    assert type(await poll_through(desk)) is IncompleteListError
    assert await desk.status(order_id) == "open"

    placed = len(exchange.placed)
    await desk.give(signal("limit", quantity=1.0))
    assert len(exchange.placed) == placed
    (refused,) = desk.seen[OrderRejectedEvent]
    assert "Unrecovered buy guard" in refused.reason

    exchange.hidden = set()
    exchange.fill(LOT)
    exchange.slotless = {}
    for _ in range(2):
        assert await poll_through(desk) is None
        assert await desk.status(order_id) == "filled"
        assert await _held(desk) == LOT
    await desk.give(signal("limit", quantity=1.0))
    assert len(desk.seen[OrderRejectedEvent]) == 1


async def test_a_boot_with_such_a_history_trades_and_is_told_at_once(
    hands: Hands,
) -> None:
    desk, _, _ = await _bought(hands, LOT)
    made = services(desk)
    assert await register(desk, made) is False
    assert desk.titles() == [NOTICE]
    assert await sells(desk)


# ── 꼭 최대 건수 ──


async def test_exactly_a_full_page_goes_on_until_the_count_changes(
    hands: Hands,
) -> None:
    """온전해도 이력이 꼭 최대 건수면 만료가 쉰다. 한 건만 줄어도 풀린다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.close()
    hands.clock.advance(DAY)
    exchange.cut = {HISTORY: FULL_PAGE}
    for _ in range(3):
        assert type(await poll_through(desk)) is IncompleteListError
    assert await desk.status(order.order_id) == "open"
    assert desk.titles() == [NOTICE]
    assert "행 100건, 최대 100건" in desk.seen[NotificationEvent][-1].message

    exchange.short = 1
    assert await poll_through(desk) is None
    assert await desk.status(order.order_id) == "expired"
    assert desk.titles() == [NOTICE, RECOVERED]


# ── 빈 가운데 쪽 ──


async def test_the_rows_after_an_empty_page_are_received_and_the_round_fails(
    hands: Hands,
) -> None:
    """모은 행이 온전했더라도 그 회는 오류다. 대사와 평가는 받은 행으로 고친다."""
    desk, exchange = await holding(hands, 7.0)
    exchange.hidden = set()
    exchange.prices = {SYMBOL: 800.0}
    exchange.cut = {HOLDINGS: EMPTY_FIRST}
    desk.treasury._sync_interval_seconds = 300
    scheduler = reconciling(desk)
    error = await _sync(desk)
    assert error is not None
    assert desk.treasury.get_synced_price(SYMBOL) == (800.0, None)
    (corrected,) = await scheduler.run_once()
    assert (corrected["symbol"], corrected["new_quantity"]) == (SYMBOL, 7.0)
    assert await _held(desk) == 7.0
    assert desk.titles() == [MISMATCH] * 2
    assert await scheduler.run_once() == []
    assert desk.titles() == [MISMATCH] * 2 + [NOTICE, MISMATCH]
    exchange.cut = {}
    assert await scheduler.run_once() == []
    assert await _held(desk) == 7.0


# ── 새로 산 종목의 시세 ──


@pytest.mark.parametrize("shape", ["slotless", NO_KEYS, *UNSAID])
@pytest.mark.parametrize("synced_before", [False, True])
async def test_a_symbol_bought_while_the_holdings_do_not_come(
    hands: Hands, shape: str, synced_before: bool
) -> None:
    """미실현 손실 한도를 켠 봇의 매수가 체결의 다음 동기화부터 거부된다.

    거부와 매도는 고치기 전의 소스에서 같은 응답으로 잰 것과 같다. 새로 생긴 것은 이어진
    세 번째 실패의 알림이고, 그 앞의 거부가 하나 있다.
    """
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    desk.treasury._sync_interval_seconds = 300
    if synced_before:
        assert await _sync(desk) is None
    if shape == "slotless":
        exchange.slotless = {HOLDINGS: UNKNOWN_CODE}
    else:
        exchange.cut = {HOLDINGS: shape}
        exchange.hidden = {SYMBOL}
    desk.engine.load_rules_from_config([{**RULES["unrealized"], "enabled": True}])
    assert await _sync(desk) is not None

    await desk.give(signal("limit"))
    assert len(exchange.placed) == 1
    hands.clock.advance(10)
    exchange.fill(LOT)
    await desk.poll()
    await _stamp(desk)
    if shape != "slotless":
        exchange.positions = {SYMBOL: LOT}

    async def buys(symbol: str) -> bool:
        before = len(exchange.placed)
        wanted = Signal(symbol, "buy", 1.0, order_type="limit", price=1000.0)
        await desk.give(wanted)
        return len(exchange.placed) > before

    seen: list[tuple[bool, bool, int]] = []
    "매수가 나갔는지, 매도가 나갔는지, 그때까지의 알림의 수."
    for number in range(5):
        seen.append(
            (
                await buys(f"11111{number}"),
                await sells(desk),
                desk.titles().count(NOTICE),
            )
        )
        hands.clock.advance(300)
        await desk.poll()
        assert await _sync(desk) is not None
    assert seen == [(True, True, 0), (False, True, 0), *[(False, True, 1)] * 3]
    assert {event.reason for event in desk.seen[OrderRejectedEvent]} == {
        f"holding_quote_unavailable: {SYMBOL}: no synced price"
    }

    exchange.cut, exchange.slotless = {}, {}
    exchange.positions = {SYMBOL: LOT}
    assert await _sync(desk) is None
    assert await buys(OTHER)
