"""취소를 끝까지 미루는 실행."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any


async def run_to_end[T](coro: Coroutine[Any, Any, T]) -> T:
    """``coro`` 를 새 태스크로 끝까지 돌리고, 그 사이에 온 취소는 끝난 뒤에 올린다.

    겹친 취소에도 ``coro`` 는 한 번만 돌고 끊기지 않는다. 취소와 ``coro`` 의 예외가
    함께면 취소를 올리고 그 예외를 원인(``__cause__``)에 둔다. 새 태스크에서 돌므로
    ``Database.transaction()`` 안에서 부르면 쓰기 잠금에서 멈춘다.
    """
    task = asyncio.create_task(coro)
    late: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as cancelled:
            late = cancelled
    if late is not None:
        raise late from (None if task.cancelled() else task.exception())
    return task.result()
