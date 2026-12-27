"""봇 감독자(``ante.bot.supervisor``)의 테스트용 가짜: 실행기, 타이머, 전이의 기록.

실제 시간을 쓰지 않는다. 타이머는 가짜 sleep이 테스트의 발화를 기다리고, 단계는
테스트가 future를 풀어 끝낸다. ``drain`` 은 큐가 빌 때까지 차례를 넘긴다.
관리자의 틀이 쓰는 멈춘 시계(``ParkedClock``)와 정리(``stop_all_waiting``), 대기 액션의
버림을 붙들거나 깨는 손잡이(``hold_drop``, ``break_drop``)도 둔다.
"""

from __future__ import annotations

import asyncio
import enum
import sys
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

from ante.bot.executor import BotEffects
from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    Effect,
    Event,
    Lifecycle,
    Outcome,
    Policy,
    SetTimer,
    Stage,
    Step,
    StepEffect,
    Tally,
    TimerKind,
    Transition,
    step,
)
from ante.bot.manager import BotManager
from ante.bot.supervisor import BotSupervisor

FAIL_CODE = "FAKE_FAIL_CLOSED"
_STEPPING = (Stage.STOPPING, Stage.DELETING)
# 읽을 때 묶는다 — 테스트가 asyncio.sleep을 가짜로 바꿔도 실제로 쉰다.
_real_sleep = asyncio.sleep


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

    def pending_steps(self) -> list[FakeStep]:
        return [s for s in self.steps if not s.result.done()]


_watched: list[FakeTimers] | None = None


@contextmanager
def timers_honoring_at_exit() -> Iterator[None]:
    """안에서 만든 ``FakeTimers`` 가 나갈 때 모두 취소를 따르게 한다.

    켜지 않으면 닫기 앞에서 실패한 테스트의 루프의 닫기가 타이머를 영영 기다린다.
    """
    global _watched
    before, _watched = _watched, []
    try:
        yield
    finally:
        for timers in _watched:
            timers.honor = True
        _watched = before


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

    def __post_init__(self) -> None:
        if _watched is not None:
            _watched.append(self)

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


def hold_drop(effects: BotEffects, wait: Callable[[], Awaitable[Any]]) -> None:
    """대기 액션의 버림을 붙든다: 진짜로 버린 뒤에 ``wait`` 를 기다린다."""
    real = effects._drop_actions

    async def held() -> None:
        await real()
        await wait()

    effects._drop_actions = held  # type: ignore[method-assign]


def break_drop(effects: BotEffects) -> None:
    """대기 액션의 버림이 아무것도 버리지 않고 예외를 내게 한다."""

    async def broken() -> None:
        raise RuntimeError("drop boom")

    effects._drop_actions = broken  # type: ignore[method-assign]


def restore_drop(effects: BotEffects) -> None:
    """``hold_drop`` 과 ``break_drop`` 을 되돌린다."""
    del effects._drop_actions


class Sleep(enum.Enum):
    """관리자에 주입한 잠: 종료의 상한, 단계와 저장의 기한, 그 밖(리셋, 재시작)."""

    CAP = "cap"
    STEP = "step"
    SAVE = "save"
    OTHER = "other"


class UnplacedSleepError(AssertionError):
    """잠을 건 자리를 가를 수 없다 — ``src/`` 의 이름이 바뀌었거나 새 잠이 생겼다."""


_CAP = BotManager._stop_all_supervised.__qualname__
_WAIT = BotEffects._wait.__qualname__
_EDIT = BotSupervisor._edit.__qualname__
_FIRE = BotSupervisor._fire.__qualname__
_WAITERS = {
    BotEffects.close.__qualname__: Sleep.CAP,
    BotEffects._clean_once.__qualname__: Sleep.STEP,
    BotEffects._bounded.__qualname__: Sleep.STEP,
    BotEffects._save_desired.__qualname__: Sleep.SAVE,
}
_TIMERS = {
    TimerKind.DEADLINE: Sleep.STEP,
    TimerKind.RESET: Sleep.OTHER,
    TimerKind.RESTART: Sleep.OTHER,
}


