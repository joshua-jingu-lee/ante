"""BotRun — 봇의 한 번의 실행의 단위 테스트."""

import asyncio

import pytest

from ante.bot.run import BotRun


async def _old_stop_cancel(task: asyncio.Task[None] | None) -> None:
    """BotRun 이전의 ``Bot.stop`` 이 루프의 태스크를 취소하던 줄 그대로."""
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def test_new_run_has_number_and_open_gate():
    run = BotRun(3)
    assert run.number == 3
    assert run.task is None
    assert run.consecutive_failures == 0
    assert run.orders_closed is False


def test_gate_only_closes():
    run = BotRun(1)
    run.close_gate()
    assert run.orders_closed is True
    run.close_gate()
    assert run.orders_closed is True
    assert not hasattr(run, "open_gate")


def test_equality_and_hash_are_identity():
    a, b = BotRun(1), BotRun(1)
    assert a != b
    assert a == a
    assert {a: "a", b: "b"} == {a: "a", b: "b"}
    assert len({a, b}) == 2
    assert (("bot1", a) == ("bot1", b)) is False
    assert type(a).__eq__ is object.__eq__
    assert type(a).__hash__ is object.__hash__


async def test_begin_creates_named_task():
    ran: list[str] = []

    async def body() -> None:
        ran.append(asyncio.current_task().get_name())  # type: ignore[union-attr]

    run = BotRun(1)
    run.begin(body(), name="bot_x")
    assert run.task is not None
    await run.task
    assert ran == ["bot_x"]


async def test_cancel_without_task_is_noop():
    await BotRun(1).cancel()


async def test_cancel_finished_task_does_not_cancel():
    async def body() -> None:
        return None

    run = BotRun(1)
    run.begin(body(), name="bot_x")
    await run.task  # type: ignore[misc]
    await run.cancel()
    assert run.task is not None
    assert run.task.cancelled() is False


async def test_cancel_running_task_swallows_cancelled_error():
    entered = asyncio.Event()

    async def body() -> None:
        entered.set()
        await asyncio.Event().wait()

    run = BotRun(1)
    run.begin(body(), name="bot_x")
    await entered.wait()
    await asyncio.wait_for(run.cancel(), timeout=5.0)
    assert run.task is not None
    assert run.task.cancelled() is True


async def _cancel_from_own_task(cancel) -> tuple[str, bool]:
    holder: dict[str, asyncio.Task[None]] = {}
    outcome: list[str] = []

    async def body() -> None:
        try:
            await cancel(holder["task"])
        except BaseException as e:
            outcome.append(type(e).__name__)
            raise

    task = asyncio.create_task(body())
    holder["task"] = task
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
    except BaseException as e:
        outcome.append("outer:" + type(e).__name__)
    return "|".join(outcome), task.cancelled()


async def test_cancel_from_own_task_matches_old_stop():
    def via_run(task: asyncio.Task[None]):
        run = BotRun(1)
        run.task = task
        return run.cancel()

    assert await _cancel_from_own_task(via_run) == await _cancel_from_own_task(
        _old_stop_cancel
    )


@pytest.mark.parametrize("state", ["none", "finished", "running"])
async def test_cancel_matches_old_stop(state):
    async def finished() -> None:
        return None

    async def running() -> None:
        await asyncio.Event().wait()

    async def make() -> asyncio.Task[None] | None:
        if state == "none":
            return None
        task = asyncio.create_task(finished() if state == "finished" else running())
        await asyncio.sleep(0)
        return task

    old_task = await make()
    await _old_stop_cancel(old_task)
    run = BotRun(1)
    run.task = await make()
    await run.cancel()
    old = None if old_task is None else (old_task.done(), old_task.cancelled())
    new = None if run.task is None else (run.task.done(), run.task.cancelled())
    assert new == old
