"""목록이 끝까지 오지 않는 동안의 동작 열을 사실대로 잠근다 (#3933).

받아들인 동작의 닫힌 목록이다. 칸마다 그동안 알림이 났는지와, 끝까지 온 다음 회에
풀리는지를 함께 본다.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any

import pytest

import ante.main as main_module
from ante.bot.exceptions import BotStateConflict
from ante.bot.providers.live import LiveOrderView
from ante.broker.exceptions import APIError
from ante.eventbus.events import NotificationEvent, OrderRejectedEvent
from tests.unit._stop_limit_rig import BOT, SYMBOL, Desk, Hands, hands, signal
from tests.unit._unfinished_rig import (
    ACCOUNT,
    CUTS,
    HISTORY,
    HOLDINGS,
    LAST_PAGE,
    LOT,
    NO_KEYS,
    NOTICE,
    RECOVERED,
    CutExchange,
    bind,
    books,
    cut_hands,
    poll_through,
    register,
    services,
)
from tests.unit.test_unfinished_lists_consumers import (
    MISMATCH,
    OTHER,
    holding,
    reconciler,
    reconciling,
)

__all__ = ["hands"]

DAY = 24 * 60 * 60.0
STALE_ORDER = "지난 날의 주문이 열린 것으로 남을 수 있습니다"


async def left_behind(
    hands: Hands, shape: str = NO_KEYS, *, side: str = "buy"
) -> tuple[Desk, CutExchange, str]:
    """어제 증권사에서 사라졌는데, 이력이 끝까지 오지 않아 열린 것으로 남은 주문."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    if side == "sell":
        await desk.hold()
        exchange.holding = None
    await desk.give(signal("limit", side=side))
    (order,) = await desk.open_orders()
    exchange.close()
    hands.clock.advance(DAY)
    exchange.cut = {HISTORY: shape}
    for number in range(3):
        assert desk.titles() == [], number
        assert await poll_through(desk) is not None
    assert desk.titles() == [NOTICE]
    assert STALE_ORDER in desk.seen[NotificationEvent][-1].message
    exchange.sent.clear()
    return desk, exchange, order.order_id


@pytest.mark.parametrize("shape", CUTS)
async def test_1_the_order_of_a_past_day_stays_open_with_its_reservation(
    hands: Hands, shape: str
) -> None:
    desk, exchange, order_id = await left_behind(hands, shape)
    assert await desk.status(order_id) == "open"
    assert list(desk.reserved()) == [order_id]
    await desk.treasury._release_expired_reservations()
    assert list(desk.reserved()) == [order_id]
    view = LiveOrderView(desk.tracker, ACCOUNT)
    assert [o["order_id"] for o in view.get_open_orders(desk.bot.bot_id)] == [order_id]

    exchange.cut = {}
    assert await poll_through(desk) is None
    await desk.treasury._release_expired_reservations()
    assert await desk.status(order_id) == "expired"
    assert desk.reserved() == {}
    assert view.get_open_orders(desk.bot.bot_id) == []
    assert desk.titles() == [NOTICE, RECOVERED]


async def test_2_a_new_buy_of_the_same_symbol_is_refused(hands: Hands) -> None:
    desk, exchange, _ = await left_behind(hands)
    await desk.give(signal("limit", quantity=1.0))
    assert exchange.placed == []
    (refused,) = desk.seen[OrderRejectedEvent]
    assert "Unrecovered buy guard" in refused.reason

    exchange.cut = {}
    await poll_through(desk)
    await desk.give(signal("limit", quantity=1.0))
    assert len(exchange.placed) == 1


async def test_3_stopping_the_bot_counts_the_order_that_is_gone(hands: Hands) -> None:
    """남은 주문의 취소는 보내지 않고 실패로 센다. 살아 있는 주문의 것은 나간다."""
    desk, exchange, _ = await left_behind(hands, side="sell")
    await desk.give(signal("limit", side="sell", quantity=1.0))
    exchange.sent.clear()
    cleanup = await desk.stop()
    assert len(exchange.cancel_bodies) == 1
    assert (cleanup.cancelled, cleanup.order_failed) == (1, 1)
    live = list(exchange.orders.values())[-1]
    assert live.open is False


async def test_4_a_reconcile_takes_the_order_as_the_reason_of_a_difference(
    hands: Hands,
) -> None:
    desk, exchange, _ = await left_behind(hands, side="sell")
    exchange.positions = {SYMBOL: 6.0}
    before = await books(desk)
    scheduler = reconciling(desk)
    await scheduler.run_once()
    assert (await books(desk))["positions"] == before["positions"]

    exchange.cut = {}
    await poll_through(desk)
    await scheduler.run_once()
    (position,) = (await books(desk))["positions"]
    assert position["quantity"] == 6.0


