"""성과 집계의 순손익은 수수료를 거래마다 한 번 뺀다 (#3382).

스펙: `docs/specs/trade/03-04-performance-tracker.md` 「PerformanceMetrics 필드」의
`net_pnl`과 「매도의 실현 손익」. 체결은 실제 SQLite 위에서
``TradeRecorder.save`` + ``PositionHistory.on_trade`` 경로로 기록하고, 이력 행이
없는 매도는 거래 테이블에 직접 넣는다(체결 경로를 지나면 이력 행이 생긴다).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ante.core.database import Database
from ante.trade.models import TradeRecord, TradeStatus
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder

KST = timezone(timedelta(hours=9))
ACCT = "acct-3382"
BOT = "bot-3382"
TS = datetime(2026, 11, 3, 10, 0, tzinfo=KST).astimezone(UTC)


@pytest.fixture
async def env(tmp_path: Path) -> Any:
    database = Database(str(tmp_path / "perf.db"))
    await database.connect()
    history = PositionHistory(database)
    await history.initialize()
    recorder = TradeRecorder(database, history)
    await recorder.initialize()
    try:
        yield database, recorder, history
    finally:
        await database.close()


async def _fill(
    env: tuple[Database, TradeRecorder, PositionHistory],
    symbol: str,
    side: str,
    quantity: float,
    price: float,
    commission: float,
    minute: int,
) -> None:
    _, recorder, history = env
    record = TradeRecord(
        trade_id=uuid4(),
        bot_id=BOT,
        strategy_id="s_v1",
        symbol=symbol,
        side=side,
        quantity=quantity,
        price=price,
        status=TradeStatus.FILLED,
        commission=commission,
        timestamp=TS + timedelta(minutes=minute),
        account_id=ACCT,
    )
    await recorder.save(record)
    await history.on_trade(record)


async def _sell_without_history(
    db: Database, price: float, commission: float, minute: int
) -> None:
    await db.execute(
        """INSERT INTO trades
           (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
            status, commission, timestamp, account_id)
           VALUES (?, ?, 's_v1', '000003', 'sell', 1, ?, 'filled', ?, ?, ?)""",
        (
            str(uuid4()),
            BOT,
            price,
            commission,
            (TS + timedelta(minutes=minute)).isoformat(),
            ACCT,
        ),
    )


async def _seed_pair(env: Any, buy_commission: float, sell_commission: float) -> None:
    await _fill(env, "000001", "buy", 1, 100.0, buy_commission, 0)
    await _fill(env, "000001", "sell", 1, 110.0, sell_commission, 1)


async def _seed_mixed(env: Any) -> None:
    await _seed_pair(env, 1.0, 2.0)
    await _fill(env, "000002", "buy", 2, 100.0, 1.0, 2)
    await _fill(env, "000002", "sell", 1, 110.0, 2.0, 3)
    await _sell_without_history(env[0], 200.0, 1.0, 4)


async def test_pair_with_commission_subtracts_each_once(env: Any) -> None:
    await _seed_pair(env, 1.0, 2.0)

    metrics = await PerformanceTracker(env[0]).calculate(account_id=ACCT)

    assert metrics.total_pnl == 8.0
    assert metrics.total_commission == 3.0
    assert metrics.net_pnl == 7.0


async def test_zero_commission_net_equals_total(env: Any) -> None:
    await _seed_pair(env, 0.0, 0.0)

    metrics = await PerformanceTracker(env[0]).calculate(account_id=ACCT)

    assert metrics.total_pnl == 10.0
    assert metrics.total_commission == 0.0
    assert metrics.net_pnl == 10.0


async def test_breakeven_history_sell_subtracts_commission_once(env: Any) -> None:
    await _fill(env, "000001", "buy", 1, 100.0, 1.0, 0)
    await _fill(env, "000001", "sell", 1, 102.0, 2.0, 1)

    rows = await env[0].fetch_all(
        "SELECT pnl FROM position_history WHERE action = 'sell'"
    )
    assert [r["pnl"] for r in rows] == [0.0]
    metrics = await PerformanceTracker(env[0]).calculate(account_id=ACCT)

    assert metrics.total_pnl == 0.0
    assert metrics.total_commission == 3.0
    assert metrics.net_pnl == -1.0


async def test_mixed_partial_unsold_and_no_history_sell(env: Any) -> None:
    await _seed_mixed(env)

    metrics = await PerformanceTracker(env[0]).calculate(account_id=ACCT)

    assert metrics.total_trades == 3
    assert metrics.winning_trades == 2
    assert metrics.losing_trades == 0
    assert metrics.total_pnl == 16.0
    assert metrics.total_commission == 7.0
    assert metrics.net_pnl == 13.0


async def test_history_pnl_summaries_and_daily_loss_value_unchanged(
    env: Any,
) -> None:
    db, _, history = env
    await _seed_mixed(env)
    tracker = PerformanceTracker(db)

    rows = await db.fetch_all(
        "SELECT symbol, pnl FROM position_history WHERE action = 'sell' ORDER BY symbol"
    )
    assert [(r["symbol"], r["pnl"]) for r in rows] == [
        ("000001", 8.0),
        ("000002", 8.0),
    ]
    positions = {
        p.symbol: p.realized_pnl
        for p in await history.get_positions(BOT, include_closed=True, account_id=ACCT)
    }
    assert positions == {"000001": 8.0, "000002": 8.0}
    day = datetime(2026, 11, 3, tzinfo=KST)
    assert (
        await tracker.get_realized_pnl(
            account_id=ACCT, start=day, end=day + timedelta(days=1)
        )
        == 16.0
    )
    for summary in (
        await tracker.get_daily_summary(account_id=ACCT),
        await tracker.get_weekly_summary(),
        await tracker.get_monthly_summary(),
    ):
        assert [(r.realized_pnl, r.trade_count) for r in summary] == [(16.0, 3)]
