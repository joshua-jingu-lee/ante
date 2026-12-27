"""목록이 끝까지 오지 않는 동안의 동작 열하나를 사실대로 잠근다 (#3933).

받아들인 동작의 닫힌 목록이다. 칸마다 그동안 알림이 났는지와, 끝까지 온 다음 회에
풀리는지를 함께 본다.
"""

from __future__ import annotations

import inspect
import re
from datetime import UTC
from pathlib import Path
from typing import Any

import pytest

import ante.main as main_module
from ante.bot.exceptions import BotStateConflict
from ante.bot.providers.live import LiveOrderView
from ante.broker.exceptions import APIError
from ante.core import clock
from ante.core.price import SYNCED_PRICE_MISSING, SYNCED_PRICE_STALE
from ante.eventbus.events import NotificationEvent, OrderRejectedEvent
from ante.strategy import Signal
from tests.unit._stop_limit_rig import BOT, SYMBOL, Desk, Hands, hands, signal
from tests.unit._unfinished_rig import (
    ACCOUNT,
    HISTORY,
    HOLDINGS,
    LAST_PAGE,
    LOT,
    NO_KEYS,
    NOTICE,
    RECOVERED,
    SHAPES,
    CutExchange,
    bind,
    books,
    cut_hands,
    poll_through,
    register,
    services,
)
from tests.unit.test_unfinished_lists_consumers import holding, reconciler, reconciling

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


@pytest.mark.parametrize("shape", SHAPES)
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
        await scheduler.run_once()
        assert await held() == LOT + 2
    finally:
        await scheduler.stop()


async def test_6_and_7_holdings_that_do_not_come_stop_reconciling_and_grow_stale(
    hands: Hands,
) -> None:
    """대사는 쉬고, 두 주기가 지난 시세는 낡음으로 읽힌다. 다음 온전한 회에 풀린다."""
    desk, exchange = await holding(hands, 7.0)
    treasury = desk.treasury
    treasury._sync_interval_seconds = 300
    await treasury._do_sync(desk.broker, desk.positions)
    evaluated = treasury._external_eval_amount
    exchange.cut = {HOLDINGS: NO_KEYS}
    scheduler = reconciling(desk)
    before = await books(desk)
    for number in range(3):
        hands.clock.advance(300)
        stale = number == 2
        with pytest.raises(APIError):
            await treasury._do_sync(desk.broker, desk.positions)
        expected = (None, SYNCED_PRICE_STALE) if stale else (1000.0, None)
        assert treasury.get_synced_price(SYMBOL) == expected
        assert await scheduler.run_once() == []
    assert treasury._external_eval_amount == evaluated
    assert await books(desk) == before
    assert desk.titles() == [NOTICE]

    exchange.cut = {}
    await treasury._do_sync(desk.broker, desk.positions)
    assert treasury.get_synced_price(SYMBOL) == (1000.0, None)
    assert await scheduler.run_once()


async def _verdicts(desk: Desk, hands: Hands, waits: list[float]) -> list[str]:
    """그만큼씩 기다려 동기화하고 새 종목을 산 결과. 매도는 언제나 나가야 한다."""
    exchange: Any = desk.exchange
    seen = []
    for number, wait in enumerate(waits):
        if wait:
            hands.clock.advance(wait)
            with pytest.raises(APIError):
                await desk.treasury._do_sync(desk.broker, desk.positions)
        before = len(exchange.placed)
        await desk.give(_limit(FRESH[number]))
        if len(exchange.placed) > before:
            seen.append("bought")
        else:
            seen.append(desk.seen[OrderRejectedEvent][-1].reason)
        before = len(exchange.placed)
        await desk.give(_limit(SYMBOL, "sell"))
        assert len(exchange.placed) == before + 1
    return seen


OTHER = "000660"
FRESH = ("035420", "035720", "051910", "005380", "068270")
UNREALIZED = {"type": "unrealized_loss_limit", "enabled": True}


