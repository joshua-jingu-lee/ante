"""거래의 행에 적을 계좌의 시장을 읽는 한 곳."""

from __future__ import annotations

import logging
from collections.abc import Callable

from ante.account.presets import Market, account_market

logger = logging.getLogger(__name__)


def market_or_default(read: Callable[[str], Market], account_id: str) -> Market:
    """``read`` 가 답한 시장. 예외면 경고하고 메모리에 없는 계좌의 것으로 답한다.

    통화를 읽지 못해도 난 체결의 반영은 나아가야 하므로 예외를 올리지 않는다.
    """
    try:
        return read(account_id)
    except Exception:
        market = account_market(None)
        logger.warning(
            "계좌의 시장을 읽지 못해 거래를 %s와 %s로 적는다: account=%s",
            market.exchange,
            market.currency,
            account_id,
            exc_info=True,
        )
        return market
