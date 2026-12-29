"""e2e 미국 통장의 전략: 지정가 매수 하나와 시장가의 매수와 매도를 한 번씩 낸다."""

from __future__ import annotations

from typing import Any

from ante.strategy.base import Signal, Strategy, StrategyMeta

SYMBOL = "AAPL"
PRICE = 189.25

ORDERS = (("limit", "buy"), ("market", "buy"), ("market", "sell"))
"""내는 차례의 (유형, 방향)."""


class UsOrdersOnce(Strategy):
    """첫 스텝에 주문 셋을 한 주씩 내고, 그 뒤로는 신호를 내지 않는다."""

    meta = StrategyMeta(
        name="e2e_us_orders_once",
        version="0.1.0",
        description="e2e us orders once",
        author_name="agent",
        author_id="agent",
        symbols=[SYMBOL],
        timeframe="1d",
        exchange="US",
    )

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        """아직 신호를 낸 적이 없으면 유형과 방향마다 한 주씩 낸다."""
        if getattr(self, "_sent", False):
            return []
        self._sent = True
        return [
            Signal(
                symbol=SYMBOL,
                side=side,
                quantity=1,
                order_type=order_type,
                price=PRICE if order_type == "limit" else None,
            )
            for order_type, side in ORDERS
        ]
