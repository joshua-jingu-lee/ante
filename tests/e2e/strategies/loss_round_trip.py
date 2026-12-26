"""e2e 손실 왕복 전략: 지정가로 한 주 사고, 보유가 생기면 더 낮은 지정가로 판다.

가상 계좌의 지정가는 그 가격에 체결되므로 왕복마다 같은 손실이 난다. 봇은 시작마다
전략을 새로 만들므로 시작마다 한 번 왕복한다.
"""

from __future__ import annotations

from typing import Any

from ante.strategy.base import Signal, Strategy, StrategyMeta

SYMBOL = "000001"
BUY_PRICE = 70000
SELL_PRICE = 60000


def _order(side: str, price: int) -> Signal:
    return Signal(symbol=SYMBOL, side=side, quantity=1, order_type="limit", price=price)


class LossRoundTrip(Strategy):
    """보유가 있으면 팔고, 이번 시작에서 아직 사지 않았으면 산다."""

    meta = StrategyMeta(
        name="e2e_loss_round_trip",
        version="0.1.0",
        description="e2e loss round trip",
        author_name="agent",
        author_id="agent",
        symbols=[SYMBOL],
        timeframe="1d",
        exchange="TEST",
    )

    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        """매수와 매도를 다른 스텝에서 낸다."""
        if context["portfolio"].get(SYMBOL, {}).get("quantity", 0) > 0:
            return [_order("sell", SELL_PRICE)]
        if getattr(self, "_bought", False):
            return []
        self._bought = True
        return [_order("buy", BUY_PRICE)]
