"""새 길에서 실행이 실패로 끝나면 감독자가 처리하기 전부터 주문이 닫힌다 (#3689)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from ante.bot import Bot, BotConfig, BotStatus
from ante.bot.exceptions import BotError
from ante.bot.lifecycle import Stage
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    BotErrorEvent,
    BotRestartExhaustedEvent,
    BotStartedEvent,
    BotStepCompletedEvent,
    ExternalSignalEvent,
    OrderRequestEvent,
)
from ante.strategy import Signal, StrategyContext, StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    COOLDOWN,
    RUN_TIMEOUT,
    Calls,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Idle,
    Rig,
)

INTERVAL = 777
ERROR_TITLE = "봇 에러"
_real_sleep = asyncio.sleep


class Probe(Idle):
    meta = StrategyMeta(
        name="probe", version="1.0.0", description="t", accepts_external_signals=True
    )
    mode: str | None = None
    hold: asyncio.Event | None = None
    entered: asyncio.Event | None = None
    hold_data: dict[str, asyncio.Event] = {}
    data_entered: asyncio.Event | None = None
    data_calls: list[str] = []

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps > 1:
            return []
        if Probe.entered is not None:
            Probe.entered.set()
        if Probe.hold is not None:
            await Probe.hold.wait()
        if Probe.mode == "raise":
            raise RuntimeError("boom")
        if Probe.mode == "cancel":
            raise asyncio.CancelledError()
        if Probe.mode == "timeout":
            raise TimeoutError()
        if Probe.mode == "overflow":
            return [Signal(symbol="005930", side="buy", quantity=1.0)] * 2
        return []

    async def on_data(self, data):
        signal_id = data["signal_id"]
        Probe.data_calls.append(signal_id)
        gate = Probe.hold_data.get(signal_id)
        if gate is not None:
            if Probe.data_entered is not None:
                Probe.data_entered.set()
            await gate.wait()
        return [Signal(symbol="005930", side="buy", quantity=1.0, reason=signal_id)]


class StartFails(Probe):
    def on_start(self) -> None:
        super().on_start()
        raise RuntimeError("start failed")


class MadeOnce(Probe):
    fail = False

    def __init__(self, ctx: StrategyContext) -> None:
        if MadeOnce.fail:
            raise RuntimeError("init failed")
        super().__init__(ctx=ctx)

    async def on_step(self, context):
        await asyncio.Event().wait()
        return []


class FailingPortfolio(FakePortfolioView):
    """``raise_for`` 태스크의 조회만 실패시킨다."""

    def __init__(self) -> None:
        self.raise_for: object = None

    def get_positions(self, bot_id):
        if asyncio.current_task() is self.raise_for:
            raise RuntimeError("portfolio lookup failed")
        return {}


class IntervalGate:
    """실행 간격의 대기만 사건으로 붙드는 가짜 sleep(다른 값은 실제 sleep)."""

    def __init__(self) -> None:
        self.sleeping: dict[object, asyncio.Event] = {}

    async def sleep(self, delay: float, *args: Any) -> Any:
        if delay != INTERVAL:
            return await _real_sleep(delay, *args)
        task = asyncio.current_task()
        wake = asyncio.Event()
        self.sleeping[task] = wake
        try:
            await wake.wait()
        finally:
            self.sleeping.pop(task, None)


def _clear() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Probe.mode = None
    Probe.hold = None
    Probe.entered = None
    Probe.hold_data = {}
    Probe.data_entered = None
    Probe.data_calls = []
    MadeOnce.fail = False


@pytest.fixture(autouse=True)
def _reset_probe() -> Iterator[None]:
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
        yield made
    finally:
        await made.close()


def _config(**values: Any) -> BotConfig:
    merged = {
        "step_timeout_seconds": RUN_TIMEOUT,
        "restart_cooldown_seconds": COOLDOWN,
        "max_restart_attempts": 2,
        "interval_seconds": INTERVAL,
        **values,
    }
    return BotConfig(bot_id=BOT, strategy_id=f"s-{BOT}", account_id=ACCT, **merged)


def _ctx(portfolio: FakePortfolioView | None = None) -> StrategyContext:
    return StrategyContext(
        bot_id=BOT,
        data_provider=FakeDataProvider(),
        portfolio=portfolio or FakePortfolioView(),
        order_view=FakeOrderView(),
    )


async def _create(
    rig: Rig,
    strategy: type[Probe] = Probe,
    portfolio: FakePortfolioView | None = None,
    **values: Any,
) -> Bot:
    return await rig.manager.create_bot(_config(**values), strategy, _ctx(portfolio))


def _signal(signal_id: str) -> ExternalSignalEvent:
    return ExternalSignalEvent(
        account_id=ACCT, bot_id=BOT, signal_id=signal_id, symbol="005930", action="buy"
    )


def _orders(rig: Rig, signal_id: str) -> list[OrderRequestEvent]:
    return [e for e in rig.of(OrderRequestEvent) if e.reason == signal_id]


async def _failure_handled(rig: Rig, auto_restart: bool) -> None:
    if auto_restart:
        await until(lambda: rig.clock.live(COOLDOWN) == 1)
    else:
        await until(lambda: rig.sup().state.stage is Stage.IDLE)


async def _signal_waits_through_failure(
    rig: Rig, bot: Bot, waits_in_report: bool = False
) -> list[bool]:
    await rig.start()
    assert Probe.entered is not None and Probe.hold is not None
    await asyncio.wait_for(Probe.entered.wait(), 10)
    publisher = asyncio.ensure_future(rig.bus.publish(_signal("sig")))
    waited: list[bool] = []

    async def wait_in_report(event: BotStepCompletedEvent) -> None:
        if event.result == "error" and not waited:
            waited.append(True)
            await asyncio.wait_for(asyncio.shield(publisher), 10)

    if waits_in_report:
        rig.bus.subscribe(BotStepCompletedEvent, wait_in_report, priority=1000)
    try:
        await until(lambda: bot._signal_lock._waiters)
        Probe.hold.set()
        await asyncio.wait_for(asyncio.shield(publisher), 10)
    finally:
        Probe.hold.set()
        await asyncio.wait_for(publisher, 10)
    return waited


def _hold_first_step(mode: str) -> None:
    Probe.mode = mode
    Probe.hold = asyncio.Event()
    Probe.entered = asyncio.Event()


@pytest.mark.parametrize("auto_restart", [True, False])
async def test_waiting_signal_is_dropped_after_a_loop_exception(
    rig: Rig, auto_restart: bool
) -> None:
    """잠금 안의 예외로 실패한 실행을 기다리던 시그널은 처리되지 않는다."""
    _hold_first_step("raise")
    bot = await _create(rig, auto_restart=auto_restart)
    await _signal_waits_through_failure(rig, bot)
    await _failure_handled(rig, auto_restart)
    assert bot.status is (BotStatus.ERROR if auto_restart else BotStatus.STOPPED)
    assert Probe.data_calls == []
    assert _orders(rig, "sig") == []


async def test_signal_woken_while_a_loop_exception_is_reported_is_dropped(
    rig: Rig,
) -> None:
    """실패를 알리는 동안 잠금을 얻은 시그널도 처리되지 않는다."""
    _hold_first_step("raise")
    bot = await _create(rig, auto_restart=False)
    waited = await _signal_waits_through_failure(rig, bot, waits_in_report=True)
    await _failure_handled(rig, False)
    assert waited == [True]
    assert Probe.data_calls == []
    assert _orders(rig, "sig") == []
    assert [e.result for e in rig.of(BotStepCompletedEvent)] == ["error"]


@pytest.mark.parametrize("auto_restart", [True, False])
async def test_on_data_finishing_while_a_failure_is_reported_sends_no_order(
    rig: Rig, auto_restart: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실패를 알리는 동안 끝난 시그널 처리의 주문 요청은 나가지 않는다."""
    gate = IntervalGate()
    monkeypatch.setattr(asyncio, "sleep", gate.sleep)
    portfolio = FailingPortfolio()
    Probe.hold_data = {"sig": asyncio.Event()}
    Probe.data_entered = asyncio.Event()
    bot = await _create(rig, portfolio=portfolio, auto_restart=auto_restart)
    await rig.start()
    loop_task = bot._run.task
    await until(lambda: loop_task in gate.sleeping)
    publisher = asyncio.ensure_future(rig.bus.publish(_signal("sig")))
    released: list[bool] = []

    async def release_while_reporting(event: BotStepCompletedEvent) -> None:
        if event.result == "error" and not released:
            released.append(True)
            Probe.hold_data["sig"].set()
            await asyncio.wait_for(asyncio.shield(publisher), 10)

    rig.bus.subscribe(BotStepCompletedEvent, release_while_reporting, priority=1000)
    try:
        await asyncio.wait_for(Probe.data_entered.wait(), 10)
        portfolio.raise_for = loop_task
        gate.sleeping[loop_task].set()
        await _failure_handled(rig, auto_restart)
        await asyncio.wait_for(asyncio.shield(publisher), 10)
    finally:
        Probe.hold_data["sig"].set()
        await asyncio.wait_for(publisher, 10)
    assert released == [True]
    assert Probe.data_calls == ["sig"]
    assert _orders(rig, "sig") == []


