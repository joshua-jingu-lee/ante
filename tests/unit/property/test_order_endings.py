"""받은 요청의 끝의 속성 테스트 (#3905).

임의의 처리기(끝을 냄, 두 번 냄, 기록된 끝을 적음, 놓음, 기다림, 예외, 취소, 짝이 아닌
이벤트를 냄의 임의의 차례)와 임의의 ``refuse`` (끊기거나 예외를 냄)에 대해, 요청을
놓았으면 끝이 없고 아니면 하나다. 기록된 끝을 적은 요청에는 처리기가 끝을 더하지
않는다. 처리의 취소는 늘 올라가고 예외는 올라가지 않는다. 먼저 맡은 처리기 하나만
요청을 끝낸다.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from ante.eventbus.bus import EventBus
from ante.eventbus.ending import ENDS, SHARED, Ending, always_ends
from ante.eventbus.events import Event

STEPS = ("tell", "settle", "leave", "wait", "raise", "cut", "other", "stop")
KINDS = tuple(ENDS)

steps = st.lists(st.sampled_from(STEPS), max_size=6)
refusals = st.sampled_from(["plain", "cut_after", "raise_after"])


def _made(kind: type[Event]) -> Any:
    return kind(account_id="acc")  # type: ignore[call-arg]


def _receiver(
    bus: EventBus, kind: type[Event], plan: list[str], refusal: str, told: list[Any]
) -> Any:
    """``plan`` 대로 도는 처리기 하나."""
    done, *_, failed = ENDS[kind]

    async def refuse(_: Any, __: Any, ending: Ending, ___: BaseException) -> None:
        told.append(await ending.tell(_made(failed)))
        if refusal == "cut_after":
            raise asyncio.CancelledError
        if refusal == "raise_after":
            raise ValueError("refuse")

    @always_ends(kind, refuse)
    async def handler(_: Any, __: Any, ending: Ending) -> None:
        for step in plan:
            if step == "tell":
                told.append(await ending.tell(_made(done)))
            elif step == "settle":
                ending.settled()
            elif step == "leave":
                ending.leave()
                return
            elif step == "wait":
                await asyncio.sleep(0)
            elif step == "raise":
                raise RuntimeError("handler")
            elif step == "cut":
                raise asyncio.CancelledError
            elif step == "other":
                await ending.tell(_made(kind))
            else:
                return

    owner = SimpleNamespace(_eventbus=bus)
    return lambda event: handler(owner, event)


def _expected(plan: list[str]) -> tuple[int, bool, bool]:
    """(끝의 수, 놓았는가, 처리기가 취소로 나가는가)."""
    told = settled = False
    for step in plan:
        if step == "tell":
            told = told or not settled
        elif step == "settle":
            settled = True
        elif step == "leave":
            return int(told), True, False
        elif step == "cut":
            return int(told or not settled), False, True
        elif step in ("raise", "other", "stop"):
            break
    return int(told or not settled), False, False


def _ends(bus: EventBus, kind: type[Event]) -> int:
    return sum(isinstance(e, ENDS[kind]) for e in bus.get_history())


@given(kind=st.sampled_from(KINDS), plan=steps, refusal=refusals)
def test_a_request_ends_once_unless_it_is_left(
    kind: type[Event], plan: list[str], refusal: str
) -> None:
    bus, told = EventBus(), []

    async def run() -> bool:
        try:
            await _receiver(bus, kind, plan, refusal, told)(_made(kind))
        except asyncio.CancelledError:
            return True
        return False

    cancelled = asyncio.run(run())
    count, _, cut = _expected(plan)
    assert _ends(bus, kind) == count
    assert told.count(True) == count
    if cut:
        assert cancelled


@given(
    kind=st.sampled_from(KINDS), plans=st.tuples(steps, steps), waits=st.integers(0, 3)
)
def test_a_cut_of_the_task_ends_the_request_and_goes_up(
    kind: type[Event], plans: tuple[list[str], list[str]], waits: int
) -> None:
    """실제의 태스크를 기다리는 자리에서 취소한다."""
    bus, told = EventBus(), []
    plan = [s for s in plans[0] if s in ("tell", "wait")]
    plan += ["wait"] * (waits + 1)

    async def run() -> asyncio.Task[None]:
        handler = _receiver(bus, kind, plan, "plain", told)
        task = asyncio.ensure_future(handler(_made(kind)))
        for _ in range(waits + 1):
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait({task})
        return task

    task = asyncio.run(run())
    assert task.cancelled()
    assert _ends(bus, kind) == 1


@given(kind=st.sampled_from(sorted(SHARED, key=str)), plans=st.tuples(steps, steps))
def test_the_first_receiver_that_keeps_a_shared_request_ends_it(
    kind: type[Event], plans: tuple[list[str], list[str]]
) -> None:
    bus, first, second = EventBus(), [], []
    receivers = [
        _receiver(bus, kind, plan, "plain", told)
        for plan, told in zip(plans, (first, second), strict=True)
    ]

    async def run() -> None:
        event = _made(kind)
        for receiver in receivers:
            try:
                await receiver(event)
            except asyncio.CancelledError:
                return

    asyncio.run(run())
    count, left, _ = _expected(plans[0])
    assert first.count(True) == count
    if not left:
        assert second == []
        assert _ends(bus, kind) == count
