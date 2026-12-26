"""가짜 증권사(``mock``)의 스톱지정가의 대기 주문 (#3856)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import pytest

from ante.broker.exceptions import BrokerError
from ante.broker.mock import FillMode, MockBrokerAdapter
from ante.broker.models import StopLimitTerms
from ante.core import clock

SYMBOL = "005930"
HELD = 10.0
NOON = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)
"한국 시각으로 12월 28일 정오."
NAN = float("nan")


class Hand:
    """손으로 옮기는 시계."""

    def __init__(self) -> None:
        self.at = NOON

    def now(self, tz: tzinfo | None) -> datetime:
        return self.at.astimezone(tz)

    def monotonic(self) -> float:
        return 0.0


@pytest.fixture(autouse=True)
def hand() -> Iterator[Hand]:
    made = Hand()
    with clock.use_clock(made):  # type: ignore[arg-type]
        yield made


async def broker(mode: str = "immediate", **config: Any) -> MockBrokerAdapter:
    """현재가 1000에 열 주를 가진 증권사."""
    made = MockBrokerAdapter({"prices": {SYMBOL: 1000.0}, **config})
    await made.place_order(SYMBOL, "buy", HELD, "limit", 1000.0)
    made._orders.clear()
    made.set_fill_mode(FillMode(mode))
    return made


async def stop(made: MockBrokerAdapter, side: str = "sell", **over: Any) -> str:
    """매도는 900에 걸리는 890의 지정가, 매수는 1100에 걸리는 1110의 지정가."""
    prices = {"price": 890.0, "stop_price": 900.0}
    if side == "buy":
        prices = {"price": 1110.0, "stop_price": 1100.0}
    quantity = over.pop("quantity", 4.0)
    return await made.place_order(
        SYMBOL, side, quantity, "stop_limit", **{**prices, **over}
    )


async def poll(made: MockBrokerAdapter) -> list[tuple[str, str, float]]:
    return [
        (row["order_id"], row["status"], row["filled_quantity"])
        for row in await made.get_order_history()
    ]


async def money(made: MockBrokerAdapter) -> tuple[float, float]:
    held = await made.get_positions()
    return made._cash, sum(p["quantity"] for p in held)


# ── 값과 접수 ──


@pytest.mark.parametrize("value", [None, 0, -1.0, NAN, float("inf"), 0.5, True])
@pytest.mark.parametrize("which", ["price", "stop_price"])
async def test_an_unusable_price_is_refused(which: str, value: Any) -> None:
    made = await broker()
    before = await money(made)
    with pytest.raises(BrokerError, match="스톱지정가의 지정가와 조건 가격"):
        await stop(made, **{which: value})
    assert (await money(made), await poll(made)) == (before, [])


async def test_a_sell_without_the_holding_is_refused() -> None:
    made = await broker()
    with pytest.raises(BrokerError, match="보유 수량 부족"):
        await stop(made, quantity=HELD + 1)
    with pytest.raises(BrokerError, match="매도할 포지션 없음"):
        await MockBrokerAdapter({}).place_order(
            SYMBOL, "sell", 1, "stop_limit", 40_000.0, 45_000.0
        )
    assert await poll(made) == []


async def test_the_reject_mode_refuses_it_too() -> None:
    made = await broker("reject")
    with pytest.raises(BrokerError, match="Mock 주문 거부"):
        await stop(made)


@pytest.mark.parametrize("side", ["sell", "buy"])
@pytest.mark.parametrize("mode", ["immediate", "partial", "delayed"])
async def test_a_waiting_order_changes_nothing(mode: str, side: str) -> None:
    made = await broker(mode)
    before = await money(made)
    order = await stop(made, side)
    for _ in range(4):
        assert await poll(made) == [(order, "pending", 0.0)]
    assert await money(made) == before


# ── 발동 ──

TOUCH = [
    pytest.param("sell", 900.1, 900.0, id="sell-at"),
    pytest.param("sell", 1500.0, 880.0, id="sell-through"),
    pytest.param("buy", 1099.9, 1100.0, id="buy-at"),
    pytest.param("buy", 500.0, 1200.0, id="buy-through"),
]


def after(mode: str, side: str) -> tuple[str, float, float]:
    """그 모드의 지정가가 체결된 뒤의 상태, 체결 수량, 보유."""
    filled = 2.0 if mode == "partial" else 4.0
    status = "partially_filled" if mode == "partial" else "filled"
    return status, filled, HELD - filled if side == "sell" else HELD + filled


@pytest.mark.parametrize(("side", "short", "touched"), TOUCH)
@pytest.mark.parametrize("mode", ["immediate", "partial", "delayed"])
async def test_it_takes_effect_as_the_limit_order_of_the_mode(
    mode: str, side: str, short: float, touched: float
) -> None:
    """닿기 전에는 대기, 닿은 뒤에는 같은 번호로 그 모드의 지정가와 같다."""
    made = await broker(mode)
    order = await stop(made, side)
    made.set_price(SYMBOL, short)
    assert await poll(made) == [(order, "pending", 0.0)]

    made.set_price(SYMBOL, touched)
    first = await poll(made)
    made.set_price(SYMBOL, short)
    if mode == "delayed":
        assert first == [(order, "pending", 0.0)]
        assert await poll(made) == [(order, "pending", 0.0)]
        first = await poll(made)

    status, filled, held = after(mode, side)
    assert first == [(order, status, filled)]
    assert (await money(made))[1] == held

    limit = await broker(mode)
    await limit.place_order(
        SYMBOL, side, 4.0, "limit", 890.0 if side == "sell" else 1110.0
    )
    for _ in range(2):
        await limit.get_order_history()
    assert await money(made) == await money(limit)


@pytest.mark.parametrize("side", ["sell", "buy"])
@pytest.mark.parametrize("mode", ["immediate", "partial", "delayed"])
async def test_an_already_touched_price_takes_effect_at_once(
    mode: str, side: str
) -> None:
    made = await broker(mode)
    made.set_price(SYMBOL, 900.0 if side == "sell" else 1100.0)
    order = await stop(made, side)
    status, filled, _ = after(mode, side)
    now = await made.get_order_status(order)
    if mode == "delayed":
        assert (now["status"], now["filled_quantity"]) == ("pending", 0.0)
        assert await poll(made) == [(order, "pending", 0.0)]
        assert await poll(made) == [(order, "filled", 4.0)]
    else:
        assert (now["status"], now["filled_quantity"]) == (status, filled)


# ── 보유가 모자람 ──


@pytest.mark.parametrize(
    ("mode", "when"),
    [
        ("immediate", "trigger"),
        ("partial", "trigger"),
        ("delayed", "trigger"),
        ("delayed", "fill"),
    ],
)
async def test_a_missing_holding_ends_as_rejected(mode: str, when: str) -> None:
    """조회는 예외를 내지 않고, 같은 조회의 다른 주문의 행이 그대로 나온다."""
    made = await broker(mode)
    order = await stop(made)
    other = await stop(made, "buy")
    made.set_price(SYMBOL, 900.0)
    if when == "fill":
        assert await poll(made) == [(order, "pending", 0.0), (other, "pending", 0.0)]
    made._positions[SYMBOL].quantity = 1.0
    before = await money(made)
    if when == "fill":
        await poll(made)
    for _ in range(2):
        assert await poll(made) == [
            (order, "rejected", 0.0),
            (other, "pending", 0.0),
        ]
    assert await money(made) == before
    assert made._polls_left == {}


async def test_a_late_shortage_of_a_limit_order_still_raises() -> None:
    """지정가의 지연 주문은 전처럼 그 조회에서 예외를 낸다."""
    made = await broker("delayed", delay_polls=1)
    await made.place_order(SYMBOL, "sell", 4.0, "limit", 890.0)
    made._positions[SYMBOL].quantity = 1.0
    with pytest.raises(BrokerError, match="보유 수량 부족"):
        await made.get_order_history()


# ── 취소와 정정 ──


@pytest.mark.parametrize("triggered", [False, True])
async def test_it_is_cancelled_before_and_after_it_takes_effect(
    triggered: bool,
) -> None:
    made = await broker("delayed", delay_polls=1)
    order = await stop(made)
    if triggered:
        made.set_price(SYMBOL, 900.0)
        await poll(made)
        assert made._polls_left == {order: 1}
    terms = StopLimitTerms(limit_price=890.0, stop_price=900.0)
    assert await made.cancel_order(order, stop_limit=terms)
    made.set_price(SYMBOL, 900.0)
    for _ in range(2):
        assert await poll(made) == [(order, "cancelled", 0.0)]


async def test_it_is_not_modified() -> None:
    made = await broker()
    order = await stop(made)
    with pytest.raises(BrokerError, match="정정"):
        await made.modify_order(order, price=880.0)
    assert (await made.get_order_status(order))["price"] == 890.0


# ── 당일의 끝 ──


@pytest.mark.parametrize("state", ["waiting", "triggered", "partial"])
async def test_the_end_of_the_day_comes_first(hand: Hand, state: str) -> None:
    """어제의 주문은 오늘의 첫 조회에서 발동도 체결도 없이 끝난다."""
    made = await broker("partial" if state == "partial" else "delayed", delay_polls=1)
    order = await stop(made)
    filled = 0.0
    if state != "waiting":
        made.set_price(SYMBOL, 900.0)
        filled = 2.0 if state == "partial" else 0.0
        await poll(made)
    hand.at = datetime(2026, 12, 28, 14, 59, 59, tzinfo=UTC)
    if state == "waiting":
        assert await poll(made) == [(order, "pending", 0.0)]
    before = await money(made)
    made.set_price(SYMBOL, 900.0)

    hand.at += timedelta(seconds=1)
    for _ in range(2):
        assert await poll(made) == [(order, "cancelled", filled)]
    assert await money(made) == before
    assert made._polls_left == {}


async def test_a_finished_order_stays_finished(hand: Hand) -> None:
    made = await broker()
    made.set_price(SYMBOL, 900.0)
    order = await stop(made)
    hand.at += timedelta(days=1)
    assert await poll(made) == [(order, "filled", 4.0)]


async def test_other_types_have_no_end_of_the_day(hand: Hand) -> None:
    delayed = await broker("delayed", delay_polls=1)
    late = await delayed.place_order(SYMBOL, "sell", 4.0, "limit", 890.0)
    partial = await broker("partial")
    rest = await partial.place_order(SYMBOL, "sell", 4.0, "limit", 890.0)
    hand.at += timedelta(days=1)
    assert await poll(delayed) == [(late, "filled", 4.0)]
    assert await poll(partial) == [(rest, "partially_filled", 2.0)]
