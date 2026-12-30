"""게이트웨이가 승인된 주문을 어댑터에 넘기는 인자 전체 (#3867).

스톱지정가에만 조건 가격이 있고, 시장가와 지정가의 인자에는 그 이름이 없다.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderSubmittedEvent,
)
from ante.gateway.gateway import APIGateway
from ante.trade.order_tracker import OrderTracker
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit._submission_rig import tracked_gateway, tracker

__all__ = ["tracker"]


@pytest.fixture
def broker() -> MagicMock:
    made = MagicMock()
    made.place_order = AsyncMock(return_value="BRK-001")
    made.prepare_order = AsyncMock(return_value=False)
    return made


@pytest.fixture
def eventbus() -> EventBus:
    return EventBus()


@pytest.fixture
def gateway(broker: MagicMock, eventbus: EventBus, tracker: OrderTracker) -> APIGateway:
    svc = MagicMock()
    svc.get_broker = AsyncMock(return_value=broker)
    svc.get = AsyncMock(return_value=make_account("acc-test"))
    return tracked_gateway(
        tracker,
        eventbus,
        account_service=svc,
        runtime_readiness=ready_registry("acc-test"),
    )


COMMON = {"symbol": "005930", "side": "sell", "quantity": 10.0}
CELLS: list[tuple[str, float | None, dict[str, Any]]] = [
    ("market", None, {"price": None}),
    ("limit", 51_500.0, {"price": 51_500.0}),
    ("stop_limit", 51_500.0, {"price": 51_500.0, "stop_price": 51_000.0}),
    ("stop", None, {"price": None}),
]


@pytest.mark.parametrize(("kind", "price", "carried"), CELLS)
async def test_the_adapter_receives_exactly_these(
    gateway: APIGateway,
    broker: MagicMock,
    eventbus: EventBus,
    kind: str,
    price: float | None,
    carried: dict[str, Any],
) -> None:
    """승인에 조건 가격이 실려 있어도 스톱지정가가 아니면 넘기지 않는다.

    ``stop`` 은 규칙 엔진이 앞에서 거부한다. 그래도 닿으면 어댑터가 유형을 거부한다.
    """
    event = OrderApprovedEvent(
        order_id="ord-1",
        bot_id="bot-001",
        strategy_id="stg-001",
        account_id="acc-test",
        order_type=kind,
        price=price,
        stop_price=51_000.0,
        **COMMON,  # type: ignore[arg-type]
    )

    await gateway._on_order_approved(event)

    broker.place_order.assert_awaited_once_with(**COMMON, order_type=kind, **carried)
    [submitted] = eventbus.get_history()
    assert isinstance(submitted, OrderSubmittedEvent)
    assert submitted.stop_price == (51_000.0 if kind == "stop_limit" else None)


async def test_a_failed_submit_ends_as_a_failure(
    gateway: APIGateway, broker: MagicMock, eventbus: EventBus
) -> None:
    broker.place_order = AsyncMock(side_effect=RuntimeError("test error"))
    await gateway._on_order_approved(
        OrderApprovedEvent(
            order_id="ord-4",
            bot_id="bot-001",
            strategy_id="stg-001",
            account_id="acc-test",
            order_type="stop_limit",
            price=48_900.0,
            stop_price=49_000.0,
            **COMMON,  # type: ignore[arg-type]
        )
    )
    failed = eventbus.get_history()[-1]
    assert isinstance(failed, OrderFailedEvent)
    assert "test error" in failed.error_message
