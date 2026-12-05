"""일간 자산 곡선의 샤프 비율 — 백테스트와 운용 성과가 함께 쓰는 순수 정의."""

from __future__ import annotations

import math


def daily_sharpe_ratio(equities: list[float]) -> float | None:
    """일별 자산값 목록의 샤프 비율(일간 수익률, √252 연환산, 무위험 이자율 0).

    직전 값이 0 이하인 날의 수익률은 건너뛴다. 점이 2개 미만이거나
    수익률이 2개 미만이거나 표준편차가 0이면 ``None``.
    """
    if len(equities) < 2:
        return None

    daily_returns: list[float] = []
    for i in range(1, len(equities)):
        if equities[i - 1] > 0:
            daily_returns.append((equities[i] - equities[i - 1]) / equities[i - 1])

    if len(daily_returns) < 2:
        return None

    mean_r = sum(daily_returns) / len(daily_returns)
    variance = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
    std_r = math.sqrt(variance)

    if std_r == 0:
        return None

    return (mean_r / std_r) * math.sqrt(252)
