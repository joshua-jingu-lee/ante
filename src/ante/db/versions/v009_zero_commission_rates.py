"""v009: 두 수수료율이 0으로 저장된 가상 체결의 계좌에 국내의 율을 준다."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)


async def migrate(db: Database) -> None:
    """두 율이 모두 0인 계좌를 매수 0.015%와 매도 0.195%로 옮긴다.

    ``test`` 와 ``mock`` 은 모든 모드에서, ``kis-domestic`` 은 가상 모드에서만
    옮긴다. 한쪽이라도 0이 아닌 행은 둔다. 계좌의 상태는 보지 않는다.
    """
    table = await db.fetch_one(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='accounts'"
    )
    if table is None:
        return

    rows = await db.fetch_all(
        "SELECT account_id FROM accounts WHERE (broker_type IN ('test', 'mock') "
        "OR (broker_type = 'kis-domestic' AND trading_mode = 'virtual')) "
        "AND buy_commission_rate = 0 AND sell_commission_rate = 0 "
        "ORDER BY account_id"
    )
    if not rows:
        return

    await db.execute(
        "UPDATE accounts SET buy_commission_rate = 0.00015, "
        "sell_commission_rate = 0.00195 WHERE (broker_type IN ('test', 'mock') "
        "OR (broker_type = 'kis-domestic' AND trading_mode = 'virtual')) "
        "AND buy_commission_rate = 0 AND sell_commission_rate = 0"
    )
    logger.info(
        "두 율이 0인 계좌의 수수료율을 옮겼다: %s",
        ", ".join(row["account_id"] for row in rows),
    )
