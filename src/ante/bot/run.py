"""봇의 한 번의 실행 — 루프의 태스크, 주문의 관문, 실행마다의 셈."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


class BotRun:
    """봇의 한 번의 실행.

    같음은 정체성이다(``__eq__`` 를 두지 않는다). 주문의 관문은 닫히기만 한다.
    """

    def __init__(self, number: int) -> None:
        self.number = number
        self.task: asyncio.Task[None] | None = None
        self.consecutive_failures = 0
        self._orders_closed = False

    @property
    def orders_closed(self) -> bool:
        """이 실행의 주문의 관문이 닫혔는가."""
        return self._orders_closed

    def close_gate(self) -> None:
        """이 실행의 주문의 관문을 닫는다. 다시 열리지 않는다."""
        self._orders_closed = True

    def begin(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        """이 실행의 루프의 태스크를 만든다."""
        self.task = asyncio.create_task(coro, name=name)

    async def cancel(self) -> None:
        """끝나지 않은 루프의 태스크를 취소하고 끝나기를 기다린다(취소는 삼킨다)."""
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
