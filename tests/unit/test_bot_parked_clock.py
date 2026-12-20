"""관리자의 틀이 쓰는 멈춘 시계(``ParkedClock``)가 잠을 건 자리로 잠을 가르는가.

가를 수 없는 자리는 조용히 「그 밖」으로 떨어지지 않고 ``UnplacedSleepError`` 로
실패한다(#3694 — 정리가 「그 밖」만 깨우므로, 잘못 가른 상한이 정리에서 깨면
회귀가 가려진다).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from ante.bot.executor import BotEffects
from ante.bot.lifecycle import TimerKind
from ante.bot.manager import BotManager
from ante.bot.supervisor import BotSupervisor
from tests.unit._bot_supervisor_fakes import (
    ParkedClock,
    Sleep,
    UnplacedSleepError,
    classify,
    wait_closing,
)


def _frame(fn: Any, back: Any = None, **local: Any) -> Any:
    code = SimpleNamespace(co_qualname=fn.__qualname__)
    return SimpleNamespace(f_code=code, f_back=back, f_locals=local)


def _item(timer: TimerKind | None) -> Any:
    return SimpleNamespace(timer=timer)


@pytest.mark.parametrize(
    ("frame", "kind"),
    [
        (_frame(BotManager._stop_all_supervised), Sleep.CAP),
        (_frame(BotEffects._wait, _frame(BotEffects.close)), Sleep.CAP),
        (_frame(BotEffects._wait, _frame(BotEffects._expire_now)), Sleep.STEP),
        (_frame(BotEffects._wait, _frame(BotEffects._clean_once)), Sleep.STEP),
        (_frame(BotEffects._wait, _frame(BotEffects._bounded)), Sleep.STEP),
        (_frame(BotSupervisor._edit), Sleep.STEP),
        (_frame(BotSupervisor._fire, item=_item(TimerKind.DEADLINE)), Sleep.STEP),
        (_frame(BotSupervisor._fire, item=_item(TimerKind.RESET)), Sleep.OTHER),
        (_frame(BotSupervisor._fire, item=_item(TimerKind.RESTART)), Sleep.OTHER),
    ],
)
def test_each_known_place_has_its_kind(frame: Any, kind: Sleep) -> None:
    assert classify(frame) is kind


@pytest.mark.parametrize(
    "frame",
    [
        _frame(BotManager.stop_all),
        _frame(BotEffects._wait, _frame(BotEffects.fail_closed)),
        _frame(BotEffects._wait),
        _frame(BotSupervisor._fire, item=_item(None)),
        _frame(BotSupervisor._fire),
    ],
)
def test_an_unknown_place_fails_loudly(frame: Any) -> None:
    with pytest.raises(UnplacedSleepError):
        classify(frame)


async def test_the_clock_refuses_and_keeps_a_sleep_it_cannot_place() -> None:
    clock = ParkedClock()
    with pytest.raises(UnplacedSleepError, match="test_the_clock_refuses"):
        clock.sleep(1.0)
    assert len(clock.unknown) == 1
    assert clock.sleepers == []


async def test_wait_closing_gives_up_a_cancelled_close_that_does_not_end() -> None:
    """취소를 삼키는 닫기도 기한 안에 거두기를 그만두고, 원래의 실패를 사슬에 둔다."""
    release = asyncio.Event()

    async def swallows_the_cancel() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    closing = asyncio.ensure_future(swallows_the_cancel())
    waiting = asyncio.ensure_future(wait_closing(closing, ParkedClock(), 0.05))
    try:
        done, _ = await asyncio.wait({waiting}, timeout=2.0)
        assert waiting in done, "취소한 닫기를 거두는 기다림에 기한이 없다"
        error = waiting.exception()
        assert isinstance(error, AssertionError)
        assert "거두지 못했다" in str(error)
        assert isinstance(error.__cause__, AssertionError)
        assert "닫기가 끝나지 않았다" in str(error.__cause__)
    finally:
        release.set()
        await asyncio.wait({waiting, closing}, timeout=2.0)