def classify(frame: FrameType) -> Sleep:
    """주입한 ``sleep`` 을 부른 프레임으로 그 잠을 가른다. 초의 값은 보지 않는다.

    기대는 ``src/`` 의 이름: ``BotManager._stop_all_supervised`` (상한),
    ``BotEffects._wait`` 와 그것을 부른 ``close`` (상한), ``_clean_once``,
    ``_bounded`` (단계의 기한), ``_save_desired`` (저장의 기한),
    ``BotSupervisor._edit`` (단계의 기한),
    ``BotSupervisor._fire`` 와 그 지역 변수 ``item`` 의 ``timer`` (``DEADLINE`` 은
    단계의 기한, ``RESET`` 과 ``RESTART`` 는 그 밖). 이름은 함수의 ``__qualname__`` 에서
    끌어와 이름이 바뀌면 가져오기에서 실패한다. 그 밖의 자리, 그 밖의 호출자, 그 밖의
    타이머는 ``UnplacedSleepError`` 이다 — 조용히 「그 밖」으로 떨어지지 않는다.
    """
    name = frame.f_code.co_qualname
    if name == _CAP:
        return Sleep.CAP
    if name == _EDIT:
        return Sleep.STEP
    if name == _WAIT:
        above = frame.f_back
        caller = above.f_code.co_qualname if above is not None else None
        if caller in _WAITERS:
            return _WAITERS[caller]
        raise UnplacedSleepError(f"{_WAIT} 를 부른 자리를 가를 수 없다: {caller}")
    if name == _FIRE:
        timer = getattr(frame.f_locals.get("item"), "timer", None)
        if timer in _TIMERS:
            return _TIMERS[timer]
        raise UnplacedSleepError(f"{_FIRE} 의 타이머를 가를 수 없다: {timer!r}")
    raise UnplacedSleepError(f"잠을 건 자리를 가를 수 없다: {name}")


class ParkedClock:
    """관리자에 주입하는 멈춘 sleep. 잠을 건 자리로 잠의 종류를 적고, 취소를 따른다.

    ``fire`` 는 초의 값으로, ``wake_others`` 는 「그 밖」만, ``fire_cap`` 은 종료의
    상한만, ``wake_including_deadlines`` 는 모두를 깨운다. 가를 수 없는 잠은
    ``sleep`` 을 부른 자리에서 ``UnplacedSleepError`` 을 내고 ``unknown`` 에 남는다.
    """

    def __init__(self) -> None:
        self.sleepers: list[tuple[float, asyncio.Future[None]]] = []
        self.kinds: dict[asyncio.Future[None], Sleep] = {}
        self.unknown: list[UnplacedSleepError] = []

    def sleep(self, seconds: float) -> Coroutine[Any, Any, None]:
        try:
            kind = classify(sys._getframe(1))
        except UnplacedSleepError as error:
            self.unknown.append(error)
            raise
        return self._park(seconds, kind)

    async def _park(self, seconds: float, kind: Sleep) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (seconds, future)
        self.sleepers.append(entry)
        self.kinds[future] = kind
        try:
            await future
        finally:
            self.sleepers.remove(entry)
            del self.kinds[future]

    def live(self, seconds: float) -> int:
        return sum(1 for s, f in self.sleepers if s == seconds and not f.done())

    def fire(self, seconds: float) -> None:
        fired = [f for s, f in self.sleepers if s == seconds and not f.done()]
        assert fired, f"{seconds}초에 잠든 것이 없다"
        for future in fired:
            future.set_result(None)

    def _wake(self, kinds: set[Sleep]) -> int:
        woken = 0
        for _, future in list(self.sleepers):
            if not future.done() and self.kinds[future] in kinds:
                future.set_result(None)
                woken += 1
        return woken

    def wake_others(self) -> None:
        """상한도 단계의 기한도 아닌 잠만 깨운다 — 정리가 쓴다."""
        self._wake({Sleep.OTHER})

    def fire_cap(self) -> None:
        """종료의 상한을 뜻해서 깨운다."""
        assert self._wake({Sleep.CAP}), "종료의 상한에 잠든 것이 없다"

    def wake_including_deadlines(self) -> None:
        """종료의 상한과 단계의 기한까지 모두 깨운다(그것을 뜻한 칸만)."""
        self._wake(set(Sleep))

    def describe(self) -> list[tuple[float, str]]:
        return [(s, self.kinds[f].value) for s, f in self.sleepers if not f.done()]


