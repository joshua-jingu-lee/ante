"""새 길에서 정지가 요청된 뒤 그 봇의 주문이 닫힌다 (#3663)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.bot import Bot, BotStatus
from ante.bot.lifecycle import Stage
from ante.core import Database
from ante.eventbus.events import (
    AccountSuspendedEvent,
    BotErrorEvent,
    BotStartedEvent,
    BotStepCompletedEvent,
    BotStopEvent,
    BotStoppedEvent,
    ExternalSignalEvent,
    OrderCancelEvent,
    OrderModifyEvent,
    OrderRequestEvent,
)
from ante.strategy import Signal, StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import ACCT, BOT, OTHER, Calls, Idle, Rig

DROPPED = "주문 요청 버림"
CODES = ["005930", "000660", "035720"]


def _signals(reasons: list[str]) -> list[Signal]:
    return [
        Signal(symbol=CODES[i], side="buy", quantity=1.0, reason=reason)
        for i, reason in enumerate(reasons)
    ]


class Stepper(Idle):
    reasons: list[str] = []
    actions = False

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps > 1:
            return await super().on_step(context)
        if Stepper.actions:
            self.ctx.cancel_order("ord-x", reason="t")
            self.ctx.modify_order("ord-y", quantity=2.0, reason="t")
        return _signals(Stepper.reasons)


class Feeder(Idle):
    meta = StrategyMeta(
        name="feeder", version="1.0.0", description="t", accepts_external_signals=True
    )
    reasons: list[str] = []

    async def on_step(self, context):
        return []

    async def on_data(self, data):
        return _signals(Feeder.reasons)


class Thrower(Idle):
    rig: Any = None
    action = "stop"

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps > 1:
            return await super().on_step(context)
        try:
            await _halt(Thrower.rig, Thrower.action)
        except asyncio.CancelledError:
            pass
        raise RuntimeError("boom")


async def _halt(rig: Rig, action: str) -> None:
    if action == "stop":
        await rig.bus.publish(BotStopEvent(account_id=ACCT, bot_id=BOT, reason="rule"))
    elif action == "suspend":
        await rig.bus.publish(
            AccountSuspendedEvent(account_id=ACCT, reason="rule", suspended_by="t")
        )
    else:
        await rig.manager.delete_bot(BOT)


def _halt_on_first(rig: Rig, action: str) -> None:
    fired: list[bool] = []

    async def rule(event: OrderRequestEvent) -> None:
        if event.bot_id != BOT or fired:
            return
        fired.append(True)
        await _halt(rig, action)

    rig.bus.subscribe(OrderRequestEvent, rule)


def _requests(rig: Rig, bot_id: str = BOT) -> list[str]:
    return [e.reason for e in rig.of(OrderRequestEvent) if e.bot_id == bot_id]


def _drops(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.getMessage().startswith(DROPPED)
    ]


def _final(action: str) -> BotStatus:
    return BotStatus.DELETED if action == "delete" else BotStatus.STOPPED


def _ended(bot: Bot, action: str = "stop") -> bool:
    task = bot._run.task
    return bot.status is _final(action) and (task is None or task.done())


async def _run_step(rig: Rig, action: str, reasons: list[str]) -> Bot:
    Stepper.reasons = reasons
    bot = await rig.create(Stepper)
    _halt_on_first(rig, action)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: _ended(bot, action))
    return bot


@pytest.fixture(autouse=True)
def _reset_gate() -> Iterator[None]:
    _clear()
    yield
    _clear()


def _clear() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Stepper.reasons = []
    Stepper.actions = False
    Feeder.reasons = []
    Thrower.rig = None
    Thrower.action = "stop"
    Holder.release = None
    Holder.data_calls = []
    Holder.fail_restart = False
    Holder.fail_stop = False


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


@pytest.mark.parametrize("action", ["stop", "suspend", "delete"])
async def test_step_signals_after_a_halt_are_dropped(
    rig: Rig, action: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    bot = await _run_step(rig, action, ["first", "second"])
    assert _requests(rig) == ["first"]
    assert bot.status is _final(action)
    drops = _drops(caplog)
    assert len(drops) == 1
    assert f"봇 {BOT} 시그널 1건" in drops[0]


async def test_step_with_three_signals_drops_the_rest(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    bot = await _run_step(rig, "stop", ["first", "second", "third"])
    assert _requests(rig) == ["first"]
    assert bot.status is BotStatus.STOPPED
    drops = _drops(caplog)
    assert len(drops) == 1
    assert f"봇 {BOT} 시그널 2건" in drops[0]


@pytest.mark.parametrize("action", ["stop", "suspend", "delete"])
async def test_on_data_signals_after_a_halt_are_dropped(
    rig: Rig, action: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    Feeder.reasons = ["first", "second"]
    bot = await rig.create(Feeder)
    await rig.start()
    _halt_on_first(rig, action)
    signal = ExternalSignalEvent(
        account_id=ACCT, bot_id=BOT, signal_id="sig", symbol="005930", action="buy"
    )
    await asyncio.wait_for(rig.bus.publish(signal), 10)
    await until(lambda: _ended(bot, action))
    assert _requests(rig) == ["first"]
    assert bot.status is _final(action)
    drops = _drops(caplog)
    assert len(drops) == 1
    assert f"봇 {BOT} 시그널 1건" in drops[0]


async def test_stop_from_another_bots_run_drops_the_rest(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    Feeder.reasons = ["first", "second"]
    Stepper.reasons = ["other"]
    bot = await rig.create(Feeder)
    await rig.create(Stepper, OTHER)
    await rig.start()
    holding = asyncio.Event()
    go = asyncio.Event()

    async def rule(event: OrderRequestEvent) -> None:
        if event.bot_id == BOT and not holding.is_set():
            holding.set()
            await go.wait()
        elif event.bot_id == OTHER and not go.is_set():
            go.set()
            await rig.bus.publish(
                BotStopEvent(account_id=ACCT, bot_id=BOT, reason="rule")
            )

    rig.bus.subscribe(OrderRequestEvent, rule)
    signal = ExternalSignalEvent(
        account_id=ACCT, bot_id=BOT, signal_id="sig", symbol="005930", action="buy"
    )
    feeding = asyncio.ensure_future(rig.bus.publish(signal))
    try:
        await until(holding.is_set)
        await asyncio.wait_for(rig.manager.start_bot(OTHER), 5)
        await until(lambda: feeding.done() and _ended(bot))
    finally:
        go.set()
        await asyncio.wait_for(feeding, 5)
    assert _requests(rig) == ["first"]
    assert _requests(rig, OTHER) == ["other"]
    assert bot.status is BotStatus.STOPPED
    drops = _drops(caplog)
    assert len(drops) == 1
    assert f"봇 {BOT} 시그널 1건" in drops[0]


@pytest.mark.parametrize("action", ["stop", "suspend", "delete"])
async def test_halted_step_sends_no_actions_and_no_success(
    rig: Rig, action: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot")
    modified: list[OrderModifyEvent] = []

    async def record(event: OrderModifyEvent) -> None:
        modified.append(event)

    rig.bus.subscribe(OrderModifyEvent, record)
    Stepper.actions = True
    await _run_step(rig, action, ["first"])
    assert _requests(rig) == ["first"]
    assert [e.order_id for e in rig.of(OrderCancelEvent)] == []
    assert modified == []
    assert [e.result for e in rig.of(BotStepCompletedEvent)] == []
    messages = [r.getMessage() for r in caplog.records]
    assert f"봇 정지 — 대기 액션 2건 버림: {BOT}" in messages


@pytest.mark.parametrize("action", ["stop", "delete"])
async def test_loop_exception_after_a_halt_is_only_logged(
    rig: Rig, action: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    Thrower.rig = rig
    Thrower.action = action
    bot = await rig.create(Thrower)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: _ended(bot, action))
    assert bot.status is _final(action)
    assert bot.error_message is None
    if action == "stop":
        assert rig.manager.get_restart_count(BOT) == 0
    assert rig.of(BotStepCompletedEvent) == []
    assert rig.of(BotErrorEvent) == []
    assert any(r.getMessage().startswith("루프 예외 무시") for r in caplog.records)


async def test_halt_while_sending_actions_sends_no_success(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    fired: list[bool] = []

    async def rule(event: OrderCancelEvent) -> None:
        if event.bot_id != BOT or fired:
            return
        fired.append(True)
        await _halt(rig, "stop")

    modified: list[str] = []

    async def record(event: OrderModifyEvent) -> None:
        modified.append(event.order_id)

    rig.bus.subscribe(OrderCancelEvent, rule)
    rig.bus.subscribe(OrderModifyEvent, record)
    Stepper.actions = True
    bot = await rig.create(Stepper)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: _ended(bot))
    assert fired == [True]
    assert "ord-x" in [e.order_id for e in rig.of(OrderCancelEvent)]
    assert modified == []
    dropped = f"주문 닫힘 — on_step 대기 액션 1건 버림: {BOT} (ord-y)"
    assert [r.getMessage() for r in caplog.records].count(dropped) == 1
    assert [e.result for e in rig.of(BotStepCompletedEvent)] == []


class Holder(Idle):
    """``on_data`` 에 들어가면 풀어 줄 때까지 붙든다. 풀리면 매수 시그널 하나."""

    meta = StrategyMeta(
        name="holder", version="1.0.0", description="t", accepts_external_signals=True
    )
    release: asyncio.Event | None = None
    data_calls: list[str] = []
    fail_restart = False
    fail_stop = False

    def on_start(self) -> None:
        super().on_start()
        if Holder.fail_restart and Calls.starts > 1:
            raise RuntimeError("restart on_start boom")

    def on_stop(self) -> None:
        super().on_stop()
        if Holder.fail_stop:
            raise RuntimeError("on_stop boom")

    async def on_step(self, context):
        return []

    async def on_data(self, data):
        Holder.data_calls.append(data["signal_id"])
        assert Holder.release is not None
        await Holder.release.wait()
        return _signals(["held"])


def _settled(rig: Rig) -> bool:
    sup = rig.sup()
    return not sup.blocking and sup.state.stage is not Stage.STOPPING


@pytest.mark.parametrize(
    "case",
    ["stop", "stopped_event", "restart", "restart_on_start_fails", "on_stop_raises"],
)
async def test_on_data_held_across_a_halt_sends_no_order(
    rig: Rig, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    release = Holder.release = asyncio.Event()
    Holder.fail_restart = case == "restart_on_start_fails"
    Holder.fail_stop = case == "on_stop_raises"
    inside: list[bool] = []
    bot = await rig.create(Holder)
    await rig.start()
    signal = ExternalSignalEvent(
        account_id=ACCT, bot_id=BOT, signal_id="sig", symbol="005930", action="buy"
    )
    feeding = asyncio.ensure_future(rig.bus.publish(signal))

    async def let_go(event: Any) -> None:
        if event.bot_id != BOT or inside:
            return
        release.set()
        await asyncio.wait({feeding}, timeout=5)
        inside.append(feeding.done())

    try:
        await until(lambda: Holder.data_calls == ["sig"], seconds=5)
        if case == "stopped_event":
            rig.bus.subscribe(BotStoppedEvent, let_go)
        if case == "restart":
            rig.bus.subscribe(BotStartedEvent, let_go)
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
        await until(
            lambda: _settled(rig) and bot.status is BotStatus.STOPPED, seconds=5
        )
        if case in ("restart", "restart_on_start_fails"):
            await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
            await until(lambda: _settled(rig) and Calls.starts == 2, seconds=5)
        if case in ("stopped_event", "restart"):
            assert inside == [True]
        release.set()
        await asyncio.wait_for(feeding, 5)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(feeding, return_exceptions=True), 5)
    assert Holder.data_calls == ["sig"]
    assert _requests(rig) == []
    drops = _drops(caplog)
    assert len(drops) == 1
    assert f"봇 {BOT} 시그널 1건" in drops[0]
    if case == "restart":
        assert bot.status is BotStatus.RUNNING
    if case == "restart_on_start_fails":
        assert bot.error_message == "restart on_start boom"
    if case == "on_stop_raises":
        assert Calls.stops == 1
