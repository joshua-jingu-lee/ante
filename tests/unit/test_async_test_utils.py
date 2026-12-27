"""조건 대기의 공용 도우미(``until``)의 테스트 (#3974)."""

from __future__ import annotations

import asyncio
import threading

import pytest

from tests.unit._async_test_utils import NotReachedError, until


async def test_it_really_sleeps_when_the_sleep_is_faked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``asyncio.sleep`` 이 가짜여도 가짜를 부르지 않고 다른 스레드의 일을 기다린다."""
    faked: list[float] = []

    async def fake(delay: float, *_: object) -> None:
        faked.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake)
    done = threading.Event()
    timer = threading.Timer(0.02, done.set)
    timer.start()
    try:
        await until(done.is_set, "다른 스레드의 신호")
    finally:
        timer.join()
    assert faked == []


async def test_a_condition_that_holds_returns_at_once() -> None:
    called: list[int] = []
    await until(lambda: True, seconds=0, each=lambda: called.append(1))
    assert called == []


async def test_each_runs_on_every_round_until_the_condition_holds() -> None:
    called: list[int] = []
    await until(lambda: len(called) == 3, each=lambda: called.append(1))
    assert called == [1, 1, 1]


async def test_the_failure_tells_what_was_awaited_and_what_was_seen() -> None:
    with pytest.raises(NotReachedError) as raised:
        await until(lambda: False, "둘째 주문", seconds=0.01, seen=lambda: ["첫째"])
    assert str(raised.value) == "0.01초 안에 서지 않았다: 둘째 주문 — 관측: ['첫째']"


async def test_the_failure_shows_the_condition_when_nothing_is_named() -> None:
    orders: list[str] = []
    with pytest.raises(NotReachedError, match=r"len\(orders\) == 2"):
        await until(lambda: len(orders) == 2, seconds=0.01)
    with pytest.raises(NotReachedError, match="is_set"):
        await until(asyncio.Event().is_set, seconds=0.01)
    future = asyncio.get_running_loop().create_future()
    with pytest.raises(NotReachedError, match="done"):
        await until(future.done, seconds=0.01)
