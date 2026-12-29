"""취소는 증권사에 아직 살아 있을 수 있는 주문에만 보낸다 (#3933, 스펙 api-gateway).

제출일이 계좌의 오늘보다 앞선 주문의 취소는 보내지 않고 취소 실패로 끝난다. 판정할 수
없으면 보낸다. 봇, 규칙, 게이트웨이, 추적기, 국내 어댑터가 실제이고 HTTP만 가짜다.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from ante.broker.circuit_breaker import CircuitState
from ante.core import clock
from ante.core.time import business_date
from ante.eventbus.events import OrderCancelFailedEvent
from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
from tests.conftest import ManualClock
from tests.unit._async_test_utils import hooks_done
from tests.unit._stop_limit_rig import (
    BOT,
    Desk,
    Hands,
    hands,
    signal,
    stop_limit,
)
from tests.unit._unfinished_rig import (
    HISTORY,
    NO_KEYS,
    CutExchange,
    cut_hands,
    poll_through,
)

__all__ = ["hands"]

DAY = 24 * 60 * 60.0
NOT_SENT = "지난 날의 주문이라 증권사에 보내지 않았다"


async def with_leftovers(hands: Hands, left: int) -> tuple[Desk, CutExchange]:
    """어제의 매도 ``left`` 건이 열린 채 남은 계좌."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    await desk.hold()
    exchange.holding = None
    for _ in range(left):
        await desk.give(signal("limit", side="sell", quantity=1.0))
    exchange.close()
    hands.clock.advance(DAY)
    exchange.cut = {HISTORY: NO_KEYS}
    await poll_through(desk)
    assert len(await desk.open_orders()) == left
    desk.forget()
    return desk, exchange


def real_waits(hands: Hands, desk: Desk, patch: pytest.MonkeyPatch) -> None:
    """요청의 줄과 재시도의 대기를 되살리고 가상의 시계로 잰다."""
    real = asyncio.sleep

    async def sleep(delay: float, *_: Any) -> None:
        if delay > 0:
            hands.clock.advance(delay)
        await real(0)

    patch.setattr(asyncio, "sleep", sleep)
    broker = desk.broker
    broker._retry_handler._backoff_base = 1.0
    broker._rate_limit_wait = type(broker)._rate_limit_wait.__get__(broker)


@pytest.mark.parametrize("left", [0, 1, 2, 5])
@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
@pytest.mark.parametrize("how", ["bot", "account"])
async def test_a_live_order_is_cancelled_at_once_whatever_is_left(
    hands: Hands, monkeypatch: pytest.MonkeyPatch, left: int, kind: str, how: str
) -> None:
    desk, exchange = await with_leftovers(hands, left)
    live = (
        signal("limit", side="sell", quantity=1.0)
        if kind == "limit"
        else stop_limit("sell", 1.0)
    )
    await desk.give(live)
    number = list(exchange.orders)[-1]
    exchange.sent.clear()
    real_waits(hands, desk, monkeypatch)
    began = hands.clock.monotonic()

    if how == "bot":
        cleanup = await desk.stop()
        assert (cleanup.cancelled, cleanup.order_failed) == (1, left)
    else:
        await desk.suspend()

    assert [body["ORGN_ODNO"] for body in exchange.cancel_bodies] == [number]
    assert exchange.orders[number].open is False
    assert hands.clock.monotonic() == began
    breaker = desk.broker.circuit_breaker
    assert (breaker.state, breaker.failure_count) == (CircuitState.CLOSED, 0)
    assert len(await desk.open_orders()) == left


# ── 끝의 꼴 ──


