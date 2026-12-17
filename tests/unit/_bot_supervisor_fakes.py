"""봇 감독자(``ante.bot.supervisor``)의 테스트용 가짜: 실행기, 타이머, 전이의 기록.

실제 시간을 쓰지 않는다. 타이머는 가짜 sleep이 테스트의 발화를 기다리고, 단계는
테스트가 future를 풀어 끝낸다. ``drain`` 은 큐가 빌 때까지 차례를 넘긴다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    Effect,
    Event,
    Lifecycle,
    Outcome,
    Policy,
    SetTimer,
    Step,
    StepEffect,
    Tally,
    TimerKind,
    Transition,
    step,
)
from ante.bot.supervisor import BotSupervisor

FAIL_CODE = "FAKE_FAIL_CLOSED"


@dataclass
class FakeStep:
    """실행기에 넘겨진 단계 하나. ``result`` 를 풀면 끝난다."""

    step: Step
    effects: tuple[StepEffect, ...]
    result: asyncio.Future[tuple[Outcome, Tally]]
    task: asyncio.Task[Any] | None = None


@dataclass
class FakeExecutor:
    """넘겨진 효과를 넘겨진 순서대로 기록한다(단계의 효과는 넘겨질 때 기록한다)."""

    handed: list[Effect] = field(default_factory=list)
    steps: list[FakeStep] = field(default_factory=list)
    abandoned: list[tuple[Step, asyncio.Task[None]]] = field(default_factory=list)
    edits: list[asyncio.Task[None]] = field(default_factory=list)
    fail_closed_calls: int = 0
    code: str = FAIL_CODE
    hook: Callable[[Effect], Awaitable[None]] | None = None

    async def apply(self, effect: Effect) -> None:
        self.handed.append(effect)
        if self.hook is not None:
            await self.hook(effect)

    def run_step(
        self, step: Step, effects: tuple[StepEffect, ...]
    ) -> Coroutine[Any, Any, tuple[Outcome, Tally]]:
        self.handed.extend(effects)
        fake = FakeStep(step, effects, asyncio.get_running_loop().create_future())
        self.steps.append(fake)
        return self._wait(fake)

    async def _wait(self, fake: FakeStep) -> tuple[Outcome, Tally]:
        fake.task = asyncio.current_task()
        return await fake.result

    def abandon_step(self, step: Step, task: asyncio.Task[None]) -> None:
        self.abandoned.append((step, task))

    def abandon_edit(self, task: asyncio.Task[None]) -> None:
        self.edits.append(task)

    async def fail_closed(self) -> str:
        self.fail_closed_calls += 1
        return self.code

    def details(self) -> tuple[Any, ...]:
        return ()

    def pending_steps(self) -> list[FakeStep]:
        return [s for s in self.steps if not s.result.done()]


@dataclass
class FakeTimers:
    """기한의 초를 타이머마다 다른 값으로 주고, 그 값으로 가짜 sleep을 깨운다.

    취소는 기록하고 무시한다(낡은 발화를 재현해 토큰의 거름을 본다). ``honor`` 가
    참이면 취소를 따른다(닫을 때). ``delay`` 를 거치지 않은 잠(편집의 기한)은
    ``others`` 에 따로 두고 취소를 늘 따른다. ``delay`` 의 초는 그 기한에 닿지 않는다.
    """

    count: int = 0
    effects: dict[float, SetTimer] = field(default_factory=dict)
    sleeping: dict[float, asyncio.Future[None]] = field(default_factory=dict)
    fired: set[float] = field(default_factory=set)
    cancelled: set[float] = field(default_factory=set)
    honor: bool = False
    others: list[tuple[float, asyncio.Future[None]]] = field(default_factory=list)

    def delay(self, effect: SetTimer) -> float:
        self.count += 1
        seconds = float(self.count)
        assert seconds < STEP_DEADLINE_SECONDS, "타이머의 초가 편집의 기한에 닿았다"
        self.effects[seconds] = effect
        return seconds

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if seconds not in self.effects:
            entry = (seconds, future)
            self.others.append(entry)
            try:
                await future
            finally:
                self.others.remove(entry)
            return
        self.sleeping[seconds] = future
        while True:
            try:
                await asyncio.shield(future)
                return
            except asyncio.CancelledError:
                self.cancelled.add(seconds)
                if self.honor:
                    raise

    def live(self) -> list[float]:
        return sorted(
            s for s, f in self.sleeping.items() if not f.done() and s in self.effects
        )

    def edit_deadlines(self) -> int:
        return sum(1 for s, f in self.others if s == STEP_DEADLINE_SECONDS)

    def fire_edit(self) -> None:
        [future] = [f for s, f in self.others if s == STEP_DEADLINE_SECONDS]
        future.set_result(None)

    def latest(self, kind: TimerKind) -> float:
        return max(s for s in self.live() if self.effects[s].kind is kind)

    def fire(self, seconds: float) -> None:
        self.fired.add(seconds)
        self.sleeping[seconds].set_result(None)


@dataclass
class Recorder:
    """감독자가 전이 함수에 넘긴 사건과 그 결과를 기록한다."""

    calls: list[tuple[Lifecycle, Event, Transition]] = field(default_factory=list)
    raise_on: Callable[[Event], bool] | None = None

    def __call__(self, state: Lifecycle, event: Event, policy: Policy) -> Transition:
        if self.raise_on is not None and self.raise_on(event):
            raise RuntimeError("전이 함수의 가짜 결함")
        result = step(state, event, policy)
        self.calls.append((state, event, result))
        return result

    @property
    def events(self) -> list[Event]:
        return [event for _, event, _ in self.calls]


@dataclass
class Rig:
    """감독자와 가짜들의 묶음."""

    sup: BotSupervisor
    executor: FakeExecutor
    timers: FakeTimers
    recorder: Recorder


def make_rig(saved: Any, policy: Policy, executor: FakeExecutor | None = None) -> Rig:
    executor = executor or FakeExecutor()
    timers = FakeTimers()
    recorder = Recorder()
    sup = BotSupervisor(
        "bot-1",
        saved,
        policy,
        executor,
        sleep=timers.sleep,
        delay=timers.delay,
        transition=recorder,
    )
    return Rig(sup, executor, timers, recorder)


async def drain(sup: BotSupervisor) -> None:
    """큐가 빌 때까지 차례를 넘긴다(실제 시간을 쓰지 않는다)."""
    for _ in range(3):
        for _ in range(20):
            await asyncio.sleep(0)
        await sup.join()


async def settle(rig: Rig) -> None:
    """닫은 뒤 끝나지 않은 가짜 단계를 취소하고 차례를 넘긴다."""
    for fake in rig.executor.pending_steps():
        fake.result.cancel()
    for _ in range(20):
        await asyncio.sleep(0)


async def shut(rig: Rig) -> None:
    """타이머가 취소를 따르게 하고 감독자를 닫은 뒤 정리한다."""
    rig.timers.honor = True
    await rig.sup.close()
    await settle(rig)
