"""거래의 행에 적을 계좌의 시장을 읽는 한 곳."""

from __future__ import annotations

import logging
from collections.abc import Callable

from ante.account.presets import Market, account_market

logger = logging.getLogger(__name__)


def market_or_default(
    read: Callable[[str], Market], account_id: str, *, warn: bool = True
) -> Market:
    """``read`` 가 답한 시장. 읽지 못하면 경고하고 메모리에 없는 계좌의 것으로 답한다.

    예외도, 두 칸이 빈 글이 아닌 문자열인 ``Market`` 이 아닌 답도 읽지 못한 것이다.
    통화를 읽지 못해도 난 체결의 반영은 나아가야 하므로 예외를 올리지 않는다.
    ``warn=False`` 는 체결의 알림의 것이다. 경고는 같은 체결의 거래의 행이 남긴다.
    """
    try:
        found = read(account_id)
        if isinstance(found, Market) and all(
            isinstance(value, str) and value.strip() for value in found
        ):
            return found
        raise TypeError(f"계좌의 시장이 아니다: {found!r}")
    except Exception:
        market = account_market(None)
        if warn:
            logger.warning(
                "계좌의 시장을 읽지 못해 거래를 %s와 %s로 적는다: account=%s",
                market.exchange,
                market.currency,
                account_id,
                exc_info=True,
            )
        return market
