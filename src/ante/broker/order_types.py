"""계좌가 받는 주문 유형 (D-025)."""

from __future__ import annotations

from collections.abc import Mapping, Set
from typing import Any

from ante.broker.registry import BROKER_REGISTRY

_VIRTUAL_FILLABLE: frozenset[str] = frozenset({"market", "limit"})


def cancels_past_breaker(order_type: str) -> bool:
    """그 유형의 주문의 취소가 차단기를 보지 않는지."""
    return order_type == "stop_limit"


def account_order_types(
    broker_type: str, broker_config: object, trading_mode: str
) -> frozenset[str]:
    """계좌가 받는 주문 유형. 증권사에 연결하지 않는다.

    가상 계좌는 실전 계좌가 받는 유형 가운데 가상 실행기가 체결할 수 있는 것만
    받는다. 등록되지 않은 ``broker_type``은 빈 집합이고, 매핑이 아닌
    ``broker_config``는 빈 설정으로 본다. 정의의 예외는 그대로 올리고, 가상
    계좌에서는 집합이 아닌 답도 ``TypeError``다.
    """
    adapter = BROKER_REGISTRY.get(broker_type)
    if adapter is None:
        return frozenset()
    config: Mapping[str, Any] = (
        broker_config if isinstance(broker_config, Mapping) else {}
    )
    accepted = adapter.accepted_order_types(config)
    if trading_mode != "virtual":
        return accepted
    if not isinstance(accepted, Set):
        raise TypeError(
            f"받는 주문 유형이 집합이 아님: broker_type={broker_type} "
            f"{type(accepted).__name__}"
        )
    return _VIRTUAL_FILLABLE.intersection(accepted)