async def test_5_the_first_reconcile_after_a_boot_puts_off_an_outside_buy(
    hands: Hands,
) -> None:
    desk, exchange = await holding(hands, LOT + 2)
    await desk.give(signal("limit", side="sell", quantity=1.0))
    exchange.hidden = set()
    exchange.cut = {HISTORY: NO_KEYS}
    made = services(desk)
    made.bot_manager = desk.manager
    assert await register(desk, made) is False
    assert desk.titles() == [NOTICE]

    await main_module._register_reconcile_scheduler_for_account(
        made, desk.account, reconciler(desk), 1800
    )
    scheduler = made.reconcile_schedulers[ACCOUNT]
    try:

        async def held() -> float:
            rows = (await books(desk))["positions"]
            return sum(row["quantity"] for row in rows)

        assert await held() == LOT
        exchange.cut = {}
        await poll_through(desk)
        await scheduler.run_once()
        assert await held() == LOT + 2
    finally:
        await scheduler.stop()


async def test_6_a_symbol_that_does_not_come_is_not_reconciled(hands: Hands) -> None:
    """받은 쪽의 미귀속 보유는 대사마다 알리고, 받지 못한 종목의 장부는 그대로다.

    7은 없다. 평가의 입력은 전과 같다(``test_unfinished_holdings_verdicts``).
    """
    desk, exchange = await holding(hands, 7.0)
    exchange.cut = {HOLDINGS: NO_KEYS}
    scheduler = reconciling(desk)
    before = await books(desk)
    for _ in range(3):
        assert await scheduler.run_once() == []
    assert await books(desk) == before
    assert desk.titles() == [MISMATCH, MISMATCH, NOTICE, MISMATCH]
    told = [e for e in desk.seen[NotificationEvent] if e.title == MISMATCH]
    assert all(OTHER in e.message and "미귀속 보유" in e.message for e in told)

    exchange.cut = {}
    assert await scheduler.run_once()


@pytest.mark.parametrize("actual", [LOT + 5, LOT - 3])
async def test_6_the_quantity_of_a_received_row_is_corrected_at_once(
    hands: Hands, actual: float
) -> None:
    """받은 행의 수량이 장부보다 많거나 적으면 첫 대사가 실제 수량으로 고친다."""
    desk, exchange = await holding(hands, actual)
    exchange.hidden = set()
    exchange.cut = {HOLDINGS: NO_KEYS}
    scheduler = reconciling(desk)

    async def held() -> float:
        rows = (await books(desk))["positions"]
        return sum(row["quantity"] for row in rows)

    for number in range(3):
        assert len(await scheduler.run_once()) == (number == 0)
        with pytest.raises(APIError):
            await desk.treasury._do_sync(desk.broker, desk.positions)
        assert await held() == actual

    exchange.cut = {}
    assert await scheduler.run_once() == []
    assert await held() == actual


@pytest.mark.parametrize("name", [HISTORY, HOLDINGS])
async def test_8_the_paper_fallback_waits_for_a_whole_poll(
    hands: Hands, name: str
) -> None:
    exchange = cut_hands(hands, is_paper=True)
    desk = await hands.boot()
    bind(desk)
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.positions = {SYMBOL: LOT}
    exchange.cut = {name: NO_KEYS}
    for _ in range(3):
        await poll_through(desk)
    assert await desk.status(order.order_id) == "open"
    assert desk.titles() == [NOTICE]
    exchange.cut = {}
    await poll_through(desk)
    assert await desk.status(order.order_id) == "filled"


async def test_9_the_commands_end_in_the_error_and_the_third_is_told(
    hands: Hands,
) -> None:
    """명령의 오류의 모양은 ``test_unfinished_lists_consumers`` 가 본다."""
    desk, exchange = await holding(hands)
    exchange.cut = {HISTORY: NO_KEYS, HOLDINGS: NO_KEYS}
    broker: Any = desk.broker
    for ask in (broker.get_positions, broker.get_order_history) * 3:
        with pytest.raises(APIError):
            await ask()
    assert desk.titles() == [NOTICE] * 2


@pytest.mark.parametrize(("shape", "pages"), [(NO_KEYS, 1), (LAST_PAGE, 100)])
async def test_10_the_polls_go_on_from_the_day_of_the_order(
    hands: Hands, shape: str, pages: int
) -> None:
    """날이 바뀐 뒤에도 폴마다 묻고, 조회의 시작은 주문의 날에 머문다."""
    desk, exchange, order_id = await left_behind(hands, shape)
    record = await desk.tracker.get(order_id)
    assert record is not None
    starts: list[str] = []
    original = exchange.get

    def get(url: str, headers: Any, params: Any = None) -> Any:
        starts.append(params["INQR_STRT_DT"])
        return original(url, headers, params)

    exchange.get = get  # type: ignore[method-assign]
    for _ in range(10):
        hands.clock.advance(60)
        assert await poll_through(desk) is not None
    assert starts == [record.submitted_date] * 10 * pages

    exchange.cut = {}
    await poll_through(desk)
    hands.clock.advance(DAY)
    await poll_through(desk)
    starts.clear()
    hands.clock.advance(2 * DAY)
    await poll_through(desk)
    assert starts == []


