"""v010: 정정한 주문의 번호의 표를 만들고, 이미 정정된 열린 주문을 옮긴다."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)

_NOW = "strftime('%Y-%m-%d %H:%M:%S', 'now')"


async def _exists(db: Database, table: str) -> bool:
    """그 표가 있는지."""
    row = await db.execute_fetch_one(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    )
    return row is not None


async def migrate(db: Database) -> None:
    """표를 만들고, 정정의 거래 행이 있는 열린 주문에 번호를 모르는 행을 적는다.

    그 주문의 새 번호는 적힌 적이 없다. 첫 체결 폴이 증권사에 묻는다. 주문의 표가
    없는 새 DB는 건너뛴다 — 표는 추적기의 초기화가 만든다.
    """
    if not await _exists(db, "order_tracker"):
        return
    await db.execute(
        """CREATE TABLE IF NOT EXISTS order_broker_numbers (
            order_id        TEXT NOT NULL,
            seq             INTEGER NOT NULL,
            account_id      TEXT NOT NULL,
            broker_order_id TEXT,
            number_date     TEXT NOT NULL,
            row_qty         REAL NOT NULL DEFAULT 0.0,
            filled_qty      REAL NOT NULL DEFAULT 0.0,
            filled_amount   REAL NOT NULL DEFAULT 0.0,
            recorded_at     TEXT NOT NULL,
            PRIMARY KEY (order_id, seq)
        )"""
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_order_broker_numbers_number "
        "ON order_broker_numbers(account_id, broker_order_id, number_date)"
    )
    if not await _exists(db, "trades"):
        return
    modified = (
        "FROM order_tracker t WHERE t.status IN ('open', 'partially_filled') "
        "AND EXISTS (SELECT 1 FROM trades m WHERE m.order_id = t.order_id "
        "AND m.status = 'modified')"
    )
    columns = (
        "(order_id, seq, account_id, broker_order_id, number_date, row_qty, "
        "filled_qty, filled_amount, recorded_at)"
    )
    await db.execute(
        f"INSERT OR IGNORE INTO order_broker_numbers {columns} "
        "SELECT t.order_id, 0, t.account_id, t.broker_order_id, t.submitted_date, "
        "t.ordered_qty, t.recorded_filled_qty, "
        f"t.recorded_filled_qty * t.avg_fill_price, {_NOW} {modified}"
    )
    moved = await db.execute_fetch_all(
        f"INSERT OR IGNORE INTO order_broker_numbers {columns} "
        "SELECT t.order_id, 1, t.account_id, NULL, t.submitted_date, "
        f"0.0, 0.0, 0.0, {_NOW} {modified} RETURNING order_id"
    )
    if moved:
        logger.info(
            "정정된 채 열린 주문의 번호를 모르는 것으로 적었다: %s",
            ", ".join(sorted(row["order_id"] for row in moved)),
        )
