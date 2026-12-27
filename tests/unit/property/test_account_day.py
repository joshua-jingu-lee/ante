"""계좌의 하루의 속성 테스트 (#3900).

모든 시각은 꼭 한 날의 창에 들고, 스케줄러와 규칙 엔진은 같은 시각에 같은 날을 쓰고,
보고 날짜는 빠짐과 겹침 없이 하루씩 는다. 서울과 뉴욕, 자정이 없는 날이 있는
``America/Santiago``, 45분 단위의 ``Asia/Kathmandu`` 에서 본다. 견줄 때는 UTC로 바꾼다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ante.core import clock
from ante.core.time import account_zone, day_bounds, local_date
from ante.trade.daily_report import DailyReportScheduler, compute_report_time
from tests.conftest import ManualClock
from tests.unit._account_day import (
    ACCT,
    NEW_YORK,
    ORDERS,
    SANTIAGO,
    SEOUL,
    Asked,
    Waits,
    account,
    asked,
)

DAY, TICK = timedelta(days=1), timedelta(microseconds=1)
NAMES = (SEOUL, NEW_YORK, SANTIAGO, "Asia/Kathmandu")
FIRST, LAST = datetime(2024, 1, 1), datetime(2037, 12, 31)


def _clock_changes() -> list[datetime]:
    """뉴욕과 산티아고의 서머타임이 바뀌는 날의 UTC 정오."""
    noons = [
        FIRST.replace(hour=12, tzinfo=UTC) + n * DAY for n in range((LAST - FIRST).days)
    ]
    return [
        noon
        for name in (NEW_YORK, SANTIAGO)
        for noon in noons
        if (noon - DAY).astimezone(ZoneInfo(name)).utcoffset()
        != noon.astimezone(ZoneInfo(name)).utcoffset()
    ]


zones = st.sampled_from(NAMES)
moments = st.one_of(
    st.datetimes(FIRST, LAST, timezones=st.just(UTC)),
    st.builds(
        lambda noon, away: noon + away,
        st.sampled_from(_clock_changes()),
        st.timedeltas(timedelta(hours=-36), timedelta(hours=36)),
    ),
)
"임의의 시각. 반은 서머타임이 바뀌는 날의 둘레에서 고른다."
closes = st.times().map(lambda t: t.strftime("%H:%M"))


@given(moment=moments, name=zones)
def test_every_moment_is_in_exactly_one_day(moment: datetime, name: str) -> None:
    zone = account_zone(name)
    day = local_date(moment, zone)
    assert day == moment.astimezone(ZoneInfo(name)).date()
    start, end = (edge.astimezone(UTC) for edge in day_bounds(day, zone))
    assert start <= moment < end
    assert end == day_bounds(day + DAY, zone)[0].astimezone(UTC)
    assert start == day_bounds(day - DAY, zone)[1].astimezone(UTC)
    assert local_date(start, zone) == local_date(end - TICK, zone) == day


def _scheduler(name: str, close: str, windows: list[Any]) -> DailyReportScheduler:
    async def get_trades(*, from_date: Any, to_date: Any, **_: Any) -> list[Any]:
        windows.append((from_date, to_date))
        return []

    return DailyReportScheduler(
        performance_tracker=AsyncMock(),
        trade_recorder=SimpleNamespace(get_trades=get_trades),  # type: ignore[arg-type]
        position_history=AsyncMock(),
        eventbus=AsyncMock(),
        account_id=ACCT,
        report_time=compute_report_time(close),
        zone=account_zone(name),
    )


@given(moment=moments, name=zones)
def test_the_snapshot_and_the_limit_never_use_different_days(
    moment: datetime, name: str
) -> None:
    """날짜를 주지 않은 보고와 엔진의 분모와 두 창이 같은 날의 것이다."""

    async def run() -> None:
        windows: list[Any] = []
        scheduler = _scheduler(name, "15:30", windows)
        made = Asked(account("mock", name))
        with clock.use_clock(ManualClock(moment)):
            await scheduler.run_once()
            got = {await made.ask(lane, "buy") for lane in ORDERS}
        [event] = scheduler._eventbus.publish.await_args.args  # type: ignore[attr-defined]
        [(before, start, end)] = got
        [(first, last)] = windows
        assert event.report_date == before
        assert (start, end) == (asked(first), asked(last.astimezone(UTC) + TICK))
        start_day = datetime.fromisoformat(start).astimezone(ZoneInfo(name))
        assert start_day.date().isoformat() == before

    asyncio.run(run())


@settings(max_examples=100)
@given(start=moments, name=zones, close=closes)
def test_the_reported_days_follow_one_another(
    start: datetime, name: str, close: str
) -> None:
    """임의의 시작에서 실제 ``_loop`` 를 열 번 돈다. 보고가 돈 뒤 현지의 다음 날의
    분모는 늘 방금 닫힌 날의 행이고 오늘의 날짜의 행은 고르지 않는다."""

    async def run() -> tuple[list[date], list[datetime]]:
        scheduler = _scheduler(name, close, [])
        days: list[date] = []

        async def run_once(target_date: date) -> bool:
            days.append(target_date)
            return False

        scheduler.run_once = run_once  # type: ignore[assignment,method-assign]
        manual = ManualClock(start)
        with clock.use_clock(manual), pytest.MonkeyPatch.context() as patch:
            waits = Waits(patch, manual)
            await waits.loop(scheduler, 10)
        return days, waits.woke

    days, woke = asyncio.run(run())
    assert days == [days[0] + n * DAY for n in range(10)]
    zone = ZoneInfo(name)
    closing = time.fromisoformat(close)
    for number, (day, ran) in enumerate(zip(days, woke, strict=True)):
        assert ran >= datetime.combine(day, closing, zone).astimezone(UTC)
        _, tomorrow = day_bounds(day, account_zone(name))
        _, over = day_bounds(day + DAY, account_zone(name))
        for moment in (max(ran, tomorrow.astimezone(UTC)), over.astimezone(UTC) - TICK):
            today = moment.astimezone(zone).date()
            assert today == day + DAY
            rows = [d for d, at in zip(days, woke, strict=True) if at <= moment]
            assert max(d for d in rows if d < today) == days[number]
