"""포지션 이력 행이 없는 매도는 손익 0으로 센다 (#2586).

스펙: `docs/specs/trade/03-04-performance-tracker.md` 「매도의 실현 손익」.
성과 집계(``calculate``)와 일·주·월 요약이 같은 규칙(손익 0, 거래 수에 듦,
승도 패도 아님)으로 세는지 실제 SQLite로 확인한다. 이력 행이 있는 매도만 있는
대조군의 값은 리터럴로 고정한다.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from ante.core.database import Database
from ante.trade.performance import PerformanceTracker
from ante.trade.position import POSITION_SCHEMA
from ante.trade.recorder import TRADE_SCHEMA

KST = timezone(timedelta(hours=9))
ACCT = "acct-2586"
BOT = "bot-2586"
TS = datetime(2026, 11, 2, 10, 0, tzinfo=KST).astimezone(UTC)


async def _open(path: Path, *, with_history: bool) -> Database:
    database = Database(str(path))
    await database.connect()
    await database.execute_script(TRADE_SCHEMA)
    if with_history:
        await database.execute_script(POSITION_SCHEMA)
    return database


@pytest.fixture
async def db(tmp_path: Path) -> Any:
    database = await _open(tmp_path / "perf.db", with_history=True)
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
async def db_without_history_table(tmp_path: Path) -> Any:
    database = await _open(tmp_path / "perf_no_ph.db", with_history=False)
    try:
        yield database
    finally:
        await database.close()


async def _trade(
    db: Database,
    trade_id: str,
    side: str,
    price: float,
    commission: float,
    minute: int,
) -> None:
    await db.execute(
        """INSERT INTO trades
           (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
            status, commission, timestamp, account_id)
           VALUES (?, ?, 's_v1', '000001', ?, 1, ?, 'filled', ?, ?, ?)""",
        (
            trade_id,
            BOT,
            side,
            price,
            commission,
            (TS + timedelta(minutes=minute)).isoformat(),
            ACCT,
        ),
    )


async def _history_sell(db: Database, trade_id: str, pnl: float) -> None:
    await db.execute(
        """INSERT INTO position_history
           (bot_id, symbol, action, quantity, price, pnl, timestamp,
            account_id, trade_id)
           VALUES (?, '000001', 'sell', 1, 110, ?, ?, ?, ?)""",
        (BOT, pnl, TS.isoformat(), ACCT, trade_id),
    )


async def _seed_with_history(db: Database) -> None:
    await _trade(db, "t-buy", "buy", 100.0, 0.0, 0)
    await _trade(db, "t-sell-ph", "sell", 110.0, 1.0, 1)
    await _history_sell(db, "t-sell-ph", 9.0)


async def _seed_without_history(db: Database) -> None:
    await _trade(db, "t-sell-old-1", "sell", 200.0, 1.0, 2)
    await _trade(db, "t-sell-old-0", "sell", 200.0, 0.0, 3)


async def test_calculate_and_summaries_count_no_history_sell_alike(
    db: Database,
) -> None:
    await _seed_with_history(db)
    await _seed_without_history(db)
    tracker = PerformanceTracker(db)

    metrics = await tracker.calculate(account_id=ACCT)
    summaries = [
        await tracker.get_daily_summary(account_id=ACCT),
        await tracker.get_weekly_summary(),
        await tracker.get_monthly_summary(),
    ]

    for rows in summaries:
        assert len(rows) == 1
        assert metrics.total_pnl == sum(r.realized_pnl for r in rows)
        assert metrics.total_trades == sum(r.trade_count for r in rows)
        assert metrics.win_rate == rows[0].win_rate
    assert metrics.total_pnl == 9.0
    assert metrics.total_trades == 3
    assert metrics.winning_trades == 1
    assert metrics.losing_trades == 0
    assert metrics.total_commission == 2.0


async def test_sells_with_history_keep_their_values(db: Database) -> None:
    await _seed_with_history(db)

    metrics = await PerformanceTracker(db).calculate(account_id=ACCT)

    assert metrics.total_trades == 1
    assert metrics.winning_trades == 1
    assert metrics.losing_trades == 0
    assert metrics.win_rate == 1.0
    assert metrics.total_pnl == 9.0
    assert metrics.total_commission == 1.0
    assert metrics.net_pnl == 9.0
    assert metrics.avg_profit == 9.0
    assert metrics.avg_loss == 0.0
    assert metrics.profit_factor == float("inf")
    assert metrics.max_drawdown is None
    assert metrics.max_drawdown_amount == 0.0


async def test_missing_history_table_calculate_counts_zero_summaries_empty(
    db_without_history_table: Database,
) -> None:
    db = db_without_history_table
    await _trade(db, "t-buy", "buy", 100.0, 0.0, 0)
    await _seed_without_history(db)
    tracker = PerformanceTracker(db)

    metrics = await tracker.calculate(account_id=ACCT)

    assert metrics.total_trades == 2
    assert metrics.winning_trades == 0
    assert metrics.losing_trades == 0
    assert metrics.total_pnl == 0.0
    assert metrics.total_commission == 1.0
    assert await tracker.get_daily_summary(account_id=ACCT) == []
    assert await tracker.get_weekly_summary() == []
    assert await tracker.get_monthly_summary() == []
