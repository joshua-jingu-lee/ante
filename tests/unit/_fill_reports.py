"""체결의 반영을 바로 부르는 테스트가 온전한 통보를 만드는 도우미 (#3903)."""

from __future__ import annotations

from typing import Any

from ante.core.fill_report import FillReport, PriceBasis


async def apply_fill(
    applier: Any,
    *,
    account_id: str,
    broker_order_id: str,
    observed_cumulative: float,
    avg_price: float,
    submitted_date: str,
    **known: Any,
) -> float:
    """번호, 날짜, 누적, 체결가로 만든 통보를 반영한다. ``known`` 은 더 아는 칸이다."""
    report = FillReport(
        number=broker_order_id,
        date=submitted_date,
        cumulative=observed_cumulative,
        price=avg_price,
        basis=PriceBasis.FILLED,
        **known,
    )
    delta: float = await applier.apply_cumulative(account_id=account_id, report=report)
    return delta