@pytest.mark.parametrize("mode", ["timeout", "overflow"])
async def test_waiting_signal_is_dropped_after_a_consecutive_limit(
    rig: Rig, mode: str
) -> None:
    """연속 한도로 실패한 실행을 기다리던 시그널은 처리되지 않는다."""
    _hold_first_step(mode)
    bot = await _create(rig, max_signals_per_step=1)
    bot._max_consecutive_failures = 1
    await _signal_waits_through_failure(rig, bot)
    await _failure_handled(rig, True)
    assert [e.result for e in rig.of(BotStepCompletedEvent)] == [
        "timeout" if mode == "timeout" else "signal_overflow"
    ]
    assert Probe.data_calls == []
    assert _orders(rig, "sig") == []


async def test_signal_during_a_failed_start_is_not_processed(rig: Rig) -> None:
    """``on_start`` 가 실패한 첫 실행의 시그널은 처리되지 않는다."""
    sent: list[bool] = []

    async def signal_while_starting(event: BotStartedEvent) -> None:
        if not sent:
            sent.append(True)
            await asyncio.wait_for(rig.bus.publish(_signal("sig")), 10)

    rig.bus.subscribe(BotStartedEvent, signal_while_starting, priority=1000)
    await _create(rig, StartFails, auto_restart=False)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await _failure_handled(rig, False)
    assert sent == [True]
    assert Probe.data_calls == []
    assert _orders(rig, "sig") == []
    assert len(rig.notes(ERROR_TITLE)) == 1


