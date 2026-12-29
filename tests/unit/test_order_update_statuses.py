"""주문 상태 일곱이 전략과 외부 채널에 그대로 가고, 그 밖의 것은 가지 않는다 (#3871).

실제 버스에 관리자와 채널의 구독을 걸고 이벤트를 발행한다. 스탑의 상태 셋을 걷어 내도
이 일곱의 이름과 칸이 바뀌지 않음을 잠근다.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ante.bot.bot import Bot
from ante.bot.manager import BotManager
from ante.bot.signal_channel import SignalChannel
from ante.eventbus import EventBus
from ante.eventbus.events import (
    Event,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderSubmittedEvent,
)
from tests.unit._async_test_utils import hooks_done, put_lines_on

BOT = "bot-1"
COMMON: dict[str, Any] = {
    "account_id": "acc-test",
    "order_id": "ord-1",
    "strategy_id": "s1",
    "symbol": "005930",
    "side": "sell",
}
WHY = "까닭"

STATUSES: dict[str, tuple[type[Event], dict[str, Any], dict[str, Any]]] = {
    "submitted": (OrderSubmittedEvent, {}, {}),
    "rejected": (OrderRejectedEvent, {"reason": WHY}, {"reason": WHY}),
    "cancelled": (OrderCancelledEvent, {"reason": WHY}, {"reason": WHY}),
    "failed": (OrderFailedEvent, {"error_message": WHY}, {"reason": WHY}),
    "cancel_failed": (OrderCancelFailedEvent, {"error_message": WHY}, {"reason": WHY}),
    "modified": (
        OrderModifyExecutedEvent,
        {"quantity": 3.0, "reason": WHY},
        {"quantity": 3.0, "reason": WHY},
    ),
    "modify_rejected": (OrderModifyRejectedEvent, {"reason": WHY}, {"reason": WHY}),
}
"상태마다 이벤트, 이벤트에 더 넣는 칸, 전략이 더 받는 칸."


class Wired:
    """봇 하나와 채널 하나가 구독한 버스."""

    def __init__(self) -> None:
        self.bus = EventBus()
        self.updates: list[dict[str, Any]] = []
        self.frames: list[dict[str, Any]] = []
        self.manager = BotManager(eventbus=self.bus, db=MagicMock())
        self.bot = object.__new__(Bot)
        self.bot.bot_id = BOT
        self.bot.strategy = SimpleNamespace(  # type: ignore[assignment]
            on_order_update=self._update
        )
        self.bot._run = None  # type: ignore[assignment]
        put_lines_on(self.bot)
        self.bot._ctx = SimpleNamespace(  # type: ignore[assignment]
            _open_scope=lambda run, keeps: None, _close_scope=lambda token: []
        )
        self.channel = SignalChannel(
            self.bot, self.bus, MagicMock(), sink=self.frames.append
        )
        self.manager._register_bot_events(self.bot)
        self.channel._subscribe_events()

    async def _update(self, update: dict[str, Any]) -> None:
        self.updates.append(update)

    async def tell(self, status: str, bot_id: str = BOT) -> None:
        kind, more, _ = STATUSES[status]
        await self.bus.publish(kind(**COMMON, **more, bot_id=bot_id))
        await hooks_done(self.bot)


@pytest.mark.parametrize("status", STATUSES)
async def test_a_status_reaches_the_strategy_and_the_channel(status: str) -> None:
    wired = Wired()

    await wired.tell(status)

    more = STATUSES[status][2]
    base = {"order_id": "ord-1", "status": status, "symbol": "005930", "side": "sell"}
    assert wired.updates == [{**base, **more}]
    assert wired.frames == [
        {
            "type": "order_update",
            "order_id": "ord-1",
            "status": status,
            "reason": more.get("reason", ""),
        }
    ]


async def test_another_bot_and_a_closed_wire_hear_nothing() -> None:
    """남의 봇의 상태는 버리고, 해제하면 구독이 하나도 남지 않는다."""
    wired = Wired()
    kinds = list(wired.bus._handlers)
    for status in STATUSES:
        await wired.tell(status, bot_id="other")
    assert (wired.updates, wired.frames) == ([], [])

    wired.manager._unregister_bot_events(wired.bot)
    wired.channel._unsubscribe_events()
    assert len(kinds) >= len(STATUSES)
    assert [k for k in kinds if wired.bus.get_handlers(k)] == []
