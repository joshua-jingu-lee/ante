"""e2e 매수 전략: 스텝마다 지정가로 한 주를 산다."""

from __future__ import annotations

from typing import Any

from ante.strategy.base import Signal, Strategy, StrategyMeta

SYMBOL = "000001"
BUY_PRICE = 10000
BUY_QUANTITY = 1


class LimitBuyEachStep(Strategy):
    """스텝마다 지정가 매수 신호를 하나 낸다. 봇이 도는 동안 체결이 이어진다."""

    meta = StrategyMeta(
        name="e2e_limit_buy_each_step",
        version="0.1.0",
        description="e2e limit buy each step",
        author_name="agent",
        author_id="agent",
        symbols=[SYMBOL],
        timeframe="1d",
        exchange="TEST",
    )

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        """한 주를 지정가로 산다."""
        return [
            Signal(
                symbol=SYMBOL,
                side="buy",
                quantity=BUY_QUANTITY,
                order_type="limit",
                price=BUY_PRICE,
            )
        ]
