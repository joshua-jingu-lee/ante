"""규칙이 매도를 거부하면 까닭마다 간격을 두고 사람에게 알린다 (#3904).

까닭마다의 글과 매수가 조용한 것은 ``test_refusal_notices`` 의 표가 본다. 여기서는
간격의 열쇠, 거래 시간의 경계, 알림이 막히거나 버려지는 때를 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import ante.rule.engine as engine_module
from ante.core import clock
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent
from ante.notification.service import NotificationService
from ante.rule.global_rules import TradingHoursRule
from tests.conftest import ManualClock
from tests.unit._rule_verdict_rig import Bench, Seen, bench
from tests.unit._stop_limit_rig import STOP, TEN
from tests.unit.test_order_types_by_account import Telegram, until_idle

TITLE = "매도가 거부됨 — 직접 확인 필요"
STOP_TITLE = "스톱지정가의 가격이 틀려 주문을 내지 않음 — 직접 확인 필요"
HOUR = 3600.0
WRONG: dict[str, Any] = {"price": -1.0}


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[Bench]:
    async with bench(tmp_path / "ledger.db") as opened:
        yield opened


def _titles(seen: Seen) -> list[str]:
    return [note.title for note in seen.of(NotificationEvent)]


async def _told(made: Bench, side: str = "sell", **over: Any) -> list[str]:
    """거부되는 주문 하나를 내고 나간 알림의 제목."""
    seen = await made.publish(made.request(side, **over))
    assert len(seen.reasons) == 1
    return _titles(seen)


def _hours(made: Bench, zone: str, start: str, end: str) -> None:
    account = made.desk.account
    account.timezone = zone
    account.trading_hours_start, account.trading_hours_end = start, end
    made.engine.add_account_rule(TradingHoursRule("hours", {}))


async def test_the_same_order_is_told_again_after_six_hours(made: Bench) -> None:
    """값이 거부마다 다르게 틀려도 6시간에 하나다. 새 엔진은 다시 알린다."""
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        assert await _told(made, price=-1.0) == [TITLE]
        manual.advance(6 * HOUR - 1)
        assert await _told(made, price=-2.0) == []
        manual.advance(1)
        assert await _told(made, price=0.0) == [TITLE]
        assert await _told(made, price=0.0) == []
        made.engine._refusals_told = NoticeInterval()
        assert await _told(made, price=0.0) == [TITLE]


@pytest.mark.parametrize(
    "over",
    [
        {"symbol": "000660"},
        {"bot_id": "bot-b"},
        {"strategy_id": "s2"},
        {"order_type": "market"},
        {"price": 1000.0, "quantity": 0.0},
        {"price": 1000.0, "symbol": "ABC"},
    ],
    ids=["symbol", "bot", "strategy", "type", "quantity", "bad-symbol"],
)
async def test_another_order_or_cause_is_told_on_its_own(
    made: Bench, over: dict[str, Any]
) -> None:
    assert await _told(made, **WRONG) == [TITLE]
    assert await _told(made, **{**WRONG, **over}) == [TITLE]
    assert await _told(made, **WRONG) == []


async def test_an_earlier_cause_does_not_hide_the_trading_hours(made: Bench) -> None:
    """같은 주문의 가격의 알림 뒤에도 거래 시간의 거부는 알린다."""
    given: dict[str, Any] = {"order_type": "stop_limit", "stop_price": STOP}
    assert await _told(made, **{**given, "price": None}) == [STOP_TITLE]
    _hours(made, "Asia/Seoul", "00:00", "09:00")
    assert await _told(made, **given) == [TITLE]
    assert await _told(made, **given) == []
    assert await _told(made, **{**given, "price": None}) == []


async def test_a_buy_is_quiet_and_does_not_hide_the_sell(made: Bench) -> None:
    assert await _told(made, "buy", **WRONG) == []
    assert await _told(made, **WRONG) == [TITLE]


async def test_a_failed_notice_is_told_at_the_next_refusal(
    made: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """알림을 만들다 실패하면 거부는 하나이고 다음 거부에서 알린다."""

    def broken(*_: Any) -> NotificationEvent:
        raise RuntimeError("알림의 가짜 실패")

    with monkeypatch.context() as patched:
        patched.setattr(engine_module, "_sell_refusal_notification", broken)
        assert await _told(made, **WRONG) == []
    assert await _told(made, **WRONG) == [TITLE]


SEOUL, NEW_YORK = "Asia/Seoul", "America/New_York"
SPANS = {SEOUL: ("09:00", "15:30"), NEW_YORK: ("04:00", "18:00")}
EDGES = [
    (SEOUL, "2026-12-29", ("08:59:59", "09:00:00", "15:30:00", "15:30:01")),
    (NEW_YORK, "2026-12-29", ("03:59:59", "04:00:00", "18:00:00", "18:00:01")),
    (NEW_YORK, "2026-07-15", ("03:59:59", "04:00:00", "18:00:00", "18:00:01")),
]


@pytest.mark.parametrize(("zone", "day", "times"), EDGES)
async def test_the_notice_follows_the_edges_of_the_hours(
    made: Bench, zone: str, day: str, times: tuple[str, ...]
) -> None:
    """거래 시간의 바로 안과 밖에서 매도의 알림은 거부와 함께 나고 매수는 조용하다."""
    _hours(made, zone, *SPANS[zone])
    for at, closed in zip(times, (True, False, False, True), strict=True):
        moment = datetime.fromisoformat(f"{day}T{at}").replace(tzinfo=ZoneInfo(zone))
        made.engine._refusals_told = NoticeInterval()
        with clock.use_clock(ManualClock(moment.astimezone(UTC))):
            for side in ("buy", "sell"):
                seen = await made.publish(made.request(side))
                assert (len(seen.reasons), seen.validated) == (closed, not closed)
                assert _titles(seen) == [TITLE] * (closed and side == "sell"), at


async def test_a_notice_dropped_in_the_quiet_hours_does_not_come_back(
    made: Bench,
) -> None:
    """알려진 한계: 무음 시간대에 버린 알림도 간격을 채운다."""
    telegram = Telegram()
    service = NotificationService(
        adapter=telegram,
        eventbus=made.desk.bus,
        dedup_window=0,
        quiet_start=time(9, 0),
        quiet_end=time(11, 0),
    )
    service.subscribe()
    manual = ManualClock(TEN)
    try:
        with clock.use_clock(manual):
            assert await _told(made, **WRONG) == [TITLE]
            manual.advance(2 * HOUR)
            assert await _told(made, **WRONG) == []
            await until_idle(service)
            assert telegram.titles == []
            manual.advance(4 * HOUR)
            assert await _told(made, **WRONG) == [TITLE]
            await until_idle(service)
            assert telegram.titles == [TITLE]
    finally:
        await service.stop()


async def test_a_stuck_notice_does_not_hold_the_next_order(made: Bench) -> None:
    """알림의 전송이 멈춰 있어도 거부와 그다음 매도의 판정이 끝난다."""
    telegram = Telegram()
    telegram.gate.clear()
    service = NotificationService(adapter=telegram, eventbus=made.desk.bus)
    service.subscribe()
    try:
        assert await asyncio.wait_for(_told(made, **WRONG), 5) == [TITLE]
        await asyncio.wait_for(telegram.started.wait(), 5)
        seen = await asyncio.wait_for(made.publish(made.request("sell")), 5)
        assert seen.outcome == (1, 1, [])
        assert telegram.titles == []
    finally:
        telegram.gate.set()
        await service.stop()
