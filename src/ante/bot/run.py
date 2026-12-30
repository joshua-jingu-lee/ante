"""봇의 한 번의 실행 — 루프의 태스크, 주문의 관문, 실행마다의 셈."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from ante.bot.lifecycle import RunEnd


@dataclass(frozen=True, slots=True)
class BotMoment:
    """봇의 때: 멈추지 않은 실행, 받은 정지의 수, 정지를 처리하는 중인가."""

    run: object
    stops: int
    stopping: bool


class BotRun:
    """봇의 한 번의 실행.

    같음은 정체성이다(``__eq__`` 를 두지 않는다). 주문의 관문은 닫히기만 한다.
    ``end`` 는 실행이 실패로 스스로 끝낸 종류다. 적히면 주문이 닫힌다. ``stopped`` 는
    정지나 삭제가 취소할 주문을 정한 뒤라는 표지다(재시작 대기는 아니다).
    """

    def __init__(self, number: int) -> None:
        self.number = number
        self.task: asyncio.Task[None] | None = None
        self.consecutive_failures = 0
        self.end: RunEnd | None = None
        self.stopped = False
        self._orders_closed = False

    @property
    def orders_closed(self) -> bool:
        """이 실행의 관문이 닫혔거나 실행이 실패의 끝을 적었는가."""
        return self._orders_closed or self.end is not None

    def close_gate(self) -> None:
        """이 실행의 주문의 관문을 닫는다. 다시 열리지 않는다."""
        self._orders_closed = True

    def begin(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        """이 실행의 루프의 태스크를 만든다."""
        self.task = asyncio.create_task(coro, name=name)

    def request_cancel(self) -> None:
        """끝나지 않은 루프의 태스크에 취소를 요청한다. 끝을 기다리지 않는다."""
        if self.task is not None and not self.task.done():
            self.task.cancel()

    async def cancel(self) -> None:
        """끝나지 않은 루프의 태스크를 취소하고 끝나기를 기다린다(취소는 삼킨다)."""
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
