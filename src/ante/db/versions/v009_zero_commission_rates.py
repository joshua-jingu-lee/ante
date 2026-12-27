"""v009: 옛 프리셋의 0을 물려받은 가짜 증권사 계좌의 수수료율을 옮긴다."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)


async def migrate(db: Database) -> None:
    """두 율이 모두 0인 ``test`` 와 ``mock`` 계좌를 0.015%와 0.195%로 옮긴다.

    한쪽이라도 0이 아닌 행은 고친 값이므로 둔다. 계좌의 상태는 보지 않는다.
    """
    table = await db.fetch_one(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='accounts'"
    )
    if table is None:
        return

    rows = await db.fetch_all(
        "SELECT account_id FROM accounts WHERE broker_type IN ('test', 'mock') "
        "AND buy_commission_rate = 0 AND sell_commission_rate = 0 "
        "ORDER BY account_id"
    )
    if not rows:
        return

    await db.execute(
        "UPDATE accounts SET buy_commission_rate = 0.00015, "
        "sell_commission_rate = 0.00195 WHERE broker_type IN ('test', 'mock') "
        "AND buy_commission_rate = 0 AND sell_commission_rate = 0"
    )
    logger.info(
        "가짜 증권사 계좌의 수수료율을 옮겼다: %s",
        ", ".join(row["account_id"] for row in rows),
    )
