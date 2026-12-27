"""``ante.core.uncancelled`` 의 실행(#3781)과 취소의 판정(#3983)."""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import pytest

from ante.core.uncancelled import cancel_requested, run_to_end


class Work:
    """문이 열릴 때까지 기다렸다가 끝나는 일."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.runs = 0
        self.ended = 0
        self.error = error

    async def __call__(self) -> str:
        self.runs += 1
        self.started.set()
        await self.gate.wait()
        self.ended += 1
        if self.error is not None:
            raise self.error
        return "끝"


async def spin() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def finished(task: asyncio.Task[Any]) -> None:
    await asyncio.wait({task}, timeout=5)
    assert task.done()


async def test_returns_the_result_and_raises_the_error() -> None:
    work = Work()
    work.gate.set()
    assert await run_to_end(work()) == "끝"

    broken = Work(ValueError("안쪽"))
    broken.gate.set()
    with pytest.raises(ValueError, match="안쪽"):
        await run_to_end(broken())


@pytest.mark.parametrize("times", [1, 3])
async def test_cancels_arrive_after_the_work_has_ended(times: int) -> None:
    """한 번이든 겹치든 취소는 일이 끝난 뒤에 한 번 오르고, 일은 한 번만 돈다."""
    work = Work()
    after: list[str] = []

    async def caller() -> None:
        await run_to_end(work())
        after.append("다음")

    task = asyncio.create_task(caller())
    await work.started.wait()
    for _ in range(times):
        task.cancel()
        await spin()
        assert not task.done()
    assert work.ended == 0
    work.gate.set()
    await finished(task)
    assert task.cancelled()
    assert (work.runs, work.ended, after) == (1, 1, [])


async def test_a_cancel_before_the_first_step_still_runs_the_work() -> None:
    """``run_to_end`` 에 든 뒤라면 첫 걸음 앞의 취소도 일의 끝까지 미룬다."""
    work = Work()
    work.gate.set()

    async def caller() -> None:
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        await run_to_end(work())

    task = asyncio.create_task(caller())
    await finished(task)
    assert task.cancelled()
    assert work.ended == 1


async def test_a_cancel_and_an_error_together_raise_the_cancel_with_its_cause() -> None:
    """취소를 올리고, 일의 예외는 원인에 남기며 회수되지 않은 예외로 두지 않는다."""
    reported: list[str] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _, context: reported.append(context["message"]))
    try:
        work = Work(ValueError("안쪽"))
        caught: list[BaseException | None] = []

        async def caller() -> None:
            try:
                await run_to_end(work())
            except asyncio.CancelledError as cancelled:
                caught.append(cancelled.__cause__)
                raise

        task = asyncio.create_task(caller())
        await work.started.wait()
        task.cancel()
        await spin()
        work.gate.set()
        await finished(task)
        assert task.cancelled()
        assert [str(cause) for cause in caught] == ["안쪽"]
        caught.clear()
        del task
        gc.collect()
        await spin()
        assert reported == []
    finally:
        loop.set_exception_handler(None)


async def test_a_timeout_around_it_waits_for_the_work() -> None:
    """바깥의 기한은 일이 끝난 뒤에 ``TimeoutError`` 로 답한다."""
    work = Work()

    async def bounded() -> None:
        async with asyncio.timeout(0):
            await run_to_end(work())

    task = asyncio.create_task(bounded())
    await work.started.wait()
    await spin()
    assert not task.done()
    work.gate.set()
    await finished(task)
    assert isinstance(task.exception(), TimeoutError)
    assert work.ended == 1


@pytest.mark.parametrize("times", [0, 1, 2])
async def test_asking_where_a_cancel_came_from_changes_nothing(times: int) -> None:
    """판정은 읽기만 한다. 거듭 물어도 답과 밖에서 온 취소의 수가 그대로다."""
    inner: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    seen: list[tuple[bool, int]] = []

    async def body() -> None:
        try:
            await inner
        except asyncio.CancelledError:
            task = asyncio.current_task()
            assert task is not None
            for _ in range(3):
                seen.append((cancel_requested(), task.cancelling()))

    task = asyncio.create_task(body())
    await spin()
    for _ in range(times):
        task.cancel()
    inner.cancel()
    await finished(task)
    assert seen == [(times > 0, times)] * 3