async def _reap(
    closing: asyncio.Future[Any], seconds: float, cause: BaseException
) -> None:
    """끝나지 않은 ``closing`` 을 취소하고 ``seconds`` 까지만 거둔다."""
    if closing.done():
        return
    closing.cancel()
    await asyncio.wait({closing}, timeout=seconds)
    if not closing.done():
        raise AssertionError(
            f"취소한 닫기를 {seconds}초 안에 거두지 못했다 — 원래의 실패: {cause!r}"
        ) from cause


async def wait_closing(
    closing: asyncio.Future[Any], clock: ParkedClock, seconds: float = 5.0
) -> None:
    """「그 밖」의 잠만 깨우며 ``closing`` 을 실제 시간 ``seconds`` 안에 받는다.

    종료의 상한과 단계의 기한은 깨우지 않는다 — 깨우면 멈춘 닫기가 버리는 길로
    흡수되어 드러나지 않는다. 기한을 넘기면 남은 잠과 그 종류를 보이며 실패하고,
    ``closing`` 의 예외와 가를 수 없던 잠은 그대로 올린다. 끝에 차례를 셋 넘긴다.
    끝나지 않은 ``closing`` 은 취소하고 다시 ``seconds`` 까지만 거둔다 — 그래도 끝나지
    않으면 원래의 실패를 사슬(``__cause__``)에 두고 실패한다.
    """

    async def drive() -> None:
        while not closing.done():
            clock.wake_others()
            await _real_sleep(0.001)

    try:
        await asyncio.wait_for(drive(), seconds)
    except TimeoutError:
        failure = AssertionError(
            f"{seconds}초 안에 닫기가 끝나지 않았다 — 남은 잠: {clock.describe()}"
        )
        await _reap(closing, seconds, failure)
        raise failure from None
    except BaseException as error:
        await _reap(closing, seconds, error)
        raise
    closing.result()
    if clock.unknown:
        raise clock.unknown[0]
    for _ in range(3):
        await asyncio.sleep(0)


async def wait_steps_ended(
    manager: BotManager, clock: ParkedClock, seconds: float = 5.0
) -> None:
    """감독자마다 진행 중의 정지나 삭제의 단계가 끝나기를 「그 밖」만 깨우며 기다린다.

    전체 정지는 정지 중이 아닌 감독자를 곧바로 닫고, 닫기는 진행 중의 단계를 버린다.
    붙든 관문을 놓은 틀이 닫기 전에 그 단계가 끝나기를 기다릴 때 쓴다.
    """

    def busy() -> list[tuple[str, str]]:
        return [
            (bot_id, sup.state.stage.value)
            for bot_id, sup in manager._supervisors.items()
            if sup._step is not None or sup.state.stage in _STEPPING
        ]

    async def drive() -> None:
        while busy():
            clock.wake_others()
            await _real_sleep(0.001)

    try:
        await asyncio.wait_for(drive(), seconds)
    except TimeoutError:
        raise AssertionError(
            f"{seconds}초 안에 단계가 끝나지 않았다: {busy()} — 남은 잠: "
            f"{clock.describe()}"
        ) from None


async def stop_all_waiting(
    manager: BotManager, clock: ParkedClock, seconds: float = 5.0
) -> None:
    """``stop_all`` 을 띄우고 ``wait_closing`` 으로 받는다(봇의 닫기를 기다린다)."""
    await wait_closing(asyncio.ensure_future(manager.stop_all()), clock, seconds)
