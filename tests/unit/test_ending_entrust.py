"""처리기가 끝을 남에게 맡기는 장치와, 나가 있는 취소의 셈 (#3965)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.core import clock
from ante.eventbus import EventBus
from ante.eventbus.ending import Ending, always_ends
from ante.eventbus.events import (
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
)
from ante.gateway.cancel_confirm import CancelConfirm
from tests.conftest import ManualClock

ASK = OrderCancelEvent(account_id="acc", bot_id="b", strategy_id="s", order_id="o")
ENDS = (OrderCancelledEvent, OrderCancelFailedEvent)


class Handler:
    """끝을 맡긴 뒤 ``then`` 을 올리는 처리기."""

    def __init__(self, then: BaseException | None, *, entrusts: bool = True) -> None:
        self._eventbus = EventBus()
        self.then, self.entrusts = then, entrusts
        self.kept: Ending | None = None

    async def _refuse(self, event: Any, ending: Ending, error: BaseException) -> None:
        await ending.tell(OrderCancelFailedEvent(account_id="acc", order_id="o"))

    @always_ends(OrderCancelEvent, _refuse)
    async def handle(self, event: OrderCancelEvent, ending: Ending) -> None:
        self.kept = ending
        if self.entrusts:
            ending.entrust()
        if self.then is not None:
            raise self.then

    @property
    def ends(self) -> list[Any]:
        return [e for e in self._eventbus.get_history() if isinstance(e, ENDS)]


THENS = [None, RuntimeError("뒤의 예외"), asyncio.CancelledError()]


async def _handled(handler: Handler) -> None:
    try:
        await handler.handle(ASK)
    except asyncio.CancelledError:
        assert isinstance(handler.then, asyncio.CancelledError)


@pytest.mark.parametrize("then", THENS, ids=["returns", "raises", "cut"])
async def test_an_entrusted_request_is_ended_once_by_the_keeper(then: Any) -> None:
    """처리기가 어떻게 나가도 끝을 내지 않고, 맡은 쪽의 첫 끝만 난다."""
    handler = Handler(then)
    await _handled(handler)
    assert handler.ends == []
    ending = handler.kept
    assert ending is not None and not ending.over
    assert await ending.tell(OrderCancelledEvent(account_id="acc", order_id="o"))
    again = OrderCancelFailedEvent(account_id="acc", order_id="o")
    assert not await ending.tell(again)
    assert [type(e) for e in handler.ends] == [OrderCancelledEvent]


@pytest.mark.parametrize("then", THENS, ids=["returns", "raises", "cut"])
async def test_control_a_kept_request_is_refused_as_before(then: Any) -> None:
    handler = Handler(then, entrusts=False)
    await _handled(handler)
    assert [type(e) for e in handler.ends] == [OrderCancelFailedEvent]


async def test_an_entrusted_request_leaves_no_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        await Handler(None).handle(ASK)
    assert caplog.records == []


@pytest.mark.parametrize("error", [None, OSError("x"), asyncio.CancelledError()])
def test_a_cancel_is_counted_until_it_leaves(
    error: BaseException | None, manual_clock: ManualClock
) -> None:
    """겹친 취소를 저마다 세고, 어떻게 나가도 줄이며 그때를 적는다."""
    count = CancelConfirm(None, AsyncMock())
    with count.underway("acc"):
        manual_clock.advance(1.0)
        try:
            with count.underway("acc"):
                assert count._lines["acc"].underway == 2
                if error is not None:
                    raise error
        except BaseException as raised:
            assert raised is error
        line = count._lines["acc"]
        assert (line.underway, line.last) == (1, clock.monotonic())
        manual_clock.advance(1.0)
    assert (line.underway, line.last) == (0, clock.monotonic())
    assert "other" not in count._lines
