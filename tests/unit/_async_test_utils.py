"""비동기 코드의 테스트가 함께 쓰는 helper: 조건 대기와 ``asyncio.run`` mock.

:func:`until` 은 테스트의 조건 대기의 유일한 정의다(#3974). 0초의 쉼으로 헛돌면
이벤트 루프의 스레드가 같은 프로세스의 DB 스레드를 굶길 수 있어 실제로 쉰다.

``asyncio.run`` mock (#1980):

일부 CLI 테스트는 ``rows = asyncio.run(_coro())`` 형태의 인라인 coroutine
생성부를 ``patch("asyncio.run")`` 으로 가로채 반환값만 단언한다. 이때
``mock_run.return_value = X`` 만 두면 mock 이 넘어온 coroutine 을
await/close 하지 않아 GC 시점에 ``RuntimeWarning: coroutine ... was never
awaited`` + ``PytestUnraisableExceptionWarning`` 이 발생한다(#1897 zero-warning
기준 위반).

:func:`asyncio_run_returning` 은 ``side_effect`` 팩토리로, 넘어온 coroutine 을
명시적으로 close 해 해당 경고를 막고 지정한 값을 반환한다.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

from ante.bot.hook_line import HookLine

# 읽을 때 묶는다 — 테스트가 asyncio.sleep을 가짜로 바꿔도 실제로 쉰다.
_real_sleep = asyncio.sleep


class NotReachedError(AssertionError):
    """기한 안에 조건이 서지 않았다."""


async def until(
    condition: Callable[[], object],
    what: str = "",
    *,
    seconds: float = 30.0,
    each: Callable[[], object] | None = None,
    seen: Callable[[], object] | None = None,
) -> None:
    """조건이 설 때까지 1밀리초씩 실제로 쉰다.

    실제 시간 ``seconds`` 를 넘기면 기다린 것(``what``, 없으면 조건의 소스)과
    관측값(``seen``)을 적고 실패한다. ``each`` 는 조건이 서지 않은 바퀴마다 부른다.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not condition():
        if loop.time() >= end:
            observed = "" if seen is None else f" — 관측: {seen()!r}"
            raise NotReachedError(
                f"{seconds}초 안에 서지 않았다: {what or _source(condition)}{observed}"
            )
        if each is not None:
            each()
        await _real_sleep(0.001)


async def hooks_done(owner: Any) -> None:
    """봇(이나 관리자의 모든 봇)의 훅의 줄이 비기를 기다린다.

    남이 낸 이벤트의 훅은 그 발행이 끝난 뒤에 돌 수 있다(#3983).
    """
    bots = [owner]
    if hasattr(owner, "_executors"):
        bots = [e._bot for e in (*owner._executors.values(), *owner._retired)]
    lines = [line for bot in bots for line in (bot._fill_line, bot._update_line)]
    await until(lambda: not any(line._works for line in lines), "훅의 줄이 빔")


def put_lines_on(bot: Any) -> None:
    """생성자를 거치지 않은 봇에 빈 훅의 줄 둘을 단다."""
    bot._own_tasks = set()
    bot._fill_line = HookLine(bot.bot_id, "on_fill", AsyncMock())
    bot._update_line = HookLine(bot.bot_id, "on_order_update", AsyncMock())


def _source(condition: Callable[[], object]) -> str:
    try:
        return " ".join(inspect.getsource(condition).split())
    except (OSError, TypeError):
        return repr(condition)


def asyncio_run_returning(value: Any) -> Callable[..., Any]:
    """``patch("asyncio.run")`` 용 ``side_effect`` 팩토리(#1980).

    반환된 함수는 positional·keyword 로 전달된 **모든** coroutine 을
    ``close()`` 하여 'coroutine was never awaited' 경고를 막고 ``value`` 를
    반환한다. ``asyncio.run(main=coro)`` 처럼 keyword 로 넘어오거나 래퍼가
    추가 인자를 함께 전달하는 경우에도 누락 없이 닫도록 args+kwargs 를 전수
    스캔한다. ``-W error::RuntimeWarning`` 하에서도 동작하도록 coroutine 을
    확실히 닫는다.
    """

    def _run(*args: Any, **kwargs: Any) -> Any:
        for candidate in (*args, *kwargs.values()):
            if inspect.iscoroutine(candidate):
                candidate.close()
        return value

    return _run