async def test_waiting_signal_is_dropped_after_a_cancel_from_the_strategy(
    rig: Rig,
) -> None:
    """전략에서 올라온 취소로 실패한 실행을 기다리던 시그널은 처리되지 않는다."""
    _hold_first_step("cancel")
    bot = await _create(rig, auto_restart=False)
    await _signal_waits_through_failure(rig, bot)
    await _failure_handled(rig, False)
    assert Probe.data_calls == []
    assert _orders(rig, "sig") == []
    assert rig.of(BotStepCompletedEvent) == []
    assert len(rig.notes(ERROR_TITLE)) == 1


@pytest.mark.parametrize("auto_restart", [True, False])
async def test_failure_reports_are_unchanged(rig: Rig, auto_restart: bool) -> None:
    """실패의 스텝 이벤트와 오류 이벤트와 알림과 재시작 정책은 그대로다."""
    Probe.mode = "raise"
    bot = await _create(rig, auto_restart=auto_restart)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await _failure_handled(rig, auto_restart)
    steps = rig.of(BotStepCompletedEvent)
    assert [(e.result, e.message) for e in steps] == [("error", "boom")]
    assert len(rig.of(BotErrorEvent)) == 1
    assert [n.message for n in rig.notes(ERROR_TITLE)] == [f"봇 `{BOT}`\nboom"]
    assert bot.error_message == "boom"
    if auto_restart:
        assert bot.status is BotStatus.ERROR
    else:
        assert bot.status is BotStatus.STOPPED
        assert len(rig.of(BotRestartExhaustedEvent)) == 1


