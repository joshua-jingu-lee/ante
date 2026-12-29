"""새 길에서 버려지는 전략 인스턴스의 ``on_stop`` 이 더한 대기 액션은 버린다 (#3675)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from ante.bot import Bot, BotStatus
from ante.bot.lifecycle import Desired, Intent, IntentReason, RunEnded, Stage
from ante.core import Database
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotErrorEvent,
    BotStepCompletedEvent,
    OrderCancelEvent,
    OrderModifyEvent,
    OrderRequestEvent,
)
from ante.strategy import Signal
from tests.unit._async_test_utils import hooks_done, until
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    CLOSED_TITLE,
    COOLDOWN,
    Calls,
    Idle,
    Raiser,
    Rig,
    fill,
)

ON_STOP_DROP = "옛 전략 인스턴스 버림 — on_stop 대기 액션"
STOP_DROP = "봇 정지 — 대기 액션"
ON_STOP_IDS = {"ord-on-stop", "ord-mod"}
START_DROP = "시작 실패 인스턴스 — on_stop 대기 액션"


class Flags:
    """테스트마다 비우는 전략의 갈림."""

    raises = False
    start_fails_once = False


class OnStopActs(Idle):
    """``on_stop`` 에서 취소 하나와 정정 하나를 더한다."""

    def on_stop(self) -> None:
        super().on_stop()
        self.ctx.cancel_order("ord-on-stop", "on_stop의 취소")
        self.ctx.modify_order("ord-mod", quantity=2.0, reason="on_stop의 정정")
        if Flags.raises:
            raise RuntimeError("on_stop boom")


class FailFirst(OnStopActs):
    """첫 스텝에 취소 하나를 쌓고 실패한다. 그 뒤의 스텝은 시그널 없이 끝난다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            self.ctx.cancel_order("ord-before", "실패 전의 취소")
            raise RuntimeError("boom once")
        return []


