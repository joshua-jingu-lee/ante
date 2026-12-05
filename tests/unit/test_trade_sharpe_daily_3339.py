"""운용 성과의 샤프 비율은 백테스트와 같은 정의다 (#3339).

스펙: `docs/specs/trade/03-04-performance-tracker.md` 「샤프 비율」.
곡선은 시작 자본의 점에서 출발해 KST 날마다 누적 실현 손익을 더한 점이고,
날의 집합은 시각이 있는 체결의 KST 날짜의 처음~끝의 평일과 체결이 있는 날이다.
같은 곡선을 손으로 만들어 백테스트와 같은 함수(``daily_sharpe_ratio``)에 넣은
값과 직접 비교한다. 실제 SQLite에 체결과 실현 손익을 넣는다.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from ante.core.database import Database
from ante.core.sharpe import daily_sharpe_ratio
from ante.trade.performance import PerformanceTracker
from ante.trade.position import POSITION_SCHEMA
from ante.trade.recorder import TRADE_SCHEMA

KST = timezone(timedelta(hours=9))
ACCT = "test"
BOT = "bot-s"
CAPITAL = 10_000_000.0
BUDGETS = {BOT: CAPITAL}
REPRO_PNL = [-500.0, 1000.0, 1000.0] * 10
OLD_REPRO_VALUE = 0.6952215940


def _kst_ts(day: date, hour: int = 10, minute: int = 0) -> str:
    return (
        datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)
        .astimezone(UTC)
        .isoformat()
    )


def _weekdays(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _curve(
    capital: float, days: list[date], pnl_by_day: dict[date, float]
) -> list[float]:
    equities = [capital]
    total = 0.0
    for day in days:
        total += pnl_by_day.get(day, 0.0)
        equities.append(capital + total)
    return equities


def _sum_by_day(rows: Iterable[tuple[date, float]]) -> dict[date, float]:
    out: dict[date, float] = {}
    for day, pnl in rows:
        out[day] = out.get(day, 0.0) + pnl
    return out


@pytest.fixture
async def db(tmp_path: Path) -> Any:
    database = Database(str(tmp_path / "sharpe.db"))
    await database.connect()
    await database.execute_script(TRADE_SCHEMA)
    await database.execute_script(POSITION_SCHEMA)
    try:
        yield database
    finally:
        await database.close()


class _Seeder:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._n = 0

    async def trade(self, side: str, ts: str | None, pnl: float = 0.0) -> None:
        self._n += 1
        trade_id = f"t-{self._n:04d}"
        await self._db.execute(
            """INSERT INTO trades
               (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
                status, timestamp, account_id)
               VALUES (?, ?, 's_v1', '000001', ?, 1, 1000, 'filled', ?, ?)""",
            (trade_id, BOT, side, ts, ACCT),
        )
        if side == "sell":
            await self._db.execute(
                """INSERT INTO position_history
                   (bot_id, symbol, action, quantity, price, pnl, timestamp,
                    account_id, trade_id)
                   VALUES (?, '000001', 'sell', 1, 1000, ?, ?, ?, ?)""",
                (BOT, pnl, ts or "", ACCT, trade_id),
            )

    async def sells_on(self, rows: Iterable[tuple[date, float]]) -> None:
        for day, pnl in rows:
            await self.trade("sell", _kst_ts(day), pnl)


async def _sharpe(db: Database, budgets: dict[str, float] | None = BUDGETS) -> Any:
    metrics = await PerformanceTracker(db).calculate(
        account_id=ACCT, allocated_budgets=budgets
    )
    return metrics.sharpe_ratio


_MON = date(2026, 11, 2)


def _varied_rows(days: list[date], per_day: int) -> list[tuple[date, float]]:
    pattern = [1500.0, -500.0, 2000.0, 700.0, -1200.0, 2500.0, 300.0]
    rows: list[tuple[date, float]] = []
    i = 0
    for day in days:
        for _ in range(per_day):
            rows.append((day, pattern[i % len(pattern)] * (1 + i % 3)))
            i += 1
    return rows


async def test_value_is_the_common_function_on_the_daily_curve(db: Database) -> None:
    days = _weekdays(_MON, 10)
    rows = _varied_rows(days, 3)
    await _Seeder(db).sells_on(rows)

    expected = daily_sharpe_ratio(_curve(CAPITAL, days, _sum_by_day(rows)))

    assert expected is not None
    assert await _sharpe(db) == pytest.approx(expected, rel=1e-12)


async def test_issue_repro_follows_the_new_definition(db: Database) -> None:
    days = _weekdays(_MON, 30)
    rows = list(zip(days, REPRO_PNL, strict=True))
    await _Seeder(db).sells_on(rows)

    expected = daily_sharpe_ratio(_curve(CAPITAL, days, _sum_by_day(rows)))
    value = await _sharpe(db)

    assert expected is not None
    assert value == pytest.approx(expected, rel=1e-12)
    assert abs(value - OLD_REPRO_VALUE) > 0.1


async def test_starting_capital_changes_the_value(db: Database) -> None:
    days = _weekdays(_MON, 30)
    await _Seeder(db).sells_on(zip(days, REPRO_PNL, strict=True))

    small = await _sharpe(db, {BOT: 1_000_000.0})
    large = await _sharpe(db, {BOT: 20_000_000.0})

    assert small is not None and large is not None
    assert small != pytest.approx(large, rel=1e-6)


@pytest.mark.parametrize(
    "budgets",
    [None, {}, {"other-bot": CAPITAL}, {BOT: 0.0}],
    ids=["no-budgets", "empty", "bot-missing", "zero-sum"],
)
async def test_no_starting_capital_gives_none(
    db: Database, budgets: dict[str, float] | None
) -> None:
    days = _weekdays(_MON, 10)
    await _Seeder(db).sells_on(
        (day, 1000.0 + 300.0 * k) for k in range(3) for day in days
    )

    metrics = await PerformanceTracker(db).calculate(
        account_id=ACCT, allocated_budgets=budgets
    )

    assert metrics.total_trades == 30
    assert metrics.max_drawdown is None
    assert metrics.sharpe_ratio is None


async def test_weekday_gaps_are_zero_return_days_and_weekend_trades_count(
    db: Database,
) -> None:
    weeks = 3
    sell_days: list[date] = []
    for w in range(weeks):
        monday = _MON + timedelta(days=7 * w)
        sell_days += [monday, monday + timedelta(days=2), monday + timedelta(days=4)]
    saturday = _MON + timedelta(days=5)
    rows = _varied_rows(sell_days, 4)
    rows.append((saturday, 4000.0))
    await _Seeder(db).sells_on(rows)
    first, last = sell_days[0], sell_days[-1]
    span = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    expected_days = [d for d in span if d.weekday() < 5 or d == saturday]
    by_day = _sum_by_day(rows)

    expected = daily_sharpe_ratio(_curve(CAPITAL, expected_days, by_day))
    only_sell_days = daily_sharpe_ratio(_curve(CAPITAL, sorted(by_day), by_day))
    all_calendar_days = daily_sharpe_ratio(_curve(CAPITAL, span, by_day))
    value = await _sharpe(db)

    assert len(rows) >= 30
    assert expected is not None
    assert value == pytest.approx(expected, rel=1e-12)
    assert value != pytest.approx(only_sell_days, rel=1e-6)
    assert value != pytest.approx(all_calendar_days, rel=1e-6)


async def test_buy_days_extend_the_range(db: Database) -> None:
    days = _weekdays(_MON, 10)
    rows = _varied_rows(days, 3)
    seeder = _Seeder(db)
    before = _MON - timedelta(days=7)
    await seeder.trade("buy", _kst_ts(before))
    await seeder.sells_on(rows)
    curve_days = _weekdays(before, 5) + days

    expected = daily_sharpe_ratio(_curve(CAPITAL, curve_days, _sum_by_day(rows)))

    assert await _sharpe(db) == pytest.approx(expected, rel=1e-12)


async def test_kst_midnight_splits_days(db: Database) -> None:
    days = _weekdays(_MON, 10)
    rows = _varied_rows(days, 3)
    seeder = _Seeder(db)
    await seeder.sells_on(rows)
    late = date(2026, 11, 17)
    await seeder.trade(
        "sell",
        datetime(2026, 11, 17, 14, 59, 59, 999_000, tzinfo=UTC).isoformat(),
        5000.0,
    )
    await seeder.trade(
        "sell", datetime(2026, 11, 17, 15, 0, 0, tzinfo=UTC).isoformat(), -3000.0
    )
    next_day = late + timedelta(days=1)
    gap = late - timedelta(days=1)
    by_day = _sum_by_day([*rows, (late, 5000.0), (next_day, -3000.0)])
    curve_days = [*days, gap, late, next_day]

    expected = daily_sharpe_ratio(_curve(CAPITAL, curve_days, by_day))
    same_day = daily_sharpe_ratio(
        _curve(CAPITAL, [*days, gap, late], _sum_by_day([*rows, (late, 2000.0)]))
    )

    assert await _sharpe(db) == pytest.approx(expected, rel=1e-12)
    assert expected != pytest.approx(same_day, rel=1e-6)


async def test_fewer_than_30_sells_gives_none(db: Database) -> None:
    days = _weekdays(_MON, 10)
    await _Seeder(db).sells_on(_varied_rows(days, 3)[:29])

    assert await _sharpe(db) is None


async def test_all_zero_pnl_gives_none(db: Database) -> None:
    await _Seeder(db).sells_on((day, 0.0) for day in _weekdays(_MON, 30))

    assert await _sharpe(db) is None


async def test_sell_without_timestamp_gives_none(db: Database) -> None:
    seeder = _Seeder(db)
    await seeder.sells_on(_varied_rows(_weekdays(_MON, 10), 3))
    await seeder.trade("sell", None, 1000.0)

    assert await _sharpe(db) is None


async def test_buy_without_timestamp_is_left_out_of_the_range(db: Database) -> None:
    days = _weekdays(_MON, 10)
    rows = _varied_rows(days, 3)
    seeder = _Seeder(db)
    await seeder.trade("buy", None)
    await seeder.sells_on(rows)

    expected = daily_sharpe_ratio(_curve(CAPITAL, days, _sum_by_day(rows)))

    assert expected is not None
    assert await _sharpe(db) == pytest.approx(expected, rel=1e-12)