async def test_restarted_run_sends_orders(rig: Rig) -> None:
    """실패 뒤 다시 시작한 실행의 시그널은 주문 요청이 된다."""
    Probe.mode = "raise"
    bot = await _create(rig)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await _failure_handled(rig, True)
    rig.clock.fire(COOLDOWN)
    await until(lambda: rig.sup().state.stage is Stage.RUNNING and Calls.steps == 2)
    assert bot._run.number == 2
    await asyncio.wait_for(rig.bus.publish(_signal("sig")), 10)
    assert Probe.data_calls == ["sig"]
    assert [e.reason for e in rig.of(OrderRequestEvent)] == ["sig"]


@pytest.fixture
async def bare() -> AsyncIterator[Bot]:
    bot = Bot(_config(), MadeOnce, _ctx(), EventBus())
    bot.status = BotStatus.RUNNING
    try:
        yield bot
    finally:
        for task in asyncio.all_tasks():
            if task.get_name() == f"bot_{BOT}" and not task.done():
                task.cancel()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)


async def _first_run_ended(bot: Bot) -> None:
    run = bot.begin_run(1)
    run.close_gate()
    await asyncio.wait_for(run.cancel(), 5)


async def test_failed_restart_does_not_hand_signals_to_the_stopped_instance(
    bare: Bot,
) -> None:
    """재시작의 생성자가 실패하면 정지 콜백을 받은 옛 인스턴스에 시그널이 안 간다."""
    await _first_run_ended(bare)
    MadeOnce.fail = True
    with pytest.raises(RuntimeError, match="init failed"):
        bare.begin_run(2)
    await asyncio.wait_for(bare.on_external_signal(_signal("sig")), 5)
    assert Calls.stops == 1
    assert Probe.data_calls == []


async def test_refused_resume_does_not_hand_signals_to_the_old_instance(
    bare: Bot,
) -> None:
    """묶인 전략이 달라 거부된 재개는 옛 인스턴스에 시그널을 넘기지 않는다."""
    await _first_run_ended(bare)
    bare.config = dataclasses.replace(bare.config, strategy_id="s-other")
    with pytest.raises(BotError):
        bare.begin_run(2)
    await asyncio.wait_for(bare.on_external_signal(_signal("sig")), 5)
    assert Probe.data_calls == []


async def test_signal_while_a_restart_publishes_started_is_sent(rig: Rig) -> None:
    """정지 뒤 다시 시작의 시작 이벤트를 내는 동안 온 시그널은 주문 요청이 된다."""
    bot = await _create(rig)
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    await until(lambda: bot.status is BotStatus.STOPPED, seconds=5)
    sent: list[bool] = []

    async def signal_while_starting(event: BotStartedEvent) -> None:
        if event.bot_id != BOT or sent:
            return
        await asyncio.wait_for(rig.bus.publish(_signal("sig")), 5)
        sent.append(True)

    rig.bus.subscribe(BotStartedEvent, signal_while_starting, priority=1000)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: sent == [True], seconds=5)
    assert bot._run.number == 2
    assert Probe.data_calls == ["sig"]
    assert [e.reason for e in _orders(rig, "sig")] == ["sig"]
