"""Backtest 결과 모델."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from ante.backtest.config import BacktestConfig, DatasetInfo


@dataclass(frozen=True)
class BacktestTrade:
    """백테스트 거래 기록."""

    timestamp: datetime
    symbol: str
    side: str
    """`"buy"` 또는 `"sell"`. 실행기가 다른 값의 시그널을 버린다."""
    quantity: float
    price: float
    """봉의 가격에 매수는 `1 + slippage_rate`를, 매도는 `1 - slippage_rate`를 곱한
    체결가. 지정가로 체결되는 주문은 지정가보다 불리하지 않게 자른다."""
    commission: float
    slippage: float
    """`abs(체결가 - 봉의 가격) * 수량`."""
    reason: str = ""
    """시그널의 `reason`."""
    exchange: str = "KRX"
    order_type: str = "market"
    """체결된 주문의 유형 `"market"` / `"limit"` — 스톱은 라이브의 스톱 변환과 같은
    규칙(`stop` → `"market"`, `stop_limit` → `"limit"`)."""


@dataclass
class BacktestResult:
    """백테스트 결과."""

    strategy_name: str
    strategy_version: str
    start_date: str
    end_date: str
    initial_balance: float
    final_balance: float
    """마지막 자산 곡선의 `equity`(현금과 평가액의 합). 곡선이 비면 현금."""
    total_return: float
    """백분율: (`final_balance` - `initial_balance`) / `initial_balance` * 100.
    초기 자금이 0 이하면 0.0(`executor.run`)."""
    trades: list[BacktestTrade] = field(default_factory=list)
    equity_curve: list[dict[str, Any]] = field(default_factory=list)
    """스텝마다 `timestamp`(문자열)·`equity`·`balance`(현금)를 담는 한 점."""
    metrics: dict[str, Any] = field(default_factory=dict)
    """`calculate_metrics`의 결과에 매수·매도 건수와
    슬리피지의 합(`buy_trades`·`sell_trades`·`total_slippage`)을 더한 것."""
    config: BacktestConfig = field(default_factory=BacktestConfig)
    datasets: list[DatasetInfo] = field(default_factory=list)
    result_path: str = ""
    """결과 JSON의 경로. `BacktestService.run`이 저장한 뒤 채우고,
    저장하지 못하면 빈 문자열."""

    def to_dict(self, *, resample_equity: bool = False) -> dict[str, Any]:
        """결과를 딕셔너리로 변환한다. 키는 반환 dict가 정본이다.

        ``total_trades``는 매수와 매도 전부다(``metrics``의 것은 매도만).
        ``total_return_pct``는 소수 둘째 자리로 반올림하고 ``config``·``datasets``는
        ``asdict``다. ``resample_equity``면 ``equity_curve``를 일봉으로 줄인다
        (점이 ``_RESAMPLE_THRESHOLD`` 이하면 그대로).
        """
        curve = self.equity_curve
        if resample_equity:
            curve = resample_equity_curve_daily(curve)
        return {
            "strategy": f"{self.strategy_name}_v{self.strategy_version}",
            "period": f"{self.start_date} ~ {self.end_date}",
            "initial_balance": self.initial_balance,
            "final_balance": self.final_balance,
            "total_return_pct": round(self.total_return, 2),
            "total_trades": len(self.trades),
            "metrics": self.metrics,
            "equity_curve": curve,
            "trades": [
                {
                    "timestamp": str(t.timestamp),
                    "symbol": t.symbol,
                    "side": t.side,
                    "quantity": t.quantity,
                    "price": t.price,
                    "commission": t.commission,
                    "slippage": t.slippage,
                    "reason": t.reason,
                    "exchange": t.exchange,
                    "order_type": t.order_type,
                }
                for t in self.trades
            ],
            "config": asdict(self.config),
            "datasets": [asdict(d) for d in self.datasets],
        }


_RESAMPLE_THRESHOLD = 500


def resample_equity_curve_daily(
    curve: list[dict[str, Any]],
    *,
    threshold: int = _RESAMPLE_THRESHOLD,
) -> list[dict[str, Any]]:
    """equity_curve를 일봉 기준으로 리샘플링한다.

    동일 날짜에 여러 포인트가 있으면 마지막 포인트(종가 시점)만 남긴다.
    포인트 수가 *threshold* 이하이면 원본을 그대로 반환한다.

    ``timestamp`` 키가 있으면 앞 10자(YYYY-MM-DD)를 날짜로 사용하고,
    ``date`` 키가 있으면 그대로 사용한다.
    """
    if len(curve) <= threshold:
        return curve

    daily: dict[str, dict[str, Any]] = {}
    for point in curve:
        date_key = _extract_date(point)
        if date_key:
            daily[date_key] = point

    return list(daily.values())


def _extract_date(point: dict[str, Any]) -> str:
    """포인트에서 날짜 문자열(YYYY-MM-DD)을 추출."""
    if "date" in point:
        return str(point["date"])[:10]
    ts = point.get("timestamp", "")
    return str(ts)[:10] if ts else ""
