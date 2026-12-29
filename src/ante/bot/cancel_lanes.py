"""차단기를 보는 취소와 보지 않는 취소를 두 줄로 나란히 보낸다."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable


async def in_lanes[T, R](
    items: Iterable[T],
    past_breaker: Callable[[T], bool],
    run: Callable[[list[T]], Awaitable[R]],
) -> list[R]:
    """줄마다 ``run`` 을 부르고 답을 모은다. 한 줄뿐이면 태스크를 만들지 않는다.

    한 줄의 끝은 다른 줄을 끊지 않는다. 바깥의 취소는 두 줄에 모두 간다. 예외와
    취소는 둘이 끝난 뒤에 올린다.
    """
    lanes: dict[bool, list[T]] = {}
    for item in items:
        lanes.setdefault(past_breaker(item), []).append(item)
    if len(lanes) < 2:
        return [await run(lane) for lane in lanes.values()]
    ends = await asyncio.gather(*map(run, lanes.values()), return_exceptions=True)
    done: list[R] = []
    for end in ends:
        if isinstance(end, BaseException):
            raise end
        done.append(end)
    return done
