"""계좌가 받는 주문 유형 (D-025)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ante.broker.registry import BROKER_REGISTRY

_VIRTUAL_FILLABLE: frozenset[str] = frozenset({"market", "limit"})


def account_order_types(
    broker_type: str, broker_config: object, trading_mode: str
) -> frozenset[str]:
    """계좌가 받는 주문 유형. 증권사에 연결하지 않는다.

    가상 계좌는 실전 계좌가 받는 유형 가운데 가상 실행기가 체결할 수 있는 것만
    받는다. 등록되지 않은 ``broker_type``은 빈 집합이고, 매핑이 아닌
    ``broker_config``는 빈 설정으로 본다.
    """
    adapter = BROKER_REGISTRY.get(broker_type)
    if adapter is None:
        return frozenset()
    config: Mapping[str, Any] = (
        broker_config if isinstance(broker_config, Mapping) else {}
    )
    accepted = adapter.accepted_order_types(config)
    return accepted & _VIRTUAL_FILLABLE if trading_mode == "virtual" else accepted
