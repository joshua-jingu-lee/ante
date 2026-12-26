"""e2e 전략: 가상 계좌가 받지 않는 주문 유형을 첫 스텝에 한 번씩 낸다."""

from __future__ import annotations

from typing import Any

from ante.strategy.base import Signal, Strategy, StrategyMeta

SYMBOL = "000001"
PRICE = 70000

ORDERS = (("stop", "buy"), ("stop", "sell"), ("stop_limit", "buy"))
"""내는 차례의 (유형, 방향)."""


class RefusedTypesOnce(Strategy):
    """첫 스텝에 스탑 셋을 내고, 그 뒤로는 신호를 내지 않는다."""

    meta = StrategyMeta(
        name="e2e_refused_types_once",
        version="0.1.0",
        description="e2e refused types once",
        author_name="agent",
        author_id="agent",
        symbols=[SYMBOL],
        timeframe="1d",
        exchange="TEST",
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
                price=PRICE if order_type == "stop_limit" else None,
                stop_price=PRICE,
            )
            for order_type, side in ORDERS
        ]