class HoldFirst(OnStopActs):
    """첫 스텝에 취소 하나를 쌓고 멈춘다. 그 뒤의 스텝은 시그널 없이 끝난다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            self.ctx.cancel_order("ord-before", "멈추기 전의 취소")
            await asyncio.Event().wait()
        return []


class StartFailsOnce(OnStopActs):
    """첫 ``on_start`` 는 취소 하나를 쌓고 실패한다. 스텝은 시그널 없이 끝난다."""

    def on_start(self) -> None:
        super().on_start()
        if Flags.start_fails_once:
            Flags.start_fails_once = False
            self.ctx.cancel_order("ord-before", "시작 실패 전의 취소")
            raise RuntimeError("start boom")

    async def on_step(self, context):
        return []


def _clear() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Flags.raises = False
    Flags.start_fails_once = False


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    _clear()
    yield
    _clear()


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        await made.setup()
        made.bus.subscribe(OrderModifyEvent, made._record)
        yield made
    finally:
        await made.close()


def _pending(rig: Rig) -> list[str]:
    return [a.order_id for a in rig.manager._bots[BOT]._ctx._pending_actions]


def _sent(rig: Rig) -> list[str]:
    return [e.order_id for e in rig.of(OrderCancelEvent) if e.reason != "bot_stopped"]


def _modified(rig: Rig) -> list[str]:
    return [e.order_id for e in rig.of(OrderModifyEvent)]


def _results(rig: Rig) -> list[str]:
    return [e.result for e in rig.of(BotStepCompletedEvent)]


def _logs(caplog: pytest.LogCaptureFixture, head: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(head)]


async def _into_restart_wait(rig: Rig) -> None:
    await rig.create(FailFirst)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT


async def test_failure_into_restart_wait_keeps_only_the_actions_before_on_stop(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    await _into_restart_wait(rig)
    assert Calls.stops == 1
    assert _pending(rig) == ["ord-before"]
    assert _logs(caplog, ON_STOP_DROP) == [f"{ON_STOP_DROP} 2건 버림: {BOT}"]
    assert _logs(caplog, STOP_DROP) == []


@pytest.mark.parametrize("path", ["cooldown", "resume"])
async def test_next_run_sends_only_the_actions_before_on_stop(
    rig: Rig, path: str
) -> None:
    await _into_restart_wait(rig)
    if path == "cooldown":
        rig.clock.fire(COOLDOWN)
    else:
        await asyncio.wait_for(rig.manager.resume_bot(BOT), 5)
    await until(lambda: "success" in _results(rig))
    assert _sent(rig) == ["ord-before"]
    assert _modified(rig) == []
    assert _pending(rig) == []


async def test_on_stop_error_keeps_the_actions_before_it(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    Flags.raises = True
    caplog.set_level(logging.WARNING, logger="ante.bot")
    await _into_restart_wait(rig)
    assert _pending(rig) == ["ord-before"]
    assert _logs(caplog, "on_stop 실패 — 정지는 마친다")
    assert _logs(caplog, ON_STOP_DROP) == [f"{ON_STOP_DROP} 2건 버림: {BOT}"]
    await asyncio.wait_for(rig.manager.resume_bot(BOT), 5)
    await until(lambda: "success" in _results(rig))
    assert _sent(rig) == ["ord-before"]
    assert _modified(rig) == []


async def test_failure_with_auto_restart_off_sends_nothing(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    bot = await rig.create(FailFirst, auto_restart=False)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.sup().state.stage is Stage.IDLE)
    assert bot.status is BotStatus.STOPPED
    assert _pending(rig) == []
    assert _sent(rig) == [] and _modified(rig) == []
    assert _logs(caplog, ON_STOP_DROP) == [f"{ON_STOP_DROP} 2건 버림: {BOT}"]
    assert _logs(caplog, STOP_DROP) == [f"{STOP_DROP} 1건 버림: {BOT}"]


async def _halt(rig: Rig, how: str) -> None:
    if how == "stop":
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    elif how == "delete":
        await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    elif how == "suspend":
        event = AccountSuspendedEvent(account_id=ACCT, reason="rule", suspended_by="t")
        await asyncio.wait_for(rig.bus.publish(event), 5)
        await until(lambda: rig.sup().state.stage is Stage.IDLE)
    else:
        await rig.shut()


@pytest.mark.parametrize("how", ["stop", "delete", "suspend", "shutdown"])
async def test_halting_a_run_sends_no_on_stop_action(
    rig: Rig, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    bot = await rig.create(HoldFirst)
    await rig.start()
    await until(lambda: bot._ctx._pending_actions != [])
    await _halt(rig, how)
    assert Calls.stops == 1
    assert _logs(caplog, ON_STOP_DROP) == [f"{ON_STOP_DROP} 2건 버림: {BOT}"]
    held = [a.order_id for a in bot._ctx._pending_actions]
    if how == "shutdown":
        assert held == ["ord-before"]
        assert _logs(caplog, STOP_DROP) == []
    else:
        assert held == []
        assert _logs(caplog, STOP_DROP) == [f"{STOP_DROP} 1건 버림: {BOT}"]
    if how == "stop":
        await rig.start()
        await until(lambda: "success" in _results(rig))
    assert _sent(rig) == [] and _modified(rig) == []


@pytest.mark.parametrize("how", ["stop", "delete"])
async def test_halting_in_restart_wait_sends_nothing(
    rig: Rig, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    await _into_restart_wait(rig)
    bot = rig.manager._bots[BOT]
    await _halt(rig, how)
    assert Calls.stops == 1
    assert bot._ctx._pending_actions == []
    assert _logs(caplog, STOP_DROP) == [f"{STOP_DROP} 1건 버림: {BOT}"]
    if how == "stop":
        await rig.start()
        await until(lambda: "success" in _results(rig))
    assert _sent(rig) == [] and _modified(rig) == []


async def test_on_start_failure_keeps_the_actions_before_on_stop(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    Flags.start_fails_once = True
    caplog.set_level(logging.WARNING, logger="ante.bot")
    await rig.create(StartFailsOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert Calls.stops == 1
    assert _pending(rig) == ["ord-before"]
    assert _logs(caplog, START_DROP) == [f"{START_DROP} 2건 버림: {BOT}"]
    assert _logs(caplog, ON_STOP_DROP) == []
    rig.clock.fire(COOLDOWN)
    await until(lambda: "success" in _results(rig))
    assert Calls.stops == 1
    assert _logs(caplog, START_DROP) == [f"{START_DROP} 2건 버림: {BOT}"]
    assert _sent(rig) == ["ord-before"]
    assert _modified(rig) == []


async def test_rebind_discard_keeps_the_actions_before_on_stop(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    bot = await rig.create(OnStopActs, auto_restart=False)
    bot.strategy = OnStopActs(ctx=bot._ctx)
    assert Calls.stops == 0 and not bot._strategy_stopped
    bot._ctx.cancel_order("ord-kept", "교체 전의 취소")
    bot.rebind_strategy("s-other", Idle)
    assert Calls.stops == 1 and bot.strategy is None
    assert _pending(rig) == ["ord-kept"]
    assert _logs(caplog, ON_STOP_DROP) == [f"{ON_STOP_DROP} 2건 버림: {BOT}"]
    assert _sent(rig) == [] and _modified(rig) == []


class StartFails(Idle):
    """``on_start`` 가 늘 실패한다."""

    def on_start(self) -> None:
        super().on_start()
        raise RuntimeError("start boom")


class FailThenStartFails(Idle):
    """첫 실행은 스텝에서 실패하고, 다시 시작한 실행은 ``on_start`` 에서 실패한다."""

    def on_start(self) -> None:
        super().on_start()
        if Calls.starts > 1:
            raise RuntimeError("start boom")

    async def on_step(self, context):
        raise RuntimeError("boom")


async def _failed_on_start(rig: Rig, where: str) -> Bot:
    bot = await rig.create(StartFails, auto_restart=where == "wait")
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    if where == "wait":
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
        assert rig.sup().state.stage is Stage.RESTART_WAIT
    else:
        await until(
            lambda: rig.of(BotErrorEvent) != [] and rig.sup().state.stage is Stage.IDLE
        )
    assert Calls.starts == 1
    return bot


_END_PATHS = [
    ("idle", "delete"),
    ("idle", "shutdown"),
    ("wait", "stop"),
    ("wait", "suspend"),
    ("wait", "delete"),
]


@pytest.mark.parametrize(
    ("where", "how"), _END_PATHS, ids=[f"{w}_{h}" for w, h in _END_PATHS]
)
async def test_failed_on_start_instance_gets_on_stop_once_on_every_end_path(
    rig: Rig, where: str, how: str
) -> None:
    await _failed_on_start(rig, where)
    await _halt(rig, how)
    if how == "delete":
        assert rig.manager.get_bot(BOT) is None
    assert Calls.starts == 1
    assert Calls.stops == 1


async def test_failed_on_start_instance_is_not_stopped_again_by_rebind(
    rig: Rig,
) -> None:
    bot = await _failed_on_start(rig, "idle")
    failed = bot.strategy
    assert failed is not None
    bot.rebind_strategy("s-other", Idle)
    assert bot.strategy is None
    assert Calls.stops == 1


async def test_failed_on_start_instance_is_not_stopped_again_by_the_next_start(
    rig: Rig,
) -> None:
    Flags.start_fails_once = True
    bot = await rig.create(StartFailsOnce, auto_restart=False)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(
        lambda: rig.of(BotErrorEvent) != [] and rig.sup().state.stage is Stage.IDLE
    )
    failed = bot.strategy
    await rig.start()
    assert bot.strategy is not failed
    assert Calls.starts == 2
    assert Calls.stops == 1


async def test_fail_closed_after_a_failed_on_start_does_not_stop_it_again(
    rig: Rig,
) -> None:
    bot = await rig.create(FailThenStartFails)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert Calls.stops == 1
    raiser = Raiser(bot)
    raiser.raise_on = lambda e: isinstance(e, RunEnded) and e.run == 2
    rig.sup()._transition = raiser
    rig.clock.fire(COOLDOWN)
    executor = rig.manager._executors[BOT]
    await until(
        lambda: rig.notes(CLOSED_TITLE) != [] and executor.orphans == frozenset()
    )
    assert Calls.starts == 2
    assert Calls.stops == 2


class StartAndStopFail(Idle):
    """``on_start`` 와 ``on_stop`` 이 둘 다 실패한다."""

    def on_start(self) -> None:
        super().on_start()
        raise RuntimeError("start boom")

    def on_stop(self) -> None:
        super().on_stop()
        raise RuntimeError("stop boom")


async def test_on_start_error_is_the_failure_even_if_on_stop_also_raises(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    bot = await rig.create(StartAndStopFail, auto_restart=False)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(
        lambda: rig.of(BotErrorEvent) != [] and rig.sup().state.stage is Stage.IDLE
    )
    assert Calls.starts == 1 and Calls.stops == 1
    assert bot.error_message == "start boom"
    assert [e.error_message for e in rig.of(BotErrorEvent)] == ["start boom"]
    failed = [
        r
        for r in caplog.records
        if r.getMessage().startswith("on_stop 실패 — 시작에 실패한 인스턴스를 버린다")
    ]
    assert len(failed) == 1
    assert failed[0].exc_info is not None
    assert str(failed[0].exc_info[1]) == "stop boom"


class FillAfterStop(Idle):
    """``on_fill`` 에서 자기를 적고 매도 시그널 하나를 낸다. 깃발로 실패시킨다."""

    made: list[FillAfterStop] = []
    stopped: list[FillAfterStop] = []
    filled: list[FillAfterStop] = []
    ctor_fails = False
    start_fails = False
    step_fails = False

    def __init__(self, ctx: object) -> None:
        if FillAfterStop.ctor_fails:
            raise RuntimeError("ctor boom")
        super().__init__(ctx)
        FillAfterStop.made.append(self)

    def on_start(self) -> None:
        super().on_start()
        if FillAfterStop.start_fails:
            raise RuntimeError("start boom")

    def on_stop(self) -> None:
        super().on_stop()
        FillAfterStop.stopped.append(self)

    async def on_step(self, context):
        if FillAfterStop.step_fails:
            raise RuntimeError("boom")
        return await super().on_step(context)

    async def on_fill(self, fill):
        FillAfterStop.filled.append(self)
        return [Signal(symbol="005930", side="sell", quantity=1.0, reason="follow")]


@pytest.fixture
def fill_after_stop() -> Iterator[type[FillAfterStop]]:
    def clear() -> None:
        FillAfterStop.made = []
        FillAfterStop.stopped = []
        FillAfterStop.filled = []
        FillAfterStop.ctor_fails = False
        FillAfterStop.start_fails = False
        FillAfterStop.step_fails = False

    clear()
    yield FillAfterStop
    clear()


def _follow_ups(rig: Rig) -> list[tuple[str, str, str]]:
    return [(e.bot_id, e.side, e.reason) for e in rig.of(OrderRequestEvent)]


async def _start_failed(rig: Rig, wait: bool) -> None:
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    if wait:
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
        assert rig.sup().state.stage is Stage.RESTART_WAIT
    else:
        await until(
            lambda: rig.of(BotErrorEvent) != [] and rig.sup().state.stage is Stage.IDLE
        )


_FILL_CELLS = [
    "stopped",
    "run_failed_wait",
    "start_failed_idle",
    "start_failed_wait",
    "ctor_failed",
]


@pytest.mark.parametrize("cell", _FILL_CELLS)
async def test_fill_reaches_the_instance_that_got_on_stop(
    rig: Rig, fill_after_stop: type[FillAfterStop], cell: str
) -> None:
    cls = fill_after_stop
    await rig.create(cls, auto_restart=cell.endswith("_wait"))
    bot = rig.manager._bots[BOT]
    if cell == "run_failed_wait":
        cls.step_fails = True
        await _start_failed(rig, wait=True)
    else:
        await rig.start()
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
        if cell != "stopped":
            cls.ctor_fails = cell == "ctor_failed"
            cls.start_fails = cell.startswith("start_failed")
            await _start_failed(rig, wait=cell.endswith("_wait"))
    expected = cls.made[1] if cell.startswith("start_failed") else cls.made[0]
    assert len(cls.made) == (2 if cell.startswith("start_failed") else 1)
    assert bot.strategy is expected
    assert cls.stopped == cls.made
    await asyncio.wait_for(rig.bus.publish(fill()), 5)
    await hooks_done(rig.manager)
    assert cls.filled == [expected]
    assert _follow_ups(rig) == [(BOT, "sell", "follow")]
    if cell == "start_failed_idle":
        assert bot.status is BotStatus.STOPPED
        cls.start_fails = False
        await rig.start()
        assert bot.status is BotStatus.RUNNING
        assert Calls.stops == 2
        assert Calls.starts == 3


async def test_fill_while_stopping_reaches_the_instance_that_got_on_stop(
    rig: Rig, fill_after_stop: type[FillAfterStop]
) -> None:
    cls = fill_after_stop
    await rig.create(cls)
    await rig.start()
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.cancel_seen == ["ord-1"])
    assert rig.sup().state.stage is Stage.STOPPING
    assert cls.stopped == cls.made
    await asyncio.wait_for(rig.bus.publish(fill()), 5)
    await hooks_done(rig.manager)
    assert cls.filled == cls.made
    assert _follow_ups(rig) == [(BOT, "sell", "follow")]
    rig.cancel_gate.set()
    await asyncio.wait_for(stopping, 5)


async def test_follow_up_after_on_stop_is_dropped_until_the_stop_is_handled(
    rig: Rig, fill_after_stop: type[FillAfterStop]
) -> None:
    cls = fill_after_stop
    await rig.create(cls)
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    handled = rig.sup().handled
    bot = rig.manager._bots[BOT]
    blocked, bot._blocked = bot._blocked, lambda: True
    rig.sup().put(Intent(Desired.STOP, IntentReason.COMMAND, None))
    await asyncio.wait_for(rig.bus.publish(fill()), 5)
    await hooks_done(rig.manager)
    bot._blocked = blocked
    assert cls.filled == cls.made
    assert _follow_ups(rig) == []
    await until(lambda: rig.sup().handled == handled + 1)
    await asyncio.wait_for(rig.bus.publish(fill()), 5)
    await hooks_done(rig.manager)
    assert cls.filled == cls.made * 2
    assert _follow_ups(rig) == [(BOT, "sell", "follow")]