def _limit(symbol: str, side: str = "buy") -> Signal:
    return Signal(symbol, side, 1.0, order_type="limit", price=1000.0)


async def _limited(hands: Hands) -> tuple[Desk, CutExchange]:
    """미실현 손실 한도를 켠 봇이 한 종목을 갖고 있다. 동기화의 주기는 300초다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    await desk.hold()
    exchange.holding = None
    exchange.positions = {SYMBOL: LOT}
    desk.engine.load_rules_from_config([UNREALIZED])
    desk.treasury._sync_interval_seconds = 300
    return desk, exchange


async def _whole_again(desk: Desk, exchange: CutExchange) -> None:
    exchange.cut = {}
    await desk.treasury._do_sync(desk.broker, desk.positions)
    before = len(exchange.placed)
    await desk.give(_limit(FRESH[-1]))
    assert len(exchange.placed) == before + 1
    assert desk.titles() == [NOTICE, RECOVERED]


async def test_7_before_the_first_whole_holdings_a_buy_is_refused_at_once(
    hands: Hands,
) -> None:
    """기동 뒤다. 거부가 알림보다 먼저다."""
    desk, exchange = await _limited(hands)
    exchange.cut = {HOLDINGS: NO_KEYS}
    refused = f"holding_quote_unavailable: {SYMBOL}: {SYNCED_PRICE_MISSING}"
    assert await _verdicts(desk, hands, [0, 300, 300]) == [refused] * 3
    assert desk.titles() == []
    assert await _verdicts(desk, hands, [300]) == [refused]
    assert desk.titles() == [NOTICE]
    await _whole_again(desk, exchange)


@pytest.mark.parametrize("bought_after", [False, True])
@pytest.mark.parametrize("received", [True, False])
@pytest.mark.parametrize("failure", ["unfinished", "request"])
async def test_7_an_unfinished_sync_is_judged_like_a_failed_one(
    hands: Hands, bought_after: bool, received: bool, failure: str
) -> None:
    """0, 1, 2주기에는 매수가 나가고 3주기에는 거부된다. 요청이 실패한 때와 같다.

    가진 종목은 직전의 온전한 동기화의 시세로, 그 뒤에 산 종목은 평단으로 평가한다.
    포지션의 시각은 SQLite의 시계가 찍으므로 가짜 시계의 때로 맞춰 둔다.
    """
    desk, exchange = await _limited(hands)
    await desk.treasury._do_sync(desk.broker, desk.positions)
    hands.clock.advance(10)
    symbol, detail = SYMBOL, SYNCED_PRICE_STALE
    if bought_after:
        symbol, detail = OTHER, SYNCED_PRICE_MISSING
        await desk.give(_limit(OTHER))
        exchange.fill(1.0)
        await desk.poll()
        await desk.db.execute(
            "UPDATE positions SET updated_at = ? WHERE symbol = ?",
            (clock.now(UTC).strftime("%Y-%m-%d %H:%M:%S"), OTHER),
        )
        exchange.positions[OTHER] = 1.0
    if failure == "unfinished":
        exchange.cut = {HOLDINGS: NO_KEYS}
        exchange.hidden = set() if received else {symbol}
    else:
        balance_then_holdings: list[Any] = [None, APIError("가짜 거부")]
        exchange.failures = balance_then_holdings * 3
    desk.forget()
    verdicts = await _verdicts(desk, hands, [0, 290, 300, 300])
    refused = f"holding_quote_unavailable: {symbol}: {detail}"
    assert verdicts == [*["bought"] * 3, refused]
    assert exchange.failures == []
    if failure == "unfinished":
        assert desk.titles() == [NOTICE]
        await _whole_again(desk, exchange)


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
    """남은 주문을 읽는 자리가 위의 칸(과 폴 자신)뿐이다."""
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
        "bot/executor.py": 2,
        "bot/manager.py": 1,
        "bot/providers/live.py": 1,
        "broker/fill_scheduler.py": 2,
        "rule/engine.py": 1,
        "strategy/context.py": 1,
        "trade/reconciler.py": 2,
    }