async def _cancelled_in_vain(
    hands: Hands, how: str, *, past: bool
) -> tuple[Desk, dict[str, Any]]:
    """증권사에 없는 매수의 취소. ``past`` 면 어제의, 아니면 오늘의 주문이다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    failed: list[OrderCancelFailedEvent] = []
    desk.bus.subscribe(OrderCancelFailedEvent, failed.append)
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.close()
    if past:
        hands.clock.advance(DAY)
    exchange.sent.clear()
    desk.forget()
    result: Any = None
    if how == "strategy":
        desk.script.cancels = [order.order_id]
        await desk.step()
    elif how == "stop":
        result = await desk.stop()
    else:
        await desk.suspend()
        result = desk.bot.status
    await hooks_done(desk.bot)
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None
    assert bool(exchange.cancel_bodies) is not past
    assert all((NOT_SENT in event.error_message) is past for event in failed)
    return desk, {
        "result": result,
        "status": await desk.status(order.order_id),
        "events": [
            replace(
                event,
                order_id="",
                error_message="",
                event_id=failed[0].event_id,
                timestamp=failed[0].timestamp,
            ).__dict__
            | {"event_id": "", "timestamp": ""}
            for event in failed
        ],
        "strategy": desk.script.statuses(),
        "titles": desk.titles(),
        "reserved": list(desk.reserved().values()),
        "budget": (budget.available, budget.reserved),
        "running": desk.bot.status,
    }


@pytest.mark.parametrize("how", ["strategy", "stop", "suspend"])
async def test_it_ends_like_a_cancel_the_broker_refused(
    tmp_path: Any, hands: Hands, how: str
) -> None:
    """이벤트, 전략이 받는 상태, 알림, 예약, 봇의 끝이 거부된 취소와 같다."""
    other = Hands(tmp_path / "refused.db")
    other.clock = hands.clock
    try:
        _, refused = await _cancelled_in_vain(other, how, past=False)
    finally:
        for made in other.opened:
            await made.shut()
    _, unsent = await _cancelled_in_vain(hands, how, past=True)
    assert unsent == refused
    assert unsent["status"] == "open"
    assert unsent["events"]


async def test_the_order_ends_when_the_whole_history_comes(
    hands: Hands, caplog: pytest.LogCaptureFixture
) -> None:
    """보내지 않은 취소는 주문을 닫지 않는다. 온전한 이력이 체결이나 만료로 끝낸다."""
    desk, exchange = await with_leftovers(hands, 2)
    first, second = await desk.open_orders()
    desk.script.cancels = [first.order_id, second.order_id]
    await desk.step()
    said = [r for r in caplog.records if "증권사에 보내지 않음" in r.getMessage()]
    assert [record.levelname for record in said] == ["WARNING"] * 2
    assert len(await desk.open_orders()) == 2

    exchange.fill(1.0, odno=first.broker_order_id)
    exchange.cut = {}
    await poll_through(desk)
    assert await desk.status(first.order_id) == "filled"
    assert await desk.status(second.order_id) == "expired"


@pytest.mark.parametrize(
    ("day", "placed", "asked"),
    [
        ("Asia/Seoul", (14, 59, 59), (15, 0, 1)),
        ("America/New_York", (4, 59, 59), (5, 0, 1)),
    ],
)
async def test_limit_an_order_that_outlives_the_day_is_not_asked(
    hands: Hands,
    day: str,
    placed: tuple[int, int, int],
    asked: tuple[int, int, int],
) -> None:
    """증권사에 살아 있어도 계좌의 자정(UTC로 적은 때)을 넘으면 지난 날의 주문이다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    desk.tracker._day_zone = lambda _: ZoneInfo(day)
    first = datetime(2026, 12, 30, *placed, tzinfo=UTC)
    hands.clock.advance((first - clock.now(UTC)).total_seconds())
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    (live,) = exchange.orders.values()
    then = datetime(2026, 12, 30, *asked, tzinfo=UTC)
    hands.clock.advance((then - clock.now(UTC)).total_seconds())
    cleanup = await desk.stop()
    assert (cleanup.order_failed, exchange.cancel_bodies, live.open) == (1, [], True)
    assert "주문 취소 실패" in desk.titles()
    await poll_through(desk)
    assert await desk.status(order.order_id) == "expired"


# ── 판정의 경계 ──

SEOUL, NEW_YORK = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
RECORD = OrderTrackerRecord(
    order_id="ord-1",
    account_id="acc",
    bot_id=BOT,
    strategy_id="s1",
    broker_order_id="1",
    symbol="005930",
    side="sell",
    order_type="limit",
    ordered_qty=1.0,
    recorded_filled_qty=0.0,
    avg_fill_price=0.0,
    status="open",
    submitted_at=None,
    submitted_date="20261229",
)


def tracker(zone: tzinfo) -> OrderTracker:
    return OrderTracker(AsyncMock(), day_zone=lambda _: zone)


@pytest.mark.parametrize("zone", [SEOUL, NEW_YORK], ids=["seoul", "new_york"])
def test_an_order_of_today_is_always_sent(zone: tzinfo) -> None:
    """계좌의 자정의 앞뒤. 낸 순간부터 그 하루의 끝까지는 오늘의 주문이다."""
    midnight = datetime(2026, 12, 29, tzinfo=zone)
    for minutes in (0, 1, 60, 12 * 60, 24 * 60 - 1):
        submitted = business_date(midnight + timedelta(minutes=minutes), zone)
        order = replace(RECORD, submitted_date=submitted)
        for at in (minutes, 24 * 60 - 1):
            now = ManualClock((midnight + timedelta(minutes=at)).astimezone(UTC))
            with clock.use_clock(now):
                assert tracker(zone).is_past_day(order) is False
        tomorrow = ManualClock((midnight + timedelta(days=1)).astimezone(UTC))
        with clock.use_clock(tomorrow):
            assert tracker(zone).is_past_day(order) is True


def test_the_day_is_the_one_of_the_account() -> None:
    """한국의 29일 새벽은 뉴욕의 28일이다. 뉴욕의 계좌의 28일의 주문은 오늘의 것이다."""
    order = replace(RECORD, submitted_date="20261228")
    with clock.use_clock(ManualClock(datetime(2026, 12, 29, 3, 0, tzinfo=UTC))):
        assert tracker(NEW_YORK).is_past_day(order) is False
        assert tracker(SEOUL).is_past_day(order) is True


@pytest.mark.parametrize(
    "submitted",
    [None, "", "2026-12-28", "20261399", "2026122", "yesterday", 20261228, "20271229"],
)
def test_a_day_that_cannot_be_read_is_not_past(submitted: Any) -> None:
    order = replace(RECORD, submitted_date=submitted)
    with clock.use_clock(ManualClock(datetime(2026, 12, 29, 3, 0, tzinfo=UTC))):
        assert tracker(SEOUL).is_past_day(order) is False


@pytest.mark.parametrize("unknown", ["date", "zone"])
async def test_a_cancel_that_cannot_be_judged_is_sent(
    hands: Hands, unknown: str
) -> None:
    desk, exchange = await with_leftovers(hands, 1)
    (order,) = await desk.open_orders()
    if unknown == "date":
        await desk.db.execute("UPDATE order_tracker SET submitted_date = '?'")
    else:

        def broken(_: str) -> tzinfo:
            raise RuntimeError("가짜 읽기 실패")

        desk.tracker._day_zone = broken
    exchange.sent.clear()
    desk.script.cancels = [order.order_id]
    await desk.step()
    assert {b["ORGN_ODNO"] for b in exchange.cancel_bodies} == {order.broker_order_id}
