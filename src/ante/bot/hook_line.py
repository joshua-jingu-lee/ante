"""남이 낸 이벤트의 훅을 온 차례로 하나씩 돌리는 봇의 줄."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Coroutine
from contextvars import Context
from dataclasses import dataclass
from typing import Any

from ante.bot.config import MAX_STEP_TIMEOUT_SECONDS
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent

logger = logging.getLogger(__name__)

_FREED_BY = {
    "on_fill": "봇을 삭제하거나 서버를 다시 띄우면 풀립니다.",
    "on_order_update": "봇을 다시 시작하거나 삭제하거나 서버를 다시 띄우면 풀립니다.",
}


@dataclass(eq=False)
class HookWork:
    """줄의 일. ``order`` 는 낸 후속 주문, ``cut`` 은 끊음, ``over`` 는 더 내지 않음."""

    hook: str
    order_id: str
    run: Callable[[HookWork], Coroutine[Any, Any, None]]
    begun: bool = False
    order: str = ""
    cut: bool = False
    over: bool = False
    timer: asyncio.TimerHandle | None = None


class HookLine:
    """봇 하나의 훅 하나의 줄. 일마다 태스크 하나가 돌고, 어떻게 끝나든 다음이 돈다.

    일을 시간으로 끊지 않고 ``MAX_STEP_TIMEOUT_SECONDS`` 를 넘길 때마다 로그를 남기고
    간격을 두고 알린다. 태스크는 이벤트를 낸 쪽의 문맥을 물려받지 않는다.
    """

    def __init__(
        self, bot_id: str, hook: str, publish: Callable[[Any], Awaitable[None]]
    ) -> None:
        self._bot_id, self._hook, self._publish = bot_id, hook, publish
        self._waiting: deque[HookWork] = deque()
        self._now: HookWork | None = None
        self._works: dict[HookWork, asyncio.Task[None]] = {}
        self._telling: set[asyncio.Task[None]] = set()
        self._notices = NoticeInterval()
        self._closed = False

    def put(
        self, order_id: str, run: Callable[[HookWork], Coroutine[Any, Any, None]]
    ) -> None:
        """줄의 끝에 넣고 기다리지 않는다. 닫힌 줄이면 로그를 남기고 버린다."""
        self._waiting.append(HookWork(self._hook, order_id, run))
        if self._closed:
            self.close()
        self._next()

    def renew(self) -> None:
        """전략의 코드에 닿은 일이 있으면 끊지 않고 두고 뒤의 것부터 이어 돌린다."""
        if self._now is not None and self._now.begun:
            self._now = None
            self._next()

    def close(self) -> None:
        """남은 것을 버리고 더 받지 않는다. 도는 일은 다음 후속 주문을 내지 않는다."""
        self._closed = True
        for work in self._works:
            work.over = True
        if self._waiting:
            orders = ", ".join(work.order_id for work in list(self._waiting)[:5])
            args = (self._hook, len(self._waiting), self._bot_id, orders)
            logger.warning("훅의 줄 닫힘 — %s %d건 버림: %s (%s)", *args)
            self._waiting.clear()

    def cut(self, kept: Collection[str] | None = None) -> set[asyncio.Task[None]]:
        """줄을 닫고 도는 일을 한 번 끊는다. 후속 주문이 ``kept`` 의 것이면 둔다."""
        self.close()
        for work, task in self._works.items():
            keep = bool(work.order) if kept is None else work.order in kept
            if not (keep or work.cut):
                work.cut = task.cancel()
        for told in self._telling if kept is not None else ():
            told.cancel()
        return {t for t in (*self._works.values(), *self._telling) if not t.done()}

    def _next(self) -> None:
        """막는 일이 없으면 다음 일을 제 태스크로 띄운다."""
        if self._now is not None or not self._waiting:
            return
        work = self._now = self._waiting.popleft()
        name = f"{self._hook}_{self._bot_id}"
        task = asyncio.create_task(work.run(work), name=name, context=Context())
        task.add_done_callback(lambda task: self._ended(work, task))
        self._works[work] = task
        loop, limit = asyncio.get_running_loop(), MAX_STEP_TIMEOUT_SECONDS
        work.timer = loop.call_later(limit, self._slow, work, limit)

    def _ended(self, work: HookWork, task: asyncio.Task[None]) -> None:
        """일의 끝: 보통이 아닌 끝을 로그로 남기고 다음 일로 간다."""
        del self._works[work]
        if work.timer is not None:
            work.timer.cancel()
        error = asyncio.CancelledError() if task.cancelled() else task.exception()
        if error is not None:
            level = logging.ERROR if isinstance(error, Exception) else logging.WARNING
            args = (type(error).__name__, self._hook, self._bot_id, work.order_id)
            trace = None if task.cancelled() else error
            logger.log(level, "훅이 끝남[%s] — %s: %s (%s)", *args, exc_info=trace)
        if self._now is work:
            self._now = None
            self._next()

    def _slow(self, work: HookWork, seconds: int) -> None:
        """한도를 넘긴 일: 끊지 않고 로그를 남기고 알림을 띄운다."""
        told = (
            f"봇 `{self._bot_id}`의 {self._hook} — {seconds}초째 끝나지 않음, "
            f"밀린 것 {len(self._waiting)}건"
        )
        logger.warning("%s (%s)", told, work.order_id)
        task = asyncio.create_task(self._tell(told), context=Context())
        self._telling.add(task)
        task.add_done_callback(self._told)
        loop, limit = asyncio.get_running_loop(), MAX_STEP_TIMEOUT_SECONDS
        work.timer = loop.call_later(limit, self._slow, work, seconds + limit)

    async def _tell(self, told: str) -> None:
        """간격이 지났으면 알린다."""
        with self._notices.claim((self._hook,)) as due:
            if due:
                event = NotificationEvent(
                    level="warning",
                    title="전략의 훅이 끝나지 않음 — 이 봇의 같은 훅이 밀리는 중",
                    message=f"{told}\n{_FREED_BY[self._hook]}",
                    category="bot",
                )
                await self._publish(event)

    def _told(self, task: asyncio.Task[None]) -> None:
        """알림의 태스크의 끝. 실패는 로그로만 남긴다."""
        self._telling.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning("훅의 알림 실패: %s", self._bot_id, exc_info=error)
