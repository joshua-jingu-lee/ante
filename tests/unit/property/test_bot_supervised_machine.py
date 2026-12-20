"""관리자의 새 길과 전이 함수의 합치의 속성 테스트 (#3592).

새 길의 ``BotManager`` 의 봇 하나에 명령(시작, 재개, 정지, 삭제), 가짜 시계의
발화, 실행의 실패, 삼킨 취소의 풀림을 넣는다. 실행기는 실제의 것이고 저장소는 가짜다
(스레드 없는 무동작 DB). 걸음마다 다음을 본다.

- 합치: 감독자가 전이 함수에 넘긴 사건의 열에 ``restore`` 와 ``step`` 을 접은 효과의
  열에서 감독자가 스스로 다루는 셋(타이머 걸기·지우기, 답)을 뺀 것이 실제 실행기에
  넘긴 효과의 열과 같고, 감독자의 상태는 접은 상태와 같다. 답은 요청마다 한 번이다.
- 불변식: 관문이 열린 살아 있는 실행은 많아야 하나이고, 실행 중이 아니면 없다.
  ``on_stop`` 은 실행마다 많아야 한 번이다.
- 끝: 종료를 넣고 가짜 시계를 돌리면 유한한 걸음 안에 가라앉고 명령마다 답이 있다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from ante.bot import BotConfig, BotManager
from ante.bot.exceptions import BotError
from ante.bot.lifecycle import (
    CancelTimer,
    Desired,
    Effect,
    Event,
    Lifecycle,
    Policy,
    Reason,
    Reply,
    Saved,
    SetTimer,
    Stage,
    Transition,
    restore,
    step,
)
from ante.bot.run import BotRun
from ante.eventbus import EventBus
from ante.strategy import Strategy, StrategyContext, StrategyMeta
from tests._bot_deadline_check import PHRASES
from tests.unit._bot_supervisor_fakes import stop_all_waiting, wait_closing
from tests.unit.test_bot_manager_supervised import (
    Clock,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
)

BOT = "bot-p"
SAVED = Saved(Desired.STOP, Reason.COMMAND, never_ran=True)
SUPERVISED = (SetTimer, CancelTimer, Reply)
COMMANDS = ("start", "start", "resume", "stop", "stop", "delete")
POLICIES = ((1, True), (2, True), (1, False))
COMMAND_LIMIT = 8


class FakeDb:
    """스레드 없는 무동작 저장소."""

    async def execute_script(self, sql: str) -> None:
        return None

    async def execute(self, sql: str, params: Any = ()) -> None:
        return None

    async def fetch_all(self, sql: str, params: Any = ()) -> list[Any]:
        return []

    async def fetch_one(self, sql: str, params: Any = ()) -> None:
        return None

    async def execute_fetch_one(self, sql: str, params: Any = ()) -> None:
        return None


class FakeStops:
    """스탑 주문의 만료: 붙잡으면 풀 때까지 끝나지 않는다(단계의 기한을 넘긴다)."""

    def __init__(self) -> None:
        self.holding = False
        self.gates: list[asyncio.Event] = []

    async def expire_for_bot(self, bot_id: str, reason: str) -> list[Any]:
        if self.holding:
            gate = asyncio.Event()
            self.gates.append(gate)
            await gate.wait()
        return []

    def release(self) -> None:
        for gate in self.gates:
            gate.set()
        self.gates = []


class Ctl(Strategy):
    """실행마다 한 인스턴스. 실패하게 하거나, 취소를 삼키다 풀 수 있다."""

    meta = StrategyMeta(name="ctl", version="1.0.0", description="property")
    swallow = False
    made: list[Ctl] = []

    def on_start(self) -> None:
        self.stops = 0
        self.fail = False
        self.wake = asyncio.Event()
        self.released = False
        Ctl.made.append(self)

    def on_stop(self) -> None:
        self.stops += 1

    async def on_step(self, context: Any) -> list[Any]:
        while True:
            try:
                await self.wake.wait()
            except asyncio.CancelledError:
                if Ctl.swallow and not self.released:
                    continue
                raise
            if self.fail:
                raise RuntimeError("실행의 가짜 실패")
            if self.released:
                return []
            self.wake.clear()


class Recorder:
    """감독자의 전이 함수: 넘긴 사건을 적고 봇의 지금 정책으로 부른다."""

    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.events: list[Event] = []

    def __call__(self, state: Lifecycle, event: Event, _: Policy) -> Transition:
        self.events.append(event)
        return step(state, event, self.policy)


async def drain(manager: BotManager) -> None:
    """차례를 넘기고 감독자의 큐가 빌 때까지 기다린다(실제 시간을 쓰지 않는다)."""
    for _ in range(4):
        for _ in range(25):
            await asyncio.sleep(0)
        supervisor = manager._supervisors.get(BOT)
        if supervisor is not None and not supervisor._closed:
            await supervisor.join()


class SupervisedMachine(RuleBasedStateMachine):
    """새 길의 관리자에 명령, 시계, 실행의 끝을 넣고 전이 함수와 견준다."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.clock = Clock()
        self.commands: list[asyncio.Task[Any]] = []
        self.handed: list[Effect] = []
        self.runs: list[BotRun] = []
        self.stops = FakeStops()

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return self.loop.run_until_complete(coro)

    @initialize(policy=st.sampled_from(POLICIES), swallow=st.booleans())
    def boot(self, policy: tuple[int, bool], swallow: bool) -> None:
        Ctl.swallow, Ctl.made = swallow, []
        self.policy = Policy(*policy)

        async def start() -> BotManager:
            manager = BotManager(
                eventbus=EventBus(),
                db=FakeDb(),  # type: ignore[arg-type]
                sleep=self.clock.sleep,
            )
            await manager.initialize()
            manager.set_stop_order_manager(self.stops)  # type: ignore[arg-type]
            config = BotConfig(
                bot_id=BOT,
                strategy_id="s-p",
                account_id="acc-test",
                max_restart_attempts=policy[0],
                auto_restart=policy[1],
                restart_cooldown_seconds=13,
                step_timeout_seconds=60,
            )
            ctx = StrategyContext(
                bot_id=BOT,
                data_provider=FakeDataProvider(),
                portfolio=FakePortfolioView(),
                order_view=FakeOrderView(),
            )
            bot = await manager.create_bot(config, Ctl, ctx)
            self._wrap(manager, bot)
            await drain(manager)
            return manager

        self.manager = self._run(start())

    def _wrap(self, manager: BotManager, bot: Any) -> None:
        supervisor = manager._supervisors[BOT]
        executor = manager._executors[BOT]
        self.supervisor = supervisor
        self.recorder = Recorder(self.policy)
        supervisor._transition = self.recorder
        apply, run_step, begin = executor.apply, executor.run_step, bot.begin_run

        async def applied(effect: Effect) -> None:
            self.handed.append(effect)
            await apply(effect)

        def stepped(step_: Any, effects: tuple[Any, ...]) -> Any:
            self.handed.extend(effects)
            return run_step(step_, effects)

        def began(number: int) -> BotRun:
            run = begin(number)
            self.runs.append(run)
            return run

        executor.apply = applied  # type: ignore[method-assign]
        executor.run_step = stepped  # type: ignore[method-assign]
        bot.begin_run = began

    def teardown(self) -> None:
        try:
            if hasattr(self, "manager"):
                heard = _Heard()
                logger = logging.getLogger("ante.bot")
                logger.addHandler(heard)
                try:
                    self._run(self._shut())
                finally:
                    logger.removeHandler(heard)
                assert heard.hits == [], f"정리가 상한이나 기한에 닿았다: {heard.hits}"
        finally:
            self.loop.close()

    async def _shut(self) -> None:
        self.stops.holding = False
        self.stops.release()
        for made in Ctl.made:
            made.released = True
            made.wake.set()
        await stop_all_waiting(self.manager, self.clock)
        answers = asyncio.gather(*self.commands, return_exceptions=True)
        await wait_closing(answers, self.clock)
        for task in self.commands:
            error = task.exception()
            assert error is None or isinstance(error, BotError), error

    def _sup(self) -> Any:
        return self.supervisor

    @precondition(lambda self: len(self.commands) < COMMAND_LIMIT)
    @rule(kind=st.sampled_from(COMMANDS))
    def command(self, kind: str) -> None:
        """관리자의 명령 하나를 띄운다(답을 기다리지 않는다)."""
        manager = self.manager
        calls = {
            "start": lambda: manager.start_bot(BOT),
            "resume": lambda: manager.resume_bot(BOT),
            "stop": lambda: manager.stop_bot(BOT),
            "delete": lambda: manager.delete_bot(BOT),
        }

        async def put() -> None:
            self.commands.append(asyncio.ensure_future(calls[kind]()))
            await drain(manager)

        self._run(put())

    @precondition(lambda self: self.clock.sleepers != [])
    @rule(data=st.data())
    def fire(self, data: st.DataObject) -> None:
        """잠든 시계 하나의 값을 발화한다."""
        seconds = data.draw(
            st.sampled_from(sorted({s for s, _ in self.clock.sleepers}))
        )

        async def go() -> None:
            self.clock.fire(seconds)
            await drain(self.manager)

        self._run(go())

    @precondition(lambda self: any(not m.fail for m in Ctl.made))
    @rule(data=st.data())
    def fail_run(self, data: st.DataObject) -> None:
        """실행 하나를 실패하게 한다(옛 실행이면 늦은 끝이다)."""
        made = data.draw(st.sampled_from([m for m in Ctl.made if not m.fail]))

        async def go() -> None:
            made.fail = True
            made.wake.set()
            await drain(self.manager)

        self._run(go())

    @precondition(lambda self: any(not m.released for m in Ctl.made))
    @rule()
    def release(self) -> None:
        """삼킨 취소를 푼다."""

        async def go() -> None:
            for made in Ctl.made:
                made.released = True
                made.wake.set()
            await drain(self.manager)

        self._run(go())

    @rule(on=st.booleans())
    def hold_steps(self, on: bool) -> None:
        """스탑 만료의 단계를 붙잡거나 붙잡은 것을 푼다(늦게 끝나는 단계)."""

        async def go() -> None:
            self.stops.holding = on
            if not on:
                self.stops.release()
            await drain(self.manager)

        self._run(go())

    @rule()
    def wait(self) -> None:
        """아무것도 넣지 않고 차례를 넘긴다."""
        self._run(drain(self.manager))

    def _fold(self) -> tuple[Lifecycle, list[Effect]]:
        state, effects = restore(SAVED)
        folded = list(effects)
        for event in self.recorder.events:
            state, effects = step(state, event, self.policy)
            folded.extend(effects)
        return state, folded

    @invariant()
    def handed_effects_are_the_fold(self) -> None:
        state, folded = self._fold()
        assert self._sup().state == state
        assert self.handed == [f for f in folded if not isinstance(f, SUPERVISED)]
        ids = [f.request_id for f in folded if isinstance(f, Reply)]
        assert len(ids) == len(set(ids))

    @invariant()
    def at_most_one_open_run(self) -> None:
        live = [r for r in self.runs if r.task and not r.task.done()]
        open_ = [r for r in live if not r.orders_closed]
        assert len(open_) <= 1
        if self._sup().state.stage is not Stage.RUNNING:
            assert open_ == []

    @invariant()
    def on_stop_at_most_once_per_run(self) -> None:
        assert all(m.stops <= 1 for m in Ctl.made)


class _Heard(logging.Handler):
    """기계의 정리 동안 ``ante.bot`` 이 낸 상한과 기한의 경고를 모은다.

    기계는 칸 하나라 표지를 규칙 단위로 좁힐 수 없다. 그래서 규칙 ``fire`` 가 깨운
    단계의 기한은 클래스의 표지로 허락하고, 정리(``_shut``)는 여기서 따로 0을 본다.
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.hits: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if isinstance(record.msg, str) and record.msg in PHRASES:
            self.hits.append(record.getMessage())


TestBotSupervisedMachine = pytest.mark.deadline_fact(
    "step", "규칙 fire가 잠든 단계의 기한을 깨워 단계를 버리게 한다"
)(SupervisedMachine.TestCase)
TestBotSupervisedMachine.settings = settings(
    max_examples=60, stateful_step_count=30, deadline=None
)
