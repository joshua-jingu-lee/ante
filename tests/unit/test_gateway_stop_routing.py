"""게이트웨이가 승인된 주문을 어댑터에 넘기는 인자 전체 (#3867).

스톱지정가에만 조건 가격이 있고, 시장가와 지정가의 인자에는 그 이름이 없다.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderSubmittedEvent,
)
from ante.gateway.gateway import APIGateway
from tests.unit._readiness_gate_helpers import make_account, ready_registry


class Tracker:
    """늘 기록이 있다고 답하는 추적기."""

    async def get(self, order_id: str) -> object:
        return object()


@pytest.fixture
def broker() -> MagicMock:
    made = MagicMock()
    made.place_order = AsyncMock(return_value="BRK-001")
    return made


@pytest.fixture
def eventbus() -> MagicMock:
    bus = MagicMock()
    bus.publish = AsyncMock()
    return bus


@pytest.fixture
def gateway(broker: MagicMock, eventbus: MagicMock) -> APIGateway:
    svc = MagicMock()
    svc.get_broker = AsyncMock(return_value=broker)
    svc.get = AsyncMock(return_value=make_account("acc-test"))
    return APIGateway(
        account_service=svc,
        eventbus=eventbus,
        order_tracker=Tracker(),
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
    eventbus: MagicMock,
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
    [call] = eventbus.publish.await_args_list
    submitted = call.args[0]
    assert isinstance(submitted, OrderSubmittedEvent)
    assert submitted.stop_price == (51_000.0 if kind == "stop_limit" else None)


@pytest.mark.parametrize(("kind", "price", "carried"), CELLS)
async def test_the_direct_submit_carries_the_same(
    gateway: APIGateway,
    broker: MagicMock,
    kind: str,
    price: float | None,
    carried: dict[str, Any],
) -> None:
    await gateway.submit_order(
        "bot-001",
        **COMMON,  # type: ignore[arg-type]
        order_type=kind,
        price=price,
        account_id="acc-test",
        stop_price=51_000.0,
    )
    broker.place_order.assert_awaited_once_with(**COMMON, order_type=kind, **carried)


async def test_a_failed_submit_ends_as_a_failure(
    gateway: APIGateway, broker: MagicMock, eventbus: MagicMock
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
    failed = eventbus.publish.await_args_list[0].args[0]
    assert isinstance(failed, OrderFailedEvent)
    assert "test error" in failed.error_message