async def test_10_a_history_longer_than_the_limit_does_not_heal_by_itself(
    hands: Hands,
) -> None:
    """사흘 동안 한 시간마다: 시작일은 그대로, 끝은 날마다 늘고, 만료는 0이다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.cut = {HISTORY: LAST_PAGE}
    asked: list[tuple[str, str]] = []
    original = exchange.get

    def get(url: str, headers: Any, params: Any = None) -> Any:
        asked.append((params["INQR_STRT_DT"], params["INQR_END_DT"]))
        return original(url, headers, params)

    exchange.get = get  # type: ignore[method-assign]
    told: list[int] = []
    for hour in range(3 * 24 + 1):
        before = desk.titles().count(NOTICE)
        if hour == 30:
            exchange.fill(4.0)
        assert await poll_through(desk) is not None
        told += [hour] * (desk.titles().count(NOTICE) - before)
        record = await desk.tracker.get(order.order_id)
        assert record is not None
        filled = 4.0 if hour >= 30 else 0.0
        assert record.recorded_filled_qty == filled
        assert record.status == ("partially_filled" if filled else "open")
        hands.clock.advance(60 * 60)

    assert len(asked) == 73 * 100
    assert {start for start, _ in asked} == {order.submitted_date}
    ends = sorted({end for _, end in asked})
    assert ends == ["20261229", "20261230", "20261231", "20270101"]
    assert told == list(range(2, 73, 6))
    assert RECOVERED not in desk.titles()


async def test_11_deleting_the_bot_keeps_the_budget_until_the_order_ends(
    hands: Hands,
) -> None:
    desk, exchange, _ = await left_behind(hands)
    assert desk.manager is not None
    with pytest.raises(BotStateConflict):
        await desk.manager.delete_bot(BOT)
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None
    assert budget.allocated > 0
    assert exchange.cancel_bodies == []

    exchange.cut = {}
    assert await poll_through(desk) is None
    await desk.manager.delete_bot(BOT)
    budget = desk.treasury.get_budget(BOT)
    assert budget is None or budget.allocated == 0


async def test_11_suspending_the_account_cancels_only_the_live_order(
    hands: Hands,
) -> None:
    """남은 주문은 실패로 알림에 들고, 증권사에는 살아 있는 주문의 취소만 간다."""
    desk, exchange, _ = await left_behind(hands, side="sell")
    await desk.give(signal("limit", side="sell", quantity=1.0))
    live = list(exchange.orders)[-1]
    exchange.sent.clear()
    await desk.suspend()
    assert [body["ORGN_ODNO"] for body in exchange.cancel_bodies] == [live]
    told = [
        event.message
        for event in desk.seen[NotificationEvent]
        if event.title == "계좌 정지 — 주문 정리 결과"
    ]
    assert ["취소: 1건 (실패 1건)" in message for message in told] == [True]
    assert exchange.orders[live].open is False


def test_the_readers_of_open_orders_are_the_ones_listed_here() -> None:
    """남은 주문을 읽는 자리가 위의 칸(과 폴 자신)뿐이다.

    실행기의 셋째는 정지 때 열린 주문의 ID를 적는 자리다(#3957). 멈춘 봇의 남은 주문을
    다시 취소하는 작업이 그 가운데 날을 넘긴 주문을 빼는 것은 (관리자의 둘째인 종료의
    알림이 빼는 것은 ``test_leftover_orders_shutdown.py`` 의 ``past-day`` 의 칸이)
    ``test_leftover_orders_live.py`` 의 ``test_a_fill_and_an_expiry_end_it`` 이 본다.
    """
    src = Path(inspect.getfile(main_module)).parent
    found: dict[str, int] = {}
    for path in sorted(src.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(src).as_posix()
        count = len(
            re.findall(
                r"\.get_open_orders(?:_for|_for_bot_sync)?\($",
                text,
                re.MULTILINE,
            )
        ) + len(
            re.findall(r"\.get_open_orders(?:_for|_for_bot_sync)?\((?!\))[^\n]", text)
        )
        if count:
            found[name] = count
    assert found == {
        "bot/executor.py": 3,
        "bot/leftover_orders.py": 2,
        "bot/manager.py": 2,
        "bot/providers/live.py": 1,
        "broker/fill_scheduler.py": 2,
        "rule/engine.py": 1,
        "strategy/context.py": 1,
        "trade/order_tracker.py": 1,
        "trade/reconciler.py": 1,
    }
