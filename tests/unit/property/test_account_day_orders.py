"""주문의 하루의 속성 테스트 (#3915).

한 계좌에서 주문의 제출일, 폴의 오늘, 이력의 행의 날짜, 만료의 기준, 감시 창이 같은
시간대의 달력 날짜다. 서울과 뉴욕, 자정이 없는 날이 있는 ``America/Santiago`` 에서
본다. DB 없이 실제 추적기와 실제 스케줄러로 돌린다.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from hypothesis import given
from hypothesis import strategies as st

from ante.core import clock
from ante.core.time import account_zone
from tests.conftest import ManualClock
from tests.unit._account_day import ACCT, NEW_YORK, SANTIAGO, SEOUL
from tests.unit._account_day_orders import NoRows, Polled, submitted
from tests.unit.property.test_account_day import moments

names = st.sampled_from((SEOUL, NEW_YORK, SANTIAGO))
gaps = st.timedeltas(timedelta(0), timedelta(hours=60))


def _tracker(name: str) -> NoRows:
    return NoRows(day_zone=lambda _: account_zone(name))


def _day(moment: datetime, name: str) -> str:
    return moment.astimezone(ZoneInfo(name)).strftime("%Y%m%d")


@given(sent=moments, gap=gaps, name=names)
def test_an_order_and_its_polls_use_one_day(
    sent: datetime, gap: timedelta, name: str
) -> None:
    """만료되는 것과 현지의 날이 다른 것이 같은 말이고, 행은 늘 조회 기간에 든다."""

    async def run() -> None:
        tracker = _tracker(name)
        polled = Polled(tracker)
        with clock.use_clock(ManualClock(sent)):
            event = submitted(ACCT, "o", "7")
            await tracker.open_submitted(event)
        [day] = tracker.dates
        assert day == _day(sent, name)
        tracker.open_date = day
        polled.rows = [_row(stamp) for stamp in (event.timestamp.isoformat(), day)]
        with clock.use_clock(ManualClock(sent + gap)):
            await polled.scheduler._poll_and_apply()
        [(first, last)] = polled.asked
        assert first == day <= last == _day(sent + gap, name)
        assert polled.applied == polled.watched == [day, day]
        [before] = tracker.before
        assert (day < before) is (_day(sent, name) != _day(sent + gap, name))

    asyncio.run(run())


def _row(stamp: str) -> dict[str, object]:
    return {"order_id": "7", "filled_quantity": 1.0, "price": 1.0, "timestamp": stamp}


unread = st.sampled_from(("", "not-a-date", "00000000", "20260231", "2026-13-01"))


@given(sent=moments, gap=gaps, name=names, stamp=unread)
def test_a_row_without_a_day_is_applied_only_when_one_day_was_asked(
    sent: datetime, gap: timedelta, name: str, stamp: str
) -> None:
    """여러 날을 물었으면 읽지 못한 날짜의 행은 어느 날에도 반영되지 않는다(#3903)."""

    async def run() -> None:
        tracker = _tracker(name)
        polled = Polled(tracker)
        tracker.open_date = _day(sent, name)
        polled.rows = [_row(stamp)]
        with clock.use_clock(ManualClock(sent + gap)):
            await polled.scheduler._poll_and_apply()
        today = _day(sent + gap, name)
        only = [today] if tracker.open_date == today else []
        assert polled.applied == polled.watched == only

    asyncio.run(run())


@given(ended=moments, gap=gaps, name=names)
def test_the_watch_is_today_or_yesterday_before_the_first_poll(
    ended: datetime, gap: timedelta, name: str
) -> None:
    async def run() -> None:
        tracker = _tracker(name)
        polled = Polled(tracker)
        with clock.use_clock(ManualClock(ended + gap)):
            await polled.scheduler._poll_and_apply()
            await polled.scheduler._poll_and_apply()
        text = ended.strftime("%Y-%m-%d %H:%M:%S")
        zone = ZoneInfo(name)
        days = (
            (ended + gap).astimezone(zone).date() - ended.astimezone(zone).date()
        ).days
        first, second = tracker.since
        assert (text >= first, text >= second) == (days in (0, 1), days == 0)

    asyncio.run(run())
