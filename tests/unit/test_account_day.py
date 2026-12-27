"""일일 보고, 스냅샷, 일일 손실 한도가 계좌의 하루를 쓴다 (#3900).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. 틀과 고치기 전의 산식의 사본은
``_account_day`` 에 있다. 기대의 시각은 UTC 의 글로 적는다 — 같은 시간대의 두 시각의
뺄셈과 비교는 벽시계로 되므로 구현과 함께 틀릴 수 있다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

import ante.main as main_module
import ante.rule.engine as engine_module
from ante.account.errors import (
    AccountBrokerMismatchError,
    AccountStructuralChangeRequiresStoppedServerError,
)
from ante.account.presets import BROKER_PRESETS
from ante.account.service import _broker_mismatches
from ante.account.timezone import day_zone
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from ante.core import time as day_module
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.rule.global_rules import TradingHoursRule
from ante.trade.daily_report import DailyReportScheduler, compute_report_time
from tests.conftest import ManualClock
from tests.unit._account_day import (
    ACCT,
    BROKEN,
    NEW_YORK,
    ORDERS,
    SANTIAGO,
    SEOUL,
    Asked,
    Waits,
    account,
    asked,
    books,
    load,
    old_next_run,
    old_pnl_window,
    old_today,
    old_trade_window,
    utc,
)
from tests.unit.test_account_broker_pairing import ROWS

DAY, TICK = timedelta(days=1), timedelta(microseconds=1)
FIRST, LAST = date(2024, 1, 1), date(2037, 12, 31)
CLOSES = ("15:30", "23:29", "23:30", "23:59", "00:00")
NEW_ERROR = "OrderRequest preflight error (see logs)"
MODIFY_ERROR = "Rule evaluation error"


def every_day() -> list[date]:
    return [FIRST + timedelta(days=n) for n in range((LAST - FIRST).days + 1)]


def quiet_scheduler(**options: Any) -> DailyReportScheduler:
    """조회가 빈 국내 계좌의 스케줄러."""
    return DailyReportScheduler(
        performance_tracker=AsyncMock(),
        trade_recorder=AsyncMock(),
        position_history=AsyncMock(),
        eventbus=EventBus(),
        account_id=ACCT,
        zone=day_module.account_zone(SEOUL),
        **options,
    )


# ── 국내는 고치기 전과 같다: 공개된 길로 보는 칸 ──


class TestDomesticIsUnchanged:
    async def test_the_reported_day_and_trade_window_of_every_day(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """날짜를 주지 않은 ``run_once`` 의 날짜와 창. 모든 날의 자정과 그 앞뒤."""
        scheduler = quiet_scheduler()
        windows: list[tuple[datetime, datetime]] = []

        async def get_trades(*, from_date: Any, to_date: Any, **_: Any) -> list[Any]:
            windows.append((from_date, to_date))
            return []

        monkeypatch.setattr(scheduler._recorder, "get_trades", get_trades)
        reported: list[str] = []
        monkeypatch.setattr(
            scheduler,
            "_eventbus",
            SimpleNamespace(publish=_recording(reported)),
        )
        wrong, seen = [], 0
        for day in every_day():
            midnight = datetime(day.year, day.month, day.day, tzinfo=UTC) - timedelta(
                hours=9
            )
            for moment in (midnight - TICK, midnight, midnight + TICK):
                with clock.use_clock(ManualClock(moment)):
                    await scheduler.run_once()
                today = old_today(moment)
                expected = (today.isoformat(), *map(asked, old_trade_window(today)))
                if (reported.pop(), *map(asked, windows.pop())) != expected:
                    wrong.append(moment)
                seen += 1
        assert (wrong, seen) == ([], 5114 * 3)

    @pytest.mark.parametrize("close", CLOSES)
    @pytest.mark.parametrize("day", ["2024-02-28", "2026-03-07", "2026-12-31"])
    async def test_the_next_run_of_every_minute(
        self, monkeypatch: pytest.MonkeyPatch, day: str, close: str
    ) -> None:
        """실제 ``_loop`` 가 기다리는 초와 보고 날짜. 하루의 모든 분과 실행의 앞뒤."""
        report_time = compute_report_time(close)
        scheduler = quiet_scheduler(report_time=report_time)
        midnight = utc(f"{day}T00:00")
        run = midnight + timedelta(hours=report_time.hour, minutes=report_time.minute)
        moments = [midnight + timedelta(minutes=n) for n in range(1440)]
        moments += [run - timedelta(hours=9) + tick for tick in (-TICK, 0 * TICK, TICK)]
        days: list[date] = []

        async def run_once(target_date: date) -> bool:
            days.append(target_date)
            raise asyncio.CancelledError

        monkeypatch.setattr(scheduler, "run_once", run_once)
        wrong, seen = [], 0
        for moment in moments:
            manual = ManualClock(moment)
            waits = Waits(monkeypatch, manual)
            with clock.use_clock(manual):
                await waits.loop(scheduler, 1)
            if (waits.delays.pop(), days.pop()) != old_next_run(moment, report_time):
                wrong.append(moment)
            seen += 1
        assert (wrong, seen) == ([], 1443)

    @pytest.mark.parametrize("broker_type", ["kis-domestic", "test", "mock"])
    async def test_what_the_engine_asks(self, broker_type: str) -> None:
        """분모의 날짜와 손익의 창. 새 주문과 정정, 매수와 매도."""
        made = Asked(account(broker_type))
        moments = [
            utc(text)
            for text in (
                "2026-07-15T14:59:59.999999",
                "2026-07-15T15:00:00",
                "2026-07-15T15:00:00.000001",
                "2026-07-15T15:29:00",
                "2026-07-15T06:59:59.999999",
                "2026-07-15T07:00:00",
                "2026-12-31T14:59:59",
                "2026-12-31T15:00:00",
            )
        ]
        for moment, lane, side in itertools.product(moments, ORDERS, ("buy", "sell")):
            with clock.use_clock(ManualClock(moment)):
                got = await made.ask(lane, side)
            today = old_today(moment)
            expected = (today.isoformat(), *map(asked, old_pnl_window(today)))
            assert got == expected, (moment, lane, side)

    async def test_three_days_of_reports_word_for_word(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """거래가 있는 날과 없는 날과 자정을 넘겨 도는 마감. 값은 글자로 적었다."""
        manual = ManualClock(utc("2026-01-05T00:00"))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", account(close="23:59")) as made:
                evals = iter([(1_000.0, 900.0), (1_100.0, 900.0), (1_300.0, 1_000.0)])
                waits = Waits(monkeypatch, manual)
                fills = iter(
                    [
                        [("buy", "2026-01-04T15:00", 100.0, 3.0)],
                        [],
                        [
                            ("sell", "2026-01-07T14:59:59.999999", 90.0, 1.0),
                            ("buy", "2026-01-07T15:00", 70.0, 1.0),
                        ],
                    ]
                )

                async def trade() -> None:
                    for side, at, price, qty in next(fills):
                        await made.fill(side, utc(at), price, qty)
                    value, cost = next(evals)
                    made.treasury._eval_amount = value
                    made.treasury._purchase_amount = cost

                waits.before_run = trade
                await waits.loop(made.scheduler, 3)
                rows = await made.rows()
        assert waits.delays == [55_740.0, 86_400.0, 86_400.0]
        assert [asked(at) for at in waits.woke] == [
            "2026-01-05T15:29:00+00:00",
            "2026-01-06T15:29:00+00:00",
            "2026-01-07T15:29:00+00:00",
        ]
        fields = (
            "report_date",
            "trade_count",
            "has_trades",
            "daily_pnl",
            "daily_return",
            "net_trade_amount",
            "unrealized_pnl",
        )
        values = [
            ("2026-01-05", 1, True, 0.0, 0.0, 300.0, 100.0),
            ("2026-01-06", 0, False, 100.0, 0.1, 0.0, 200.0),
            ("2026-01-07", 1, True, 290.0, 290.0 / 1_100.0, -90.0, 300.0),
        ]
        assert [tuple(getattr(e, f) for f in fields) for e in made.reports] == values
        stored = ("snapshot_date", *fields[3:], "total_asset", "ante_eval_amount")
        assert [tuple(r[f] for f in stored) for r in rows] == [
            (v[0], *v[3:], value, value)
            for v, value in zip(values, (1_000.0, 1_100.0, 1_300.0), strict=True)
        ]
        assert [(n.title, n.message) for n in made.notices] == [
            (
                "일일 성과 요약 (2026-01-05)",
                "계좌 `acc`\n거래: 1건 (매수 1 / 매도 0)\n실현 손익: +0원\n"
                "보유 포지션: 1종목",
            ),
            (
                "일일 성과 요약 (2026-01-07)",
                "계좌 `acc`\n거래: 1건 (매수 0 / 매도 1)\n실현 손익: -10원\n"
                "보유 포지션: 1종목",
            ),
        ]


def _recording(reported: list[str]) -> Any:
    async def publish(event: Any) -> None:
        reported.append(event.report_date)

    return publish


KOREAN = {
    "seoul": SEOUL,
    "rok": "ROK",
    "unknown": BROKEN,
    "path": "../etc/passwd",
    "directory": "America",
    "empty": "",
    "long": "A" * 5_000,
    "nul": "Asia/Seoul\0",
    "surrogate": "\udcff",
}


@pytest.mark.parametrize("name", list(KOREAN.values()), ids=list(KOREAN))
def test_the_new_functions_equal_the_old_formula_on_every_day(name: str) -> None:
    """모든 날의 자정의 앞뒤와 정오에서 날짜와, 질의에 넘어가는 창의 글이 같다."""
    zone = day_module.account_zone(name)
    wrong, seen = [], 0
    for day in every_day():
        start, end = day_module.day_bounds(day, zone)
        old_start, old_end = old_pnl_window(day)
        _, old_last = old_trade_window(day)
        if (asked(start), asked(end), asked(end.astimezone(UTC) - TICK)) != (
            asked(old_start),
            asked(old_end),
            asked(old_last),
        ):
            wrong.append(day)
        midnight = old_start.astimezone(UTC)
        noon = midnight + timedelta(hours=12)
        for moment in (midnight - TICK, midnight, midnight + TICK, noon):
            if day_module.local_date(moment, zone) != old_today(moment):
                wrong.append(moment)
            seen += 1
    assert (wrong, seen) == ([], 5114 * 4)


@pytest.mark.parametrize(
    ("error", "caught"),
    [
        (ZoneInfoNotFoundError("no key"), True),
        (ValueError("bad value"), True),
        (PermissionError("no file"), True),
        (RuntimeError("something else"), False),
    ],
    ids=lambda value: type(value).__name__,
)
def test_which_errors_mean_the_korean_day(
    monkeypatch: pytest.MonkeyPatch, error: Exception, caught: bool
) -> None:
    """찾지 못함, 값의 오류, 파일을 여는 오류는 한국 시각이 된다. 그 밖은 올린다.

    실제 시장의 시간대는 같은 때 예외다.
    """
    monkeypatch.setattr(day_module, "_zones", {})
    monkeypatch.setattr(day_module, "ZoneInfo", Mock(side_effect=error))
    if not caught:
        with pytest.raises(type(error)):
            day_module.account_zone(NEW_YORK)
        return
    zone = day_module.account_zone(NEW_YORK)
    assert zone.utcoffset(None) == timedelta(hours=9)
    with pytest.raises(day_module.UnreadableTimezoneError):
        day_module.market_zone(NEW_YORK)


async def test_an_unreadable_zone_warns_once_for_each_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """파일을 열지 못하면 한국 시각으로 세고 이름마다 한 번만 알린다."""
    caplog.set_level("WARNING", logger="ante.core.time")
    made = Asked(account("mock", "Pacific/Pitcairn"))
    moment = utc("2026-07-15T15:30")
    with clock.use_clock(ManualClock(moment)):
        assert (await made.ask("new", "buy"))[0] == "2026-07-15"
        assert caplog.records == []
        monkeypatch.setattr(day_module, "ZoneInfo", Mock(side_effect=PermissionError()))
        assert (await made.ask("new", "buy"))[0] == "2026-07-15"
        # 읽은 시간대는 프로세스가 기억한다. 기억이 없는 채로 읽지 못하는 때다
        monkeypatch.setattr(day_module, "_zones", {})
        for lane, side in itertools.product(ORDERS, ("buy", "sell")):
            before, *_ = await made.ask(lane, side)
            assert before == old_today(moment).isoformat() == "2026-07-16"
    day_module.account_zone("Test/Unreadable-2")
    assert [r.args for r in caplog.records] == [
        ("Pacific/Pitcairn",),
        ("Test/Unreadable-2",),
    ]


@pytest.mark.parametrize("name", [BROKEN, "", "../etc/passwd"])
def test_a_name_that_is_not_iana_adds_no_warning(
    caplog: pytest.LogCaptureFixture, name: str
) -> None:
    day_module.account_zone(name)
    assert caplog.records == []


def test_a_scheduler_without_a_timezone_is_not_made() -> None:
    with pytest.raises(TypeError, match="zone"):
        DailyReportScheduler(  # type: ignore[call-arg]
            AsyncMock(), AsyncMock(), AsyncMock(), EventBus(), account_id=ACCT
        )


def test_a_time_without_a_zone_has_no_day() -> None:
    with pytest.raises(ValueError):
        day_module.local_date(datetime(2026, 1, 2), day_module.account_zone(SEOUL))


# ── 하루의 셈이 실패하면 거부된다 ──


class TestAFailedDayRefuses:
    @pytest.mark.parametrize("side", ["buy", "sell"])
    @pytest.mark.parametrize(
        ("lane", "reason"), [("modify", MODIFY_ERROR), ("new", NEW_ERROR)]
    )
    async def test_the_clock_of_the_day_fails(
        self, monkeypatch: pytest.MonkeyPatch, lane: str, side: str, reason: str
    ) -> None:
        """엔진이 읽는 시계만 예외를 낸다. 판정 없이 지나가지 않고 한 번 거부된다."""
        made = Asked(account())
        calls = []

        def broken(tz: Any) -> datetime:
            calls.append(tz)
            raise RuntimeError("no day")

        monkeypatch.setattr(engine_module, "clock", SimpleNamespace(now=broken))
        event = ORDERS[lane](side)
        await made.bus.publish(event)
        assert len(calls) == 1
        assert (made.passed, made.refused) == ([], [reason])
        assert (made.treasury.before, made.trades.windows) == ([], [])
        assert getattr(event, "_consumed", False) is (lane == "modify")

    @pytest.mark.parametrize("part", ["day_zone", "local_date", "day_bounds"])
    @pytest.mark.parametrize("side", ["buy", "sell"])
    @pytest.mark.parametrize(
        ("lane", "reason"), [("modify", MODIFY_ERROR), ("new", NEW_ERROR)]
    )
    async def test_each_function_of_the_day_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        lane: str,
        side: str,
        reason: str,
        part: str,
    ) -> None:
        made = Asked(account())
        calls = []

        def broken(*args: Any) -> Any:
            calls.append(args)
            raise OSError("no day")

        monkeypatch.setattr(engine_module, part, broken)
        await made.bus.publish(ORDERS[lane](side))
        assert len(calls) == 1
        assert (made.passed, made.refused) == ([], [reason])

    @pytest.mark.parametrize("lane", list(ORDERS))
    async def test_an_unreadable_account_is_refused_before_the_day(
        self, lane: str
    ) -> None:
        accounts = SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("no row")))
        made = Asked(account(), accounts)
        await made.bus.publish(ORDERS[lane]("buy"))
        [reason] = made.refused
        assert "account_status_unavailable" in reason
        assert (made.passed, made.treasury.before, made.trades.windows) == ([], [], [])


# ── 뉴욕의 계좌 ──


def new_york(close: str = "20:00") -> Any:
    return account("mock", NEW_YORK, close=close)


SEASONS = {
    # (전날의 행, 한국 자정의 15분 앞, 15분 뒤, 판정, 다음 현지 날의 00:30)
    "winter": (
        "2026-01-13",
        "2026-01-14T14:45",
        "2026-01-14T15:15",
        "2026-01-14T15:30",
        "2026-01-15T05:30",
        "2026-01-14",
    ),
    "summer": (
        "2026-07-14",
        "2026-07-15T14:45",
        "2026-07-15T15:15",
        "2026-07-15T15:30",
        "2026-07-16T04:30",
        "2026-07-15",
    ),
}


class TestNewYork:
    @pytest.mark.parametrize("season", list(SEASONS))
    async def test_one_day_over_the_korean_midnight_is_one_window(
        self, tmp_path: Path, season: str
    ) -> None:
        """한국의 자정의 앞뒤로 3퍼센트씩 잃으면 6퍼센트로 거부된다."""
        before, first, second, at, *_ = SEASONS[season]
        manual = ManualClock(utc(at))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", new_york()) as made:
                await made.snapshot(before, 1_000_000.0)
                await made.lose(30_000.0, utc(first))
                await made.lose(30_000.0, utc(second))
                for lane in ORDERS:
                    context = await made.judge(lane)
                    assert context.daily_pnl == -60_000.0
                    assert context.prev_day_total_asset == 1_000_000.0
                    [reason] = made.refused
                    assert "Daily loss limit exceeded: 6.00% > 5.00%" in reason
                    await made.judge(lane, "sell")
                    assert made.refused == []
                start, end = old_pnl_window(old_today(utc(at)))
                old = await made.trades.get_realized_pnl(
                    account_id=ACCT, start=start, end=end
                )
        assert old == -30_000.0, "옛 산식으로는 3퍼센트라 통과했다"

    @pytest.mark.parametrize("season", list(SEASONS))
    async def test_the_local_midnight_starts_a_new_day(
        self, tmp_path: Path, season: str
    ) -> None:
        before, first, second, _, tomorrow, day = SEASONS[season]
        manual = ManualClock(utc(tomorrow))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", new_york()) as made:
                await made.snapshot(before, 1_000_000.0)
                await made.snapshot(day, 940_000.0)
                await made.lose(30_000.0, utc(first))
                await made.lose(30_000.0, utc(second))
                for lane in ORDERS:
                    context = await made.judge(lane)
                    assert made.refused == []
                    assert context.daily_pnl == 0.0
                    assert context.prev_day_total_asset == 940_000.0

    @pytest.mark.parametrize(
        ("day", "start", "end", "hours"),
        [
            ("2026-03-08", "2026-03-08T05:00", "2026-03-09T04:00", 23),
            ("2026-11-01", "2026-11-01T04:00", "2026-11-02T05:00", 25),
            ("2026-01-14", "2026-01-14T05:00", "2026-01-15T05:00", 24),
        ],
    )
    async def test_the_length_of_the_day(
        self, tmp_path: Path, day: str, start: str, end: str, hours: int
    ) -> None:
        """하루의 처음과 끝의 체결은 그 날에 한 번만 센다. 이웃한 날의 것은 빠진다."""
        first, after = utc(start), utc(end)
        assert after - first == timedelta(hours=hours)
        with clock.use_clock(ManualClock(first)):
            async with books(tmp_path / "a.db", new_york()) as made:
                for amount, at in (
                    (1.0, first - TICK),
                    (2.0, first),
                    (4.0, after - TICK),
                    (8.0, after),
                ):
                    await made.lose(amount, at)
                got = {}
                for name, at in (
                    ("before", first - TICK),
                    ("first", first),
                    ("last", after - TICK),
                    ("after", after),
                ):
                    with clock.use_clock(ManualClock(at)):
                        for lane in ORDERS:
                            context = await made.judge(lane)
                            got[name, lane] = context.daily_pnl
                await made.scheduler.run_once(date.fromisoformat(day))
        expected = {"before": -1.0, "first": -6.0, "last": -6.0, "after": -8.0}
        assert got == {(n, lane): v for n, v in expected.items() for lane in ORDERS}
        [report], [notice] = made.reports, made.notices
        # 판 것 둘과, 뒤의 둘을 판 것보다 한 시간 앞에 산 것 둘이다
        assert (report.report_date, report.trade_count) == (day, 4)
        assert "실현 손익: -$6.00" in notice.message

    @pytest.mark.parametrize(
        ("start", "woke", "delays"),
        [
            (
                "2026-03-06T17:00",
                [
                    "2026-03-07T01:30",
                    "2026-03-08T01:30",
                    "2026-03-09T00:30",
                    "2026-03-10T00:30",
                    "2026-03-11T00:30",
                ],
                [8.5, 24, 23, 24, 24],
            ),
            (
                "2026-10-30T16:00",
                [
                    "2026-10-31T00:30",
                    "2026-11-01T00:30",
                    "2026-11-02T01:30",
                    "2026-11-03T01:30",
                    "2026-11-04T01:30",
                ],
                [8.5, 24, 25, 24, 24],
            ),
        ],
        ids=["spring", "autumn"],
    )
    async def test_five_days_of_reports_over_a_clock_change(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        start: str,
        woke: list[str],
        delays: list[float],
    ) -> None:
        """마감 ``20:00``. 늘 현지 ``20:30`` 에 돌고 같은 날을 두 번 보고하지 않는다."""
        manual = ManualClock(utc(start))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", new_york()) as made:
                waits = Waits(monkeypatch, manual)
                await waits.loop(made.scheduler, 5)
        assert waits.woke == [utc(at) for at in woke]
        assert waits.delays == [hours * 3600.0 for hours in delays]
        first = date.fromisoformat(start[:10])
        assert [e.report_date for e in made.reports] == [
            (first + n * DAY).isoformat() for n in range(5)
        ]

    @pytest.mark.parametrize(
        ("close", "start", "woke", "days"),
        [
            (
                "23:59",
                "2026-01-14T17:00",
                ["2026-01-15T05:29", "2026-01-16T05:29"],
                ["2026-01-14", "2026-01-15"],
            ),
            # 02:30 은 2026-03-08 에 없다
            (
                "02:00",
                "2026-03-07T08:00",
                ["2026-03-08T07:30", "2026-03-09T06:30", "2026-03-10T06:30"],
                ["2026-03-08", "2026-03-09", "2026-03-10"],
            ),
            # 01:30 은 2026-11-01 에 두 번 온다
            (
                "01:00",
                "2026-10-31T06:00",
                ["2026-11-01T05:30", "2026-11-02T06:30", "2026-11-03T06:30"],
                ["2026-11-01", "2026-11-02", "2026-11-03"],
            ),
            # 두 번째 01:10 에 뜬다. 그 날의 첫 01:30 은 지났다
            (
                "01:00",
                "2026-11-01T06:10",
                ["2026-11-02T06:30", "2026-11-03T06:30"],
                ["2026-11-02", "2026-11-03"],
            ),
        ],
        ids=["after-midnight", "missing-time", "repeated-time", "second-pass"],
    )
    async def test_the_run_of_unusual_closes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        close: str,
        start: str,
        woke: list[str],
        days: list[str],
    ) -> None:
        manual = ManualClock(utc(start))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", new_york(close)) as made:
                waits = Waits(monkeypatch, manual)
                await waits.loop(made.scheduler, len(woke))
        assert waits.woke == [utc(at) for at in woke]
        assert [e.report_date for e in made.reports] == days

    async def test_the_reported_row_is_the_next_days_denominator(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """실제 루프가 남긴 행을 다음 날의 새 주문과 정정이 분모로 읽는다. 사흘."""
        manual = ManualClock(utc("2026-03-07T17:00"))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", new_york()) as made:
                waits = Waits(monkeypatch, manual)
                for turn in range(3):
                    made.treasury._eval_amount = 1_000_000.0 + turn
                    await waits.loop(made.scheduler, 1)
                    # 보고가 돈 저녁에는 아직 그 앞의 날의 행이다
                    evening = await made.judge("new")
                    assert evening.prev_day_total_asset == (
                        1_000_000.0 + turn - 1 if turn else 0.0
                    )
                    manual.advance(12 * 3600.0)
                    await made.lose(60_000.0, clock.now(UTC))
                    for lane in ORDERS:
                        context = await made.judge(lane)
                        assert context.prev_day_total_asset == 1_000_000.0 + turn
                        assert context.daily_pnl == -60_000.0
                        [reason] = made.refused
                        assert "Daily loss limit exceeded" in reason
                    manual.advance(3600.0)
                rows = [
                    (r["snapshot_date"], r["total_asset"]) for r in await made.rows()
                ]
        assert rows == [
            ("2026-03-07", 1_000_000.0),
            ("2026-03-08", 1_000_001.0),
            ("2026-03-09", 1_000_002.0),
        ]


# ── 조립: 스케줄러와 엔진이 같은 날을 쓴다 ──


def _hours(start: str, days: int) -> list[datetime]:
    first = utc(start)
    return [first + timedelta(hours=n) for n in range(24 * days)]


MOMENTS = [
    *_hours("2026-03-05T00:00", 7),
    *_hours("2026-07-13T00:00", 7),
    *_hours("2026-10-29T00:00", 7),
    *(
        utc(midnight) + tick
        for midnight in (
            "2026-07-15T15:00",
            "2026-07-15T04:00",
            "2026-03-08T05:00",
            "2026-03-09T04:00",
            "2026-11-01T04:00",
            "2026-11-02T05:00",
        )
        for tick in (-TICK, 0 * TICK, TICK)
    ),
]
ASSEMBLED = {
    "seoul": (SEOUL, SEOUL, SEOUL),
    "new-york": (NEW_YORK, NEW_YORK, NEW_YORK),
    "alias": ("ROK", "ROK", SEOUL),
    "broken": (BROKEN, "KST", SEOUL),
}


class TestAssembly:
    @pytest.mark.parametrize("key", list(ASSEMBLED))
    async def test_the_report_and_the_limit_use_the_same_day(
        self, caplog: pytest.LogCaptureFixture, key: str
    ) -> None:
        """실제 배선이 만든 스케줄러와 실제 엔진. 세 주의 모든 시와 자정의 앞뒤."""
        stored, named, real = ASSEMBLED[key]
        given = account("test", stored)
        windows: list[tuple[str, str]] = []
        reported: list[str] = []

        async def get_trades(*, from_date: Any, to_date: Any, **_: Any) -> list[Any]:
            windows.append((asked(from_date), asked(to_date)))
            return []

        services = main_module.Services(
            eventbus=SimpleNamespace(publish=_recording(reported)),  # type: ignore[arg-type]
            account_service=SimpleNamespace(list=AsyncMock(return_value=[given])),
            trade_recorder=SimpleNamespace(get_trades=get_trades),
        )
        caplog.set_level("INFO", logger="ante.trade.daily_report")
        await main_module._init_daily_report_scheduler(services)
        scheduler = services.daily_report_schedulers[ACCT]
        assert scheduler._task is not None and not scheduler._task.done()
        await scheduler.stop()
        [line] = [m for m in caplog.messages if "DailyReportScheduler start" in m]
        assert line.endswith(f"report_time: 16:00 {named})")

        made = Asked(given)
        wrong = []
        for moment in MOMENTS:
            with clock.use_clock(ManualClock(moment)):
                await scheduler.run_once()
                got = {await made.ask(lane, "buy") for lane in ORDERS}
            today = moment.astimezone(ZoneInfo(real)).date().isoformat()
            [(before, start, end)] = got
            last = asked(utc(end[:-6]) - TICK)
            if (reported.pop(), before, windows.pop()) != (today, today, (start, last)):
                wrong.append(moment)
        assert wrong == []

    @pytest.mark.parametrize("key", list(ROWS))
    async def test_every_stored_mismatch_still_gets_its_report(
        self, tmp_path: Path, key: str
    ) -> None:
        """어긋난 채 저장된 계좌의 표의 줄마다 스케줄러가 시작한다."""
        given = account("kis-domestic")
        given.exchange, given.currency, given.timezone = ROWS[key][0][1:]
        async with books(tmp_path / "a.db", given) as made:
            task = made.scheduler._task
            assert task is not None and not task.done()

    @pytest.mark.parametrize(
        ("zone", "day", "start", "end"),
        [
            ("Asia/Kolkata", "2026-07-15", "2026-07-14T18:30", "2026-07-15T18:30"),
            ("Asia/Kathmandu", "2026-07-15", "2026-07-14T18:15", "2026-07-15T18:15"),
        ],
    )
    async def test_a_zone_that_is_not_on_the_hour(
        self, zone: str, day: str, start: str, end: str
    ) -> None:
        """30분과 45분 단위의 시간대의 하루의 경계."""
        made = Asked(account("mock", zone))
        for moment, inside in (
            (utc(start) - TICK, False),
            (utc(start), True),
            (utc(end) - TICK, True),
            (utc(end), False),
        ):
            for lane in ORDERS:
                with clock.use_clock(ManualClock(moment)):
                    got = await made.ask(lane, "buy")
                assert (got == (day, asked(utc(start)), asked(utc(end)))) is inside

    @pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["seoul", "new-york"])
    async def test_two_accounts_keep_their_own_day(
        self, monkeypatch: pytest.MonkeyPatch, order: tuple[int, int]
    ) -> None:
        """한 조립의 두 계좌가 제 시간대와 제 마감의 보고와 제 한도의 하루를 쓴다."""
        seoul = account("test", SEOUL, close="15:30")
        york = account("mock", NEW_YORK, close="20:00")
        seoul.account_id, york.account_id = "in-seoul", "in-york"
        both = [(seoul, york)[n] for n in order]
        reported: list[str] = []
        services = main_module.Services(
            eventbus=SimpleNamespace(publish=_recording(reported)),  # type: ignore[arg-type]
            account_service=SimpleNamespace(list=AsyncMock(return_value=both)),
            trade_recorder=AsyncMock(get_trades=AsyncMock(return_value=[])),
        )
        await main_module._init_daily_report_scheduler(services)
        schedulers = services.daily_report_schedulers
        try:
            got = {}
            for account_id, scheduler in schedulers.items():
                manual = ManualClock(utc("2026-07-15T03:00"))
                waits = Waits(monkeypatch, manual)
                with clock.use_clock(manual):
                    await waits.loop(scheduler, 2)
                got[account_id] = (waits.woke, reported[-2:])
        finally:
            for scheduler in schedulers.values():
                await scheduler.stop()
        assert got == {
            "in-seoul": (
                [utc("2026-07-15T07:00"), utc("2026-07-16T07:00")],
                ["2026-07-15", "2026-07-16"],
            ),
            "in-york": (
                [utc("2026-07-16T00:30"), utc("2026-07-17T00:30")],
                ["2026-07-15", "2026-07-16"],
            ),
        }

        bus = EventBus()
        engines = [Asked(given, bus=bus) for given in both]
        days = {}
        with clock.use_clock(ManualClock(utc("2026-07-15T15:30"))):
            for made in engines:
                for lane in ORDERS:
                    days[made.account_id, lane] = await made.ask(lane, "buy")
        for lane in ORDERS:
            assert days["in-seoul", lane] == (
                "2026-07-16",
                "2026-07-15T15:00:00+00:00",
                "2026-07-16T15:00:00+00:00",
            )
            assert days["in-york", lane] == (
                "2026-07-15",
                "2026-07-15T04:00:00+00:00",
                "2026-07-16T04:00:00+00:00",
            )


# ── 어긋난 채 저장된 실제 시장의 계좌 ──


STORED = {"fits": SEOUL, "new-york": NEW_YORK, "alias": "ROK", "broken": BROKEN}


class TestStoredMismatch:
    @pytest.mark.parametrize("stored", list(STORED.values()), ids=list(STORED))
    async def test_the_day_is_the_one_of_the_broker_type(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str
    ) -> None:
        """저장된 시간대와 무관하게 보고와 행과 한도의 하루가 한국 시각의 것이다."""
        manual = ManualClock(utc("2026-07-15T00:00"))
        given = account("kis-domestic")
        given.timezone = stored
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", given) as made:
                assert made.account.timezone == stored
                made.treasury._eval_amount = 1_000_000.0
                waits = Waits(monkeypatch, manual)
                await waits.loop(made.scheduler, 1)
                assert waits.woke == [utc("2026-07-15T07:00")]
                assert [r["snapshot_date"] for r in await made.rows()] == ["2026-07-15"]
                asset = (await made.rows())[0]["total_asset"]
                # 한국의 어제와 오늘의 손실. 뉴욕으로는 둘 다 2026-07-15 의 것이다
                await made.lose(30_000.0, utc("2026-07-15T14:00"))
                await made.lose(20_000.0, utc("2026-07-15T16:30"))
                manual.advance(18 * 3600.0)
                for lane in ORDERS:
                    context = await made.judge(lane)
                    assert context.daily_pnl == -20_000.0
                    assert context.prev_day_total_asset == asset > 0
                    assert context.timezone == stored

    @pytest.mark.parametrize(
        ("stored", "refused"),
        [(SEOUL, False), ("ROK", False), (NEW_YORK, True), (BROKEN, True)],
        ids=["fits", "alias", "new-york", "broken"],
    )
    async def test_the_trading_hours_still_read_the_stored_timezone(
        self, stored: str, refused: bool
    ) -> None:
        """한국의 10시, 뉴욕의 21시다."""
        given = account("kis-domestic", close="15:30")
        given.timezone, given.trading_hours_start = stored, "09:00"
        made = Asked(given)
        made.engine.add_account_rule(TradingHoursRule("hours", {}))
        with clock.use_clock(ManualClock(utc("2026-07-15T01:00"))):
            for lane in ORDERS:
                made.refused.clear()
                await made.bus.publish(ORDERS[lane]("buy"))
                assert bool(made.refused) is refused, made.refused

    @pytest.mark.parametrize("broker_type", [*BROKER_PRESETS, "no-such-type"])
    def test_the_real_market_types_are_those_of_the_pairing(
        self, broker_type: str
    ) -> None:
        """프리셋의 하루를 쓰는 타입과, 시간대의 짝을 보는 타입이 같다."""
        given = account("mock", SANTIAGO)
        given.broker_type = broker_type
        paired = bool(_broker_mismatches(broker_type, {"timezone": SANTIAGO}))
        own = {"kis-domestic": SEOUL, "kis-overseas": NEW_YORK}
        assert paired is (broker_type in own)
        assert str(day_zone(given)) == own.get(broker_type, SANTIAGO)

    async def test_a_new_real_market_type_uses_its_own_preset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """임시로 끼운 미국 시장의 타입. 한국 시각으로 저장된 계좌도 뉴욕의 하루다."""
        monkeypatch.setitem(
            BROKER_PRESETS,
            "temp-us",
            dataclasses.replace(
                BROKER_PRESETS["kis-domestic"],
                exchange="US",
                currency="USD",
                timezone=NEW_YORK,
                required_credentials=[],
            ),
        )
        # 레지스트리에 없는 타입의 가상 계좌는 어떤 유형도 받지 않아 룰까지 못 간다
        monkeypatch.setitem(BROKER_REGISTRY, "temp-us", BROKER_REGISTRY["test"])
        given = account("temp-us", SEOUL, close="20:00")
        manual = ManualClock(utc("2026-07-15T17:00"))
        with clock.use_clock(manual):
            async with books(tmp_path / "a.db", given) as made:
                assert made.account.timezone == SEOUL
                made.treasury._eval_amount = 1_000_000.0
                waits = Waits(monkeypatch, manual)
                await waits.loop(made.scheduler, 1)
                assert waits.woke == [utc("2026-07-16T00:30")]
                [row] = await made.rows()
                assert row["snapshot_date"] == "2026-07-15"
                # 한국의 오늘(07-17)이면 분모로 고를 행이다
                await made.snapshot("2026-07-16", 5.0)
                # 뉴욕의 어제, 뉴욕의 오늘이자 한국의 어제, 둘 다 오늘
                await made.lose(40_000.0, utc("2026-07-16T02:00"))
                await made.lose(20_000.0, utc("2026-07-16T14:00"))
                await made.lose(10_000.0, utc("2026-07-16T16:30"))
                manual.advance(16.5 * 3600.0)
                for lane in ORDERS:
                    context = await made.judge(lane)
                    assert context.daily_pnl == -30_000.0
                    assert context.prev_day_total_asset == row["total_asset"] > 5.0

                fresh = account("temp-us", SEOUL)
                fresh.account_id, fresh.exchange, fresh.currency = "acc-2", "US", "USD"
                with pytest.raises(AccountBrokerMismatchError, match="timezone"):
                    await made.accounts.create(fresh)
                fresh.timezone = NEW_YORK
                await made.accounts.create(fresh)


# ── 시간대를 고친 계좌 ──


async def test_repairing_the_timezone_keeps_the_stored_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """남은 행의 날짜와 값은 그대로다. 고친 뒤 첫 하루의 분모는 하루 앞의 행이고,
    같은 날짜의 보고가 다시 돌면 그 행을 덮는다."""
    path = tmp_path / "a.db"
    manual = ManualClock(utc("2026-01-05T00:00"))
    with clock.use_clock(manual):
        async with books(path, account("test", SEOUL, close="23:59")) as made:
            waits = Waits(monkeypatch, manual)
            for turn in range(3):
                made.treasury._eval_amount = 1_000.0 + turn
                await waits.loop(made.scheduler, 1)
            left = await made.rows()
        assert [(r["snapshot_date"], r["total_asset"]) for r in left] == [
            ("2026-01-05", 1_000.0),
            ("2026-01-06", 1_001.0),
            ("2026-01-07", 1_002.0),
        ]

        db = Database(str(path))
        await db.connect()
        try:
            await (await load(db)).repair_timezone(ACCT, NEW_YORK)
        finally:
            await db.close()

        async with books(path, None) as made:
            assert made.account.timezone == NEW_YORK
            assert await made.rows() == left
            # 뉴욕의 2026-01-07 10:29 다. 가장 최근의 행이 오늘의 날짜를 달고 있다
            for lane in ORDERS:
                assert (await made.judge(lane)).prev_day_total_asset == 1_001.0
            made.treasury._eval_amount = 2_000.0
            waits = Waits(monkeypatch, manual)
            await waits.loop(made.scheduler, 1)
            assert waits.woke == [utc("2026-01-08T05:29")]
            assert [e.report_date for e in made.reports] == ["2026-01-07"]
            *kept, last = await made.rows()
            assert kept == left[:2]
            assert (last["snapshot_date"], last["total_asset"]) == (
                "2026-01-07",
                2_000.0,
            )
            for lane in ORDERS:
                assert (await made.judge(lane)).prev_day_total_asset == 2_000.0


async def test_the_first_report_after_a_repair_mixes_the_fills_between_two_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """어제의 행과 새 하루의 시작 사이의 체결이 ``daily_pnl`` 에 섞인다."""
    path = tmp_path / "a.db"
    manual = ManualClock(utc("2026-01-06T00:00"))
    with clock.use_clock(manual):
        async with books(path, account("test", SEOUL, close="23:59")) as made:
            made.treasury._eval_amount = 1_000.0
            await Waits(monkeypatch, manual).loop(made.scheduler, 1)
            # 한국의 2026-01-07 이자 뉴욕의 2026-01-06 이다. 값이 그대로인 매수다
            await made.fill("buy", utc("2026-01-06T20:00"), 100.0, 3.0)
            await made.accounts.repair_timezone(ACCT, NEW_YORK)

        manual.advance(24 * 3600.0)
        async with books(path, None) as made:
            made.treasury._eval_amount = 1_300.0
            await Waits(monkeypatch, manual).loop(made.scheduler, 1)
            [report] = made.reports
            assert (report.report_date, report.trade_count) == ("2026-01-07", 0)
            assert (report.net_trade_amount, report.daily_pnl) == (0.0, 300.0)
            for lane in ORDERS:
                assert (await made.judge(lane)).daily_pnl == 0.0


async def test_the_timezone_stays_while_the_server_runs(tmp_path: Path) -> None:
    async with books(tmp_path / "a.db", account()) as made:
        made.accounts.mark_runtime_started()
        with pytest.raises(AccountStructuralChangeRequiresStoppedServerError):
            await made.accounts.repair_timezone(ACCT, NEW_YORK)
        assert (await made.accounts.get(ACCT)).timezone == SEOUL
        row = await made.db.fetch_one("SELECT timezone FROM accounts")
        assert row is not None and row["timezone"] == SEOUL
