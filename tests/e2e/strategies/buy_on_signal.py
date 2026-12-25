"""e2e 외부 시그널 전략: 스스로는 사지 않고, 받은 시그널이 적은 만큼 지정가로 산다."""

from __future__ import annotations

from typing import Any

from ante.strategy.base import Signal, Strategy, StrategyMeta

SYMBOL = "000001"
BUY_PRICE = 10000


class BuyOnSignal(Strategy):
    """외부에서 온 매수 시그널만 주문으로 바꾼다. 체결은 시그널이 닿았다는 뜻이다."""

    meta = StrategyMeta(
        name="e2e_buy_on_signal",
        version="0.1.0",
        description="e2e buy on external signal",
        author_name="agent",
        author_id="agent",
        symbols=[SYMBOL],
        timeframe="1d",
        exchange="TEST",
        accepts_external_signals=True,
    )

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        """스텝에서는 주문하지 않는다."""
        return []

    async def on_data(self, data: dict[str, Any]) -> list[Signal]:
        """매수 시그널의 종목을 그 수량만큼 지정가로 산다."""
        if data["action"] != "buy":
            return []
        return [
            Signal(
                symbol=data["symbol"],
                side="buy",
                quantity=data["metadata"]["quantity"],
                order_type="limit",
                price=BUY_PRICE,
            )
        ]
