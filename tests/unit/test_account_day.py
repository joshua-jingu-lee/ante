"""일일 보고, 스냅샷, 일일 손실 한도가 계좌의 하루를 쓴다 (#3900).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. 틀과 고치기 전의 산식의 사본은
``_account_day`` 에 있다. 기대의 시각은 UTC 의 글로 적는다 — 같은 시간대의 두 시각의
뺄셈과 비교는 벽시계로 되므로 구현과 함께 틀릴 수 있다.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import ante.rule.engine as engine_module
from ante.core import clock
from ante.eventbus import EventBus
from ante.trade.daily_report import DailyReportScheduler, compute_report_time
from tests.conftest import ManualClock
from tests.unit._account_day import (
    ACCT,
    ORDERS,
    Asked,
    Waits,
    account,
    asked,
    books,
    old_next_run,
    old_pnl_window,
    old_today,
    old_trade_window,
    utc,
)

DAY, TICK = timedelta(days=1), timedelta(microseconds=1)
FIRST, LAST = date(2024, 1, 1), date(2037, 12, 31)
CLOSES = ("15:30", "23:29", "23:30", "23:59", "00:00")
NEW_ERROR = "OrderRequest preflight error (see logs)"
MODIFY_ERROR = "Rule evaluation error"


def every_day() -> list[date]:
    return [FIRST + timedelta(days=n) for n in range((LAST - FIRST).days + 1)]


def quiet_scheduler(**options: Any) -> DailyReportScheduler:
    """조회가 빈 스케줄러."""
    return DailyReportScheduler(
        performance_tracker=AsyncMock(),
        trade_recorder=AsyncMock(),
        position_history=AsyncMock(),
        eventbus=EventBus(),
        account_id=ACCT,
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
