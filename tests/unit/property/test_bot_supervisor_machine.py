"""봇 감독자와 전이 함수의 합치의 속성 테스트 (#3572 첫 조각).

기동의 세 결과(``SAVED``)에서 바깥의 사건(많아야 8개)은 큐에 넣고, 타이머의 사건은
가짜 타이머의 발화로만 들어가고, 단계의 끝은 테스트가 단계의 future를 풀어 낸다.
걸음마다 다음을 본다.

- 합치: 껍데기가 전이 함수에 넘긴 사건의 열에 ``restore`` 와 ``step`` 을 접은 효과의
  열에서, 감독자가 스스로 다루는 셋(타이머 걸기·지우기, 답)을 뺀 것이 실행기에 넘긴
  효과의 열과 같다. 타이머 걸기의 열은 기한의 초를 물은 열과 같고, 답은 요청마다
  정확히 한 번 그 future에 실린다. 감독자의 상태는 접은 상태와 같다.
- 거름: 발화한 타이머의 사건이 전이 함수에 닿지 않았으면 그 타이머를 건 뒤에 같은
  종류의 타이머 걸기나 지우기가 있었다(토큰이 바뀌었다). 닿았으면 없었다. 거른
  사건은 그 자리의 상태에서 전이 함수가 무시하는 사건이다.

실제 시간을 쓰지 않는다(가짜 sleep과 ``asyncio`` 의 차례 넘김).
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from hypothesis import event as note
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from ante.bot.lifecycle import (
    AccountResumed,
    AccountSuspended,
    CancelTimer,
    Deadline,
    Desired,
    Effect,
    Event,
    Intent,
    IntentReason,
    Lifecycle,
    Outcome,
    Policy,
    Reply,
    RestartCountReset,
    RestartDue,
    RunEnd,
    RunEnded,
    Saved,
    SetTimer,
    Shutdown,
    StepEnded,
    Tally,
    TimerKind,
    restore,
    step,
)
from tests.unit._bot_lifecycle_helpers import SAVED
from tests.unit._bot_supervisor_fakes import FakeStep, Rig, drain, make_rig, settle

POLICIES = (Policy(1, True), Policy(2, True), Policy(3, False))
OUTSIDE_LIMIT = 8
KINDS = (
    *["intent"] * 8,
    *["run_ended"] * 4,
    "account_suspended",
    "account_resumed",
    "shutdown",
)
INTENT_WEIGHTS = (*[Desired.RUN] * 4, *[Desired.STOP] * 3, Desired.DELETE)
TALLY = st.builds(
    Tally, st.integers(0, 2), st.integers(0, 1), st.integers(0, 1), st.just(0)
)
SUPERVISED = (SetTimer, CancelTimer, Reply)


def timer_event(effect: SetTimer) -> Event:
    if effect.kind is TimerKind.RESET:
        return RestartCountReset()
    if effect.kind is TimerKind.RESTART:
        return RestartDue()
    assert effect.step is not None and effect.entry is not None
    return Deadline(effect.step, effect.entry)


class SupervisorMachine(RuleBasedStateMachine):
    """감독자에 바깥의 사건, 타이머의 발화, 단계의 끝을 넣고 전이 함수와 견준다."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.rig: Rig
        self.saved: Saved
        self.policy = POLICIES[0]
        self.outside = 0
        self.counter = 0
        self.futures: dict[str, asyncio.Future[Reply]] = {}

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return self.loop.run_until_complete(coro)

    @initialize(policy=st.sampled_from(POLICIES), saved=st.sampled_from(SAVED))
    def boot(self, policy: Policy, saved: Saved) -> None:
        self.policy, self.saved = policy, saved

        async def start() -> Rig:
            rig = make_rig(saved, policy)
            rig.sup.start()
            await drain(rig.sup)
            return rig

        self.rig = self._run(start())

    def teardown(self) -> None:
        if hasattr(self, "rig"):
            self._run(self.rig.sup.close())
            self._run(settle(self.rig))
        self.loop.close()

    def _fold(self) -> tuple[Lifecycle, list[Effect]]:
        state, effects = restore(self.saved)
        folded = list(effects)
        for event in self.rig.recorder.events:
            state, effects = step(state, event, self.policy)
            folded.extend(effects)
        return state, folded

    def _replaced(self, seconds: float) -> bool:
        _, folded = self._fold()
        sets = [i for i, f in enumerate(folded) if isinstance(f, SetTimer)]
        at = sets[int(seconds) - 1]
        kind = self.rig.timers.effects[seconds].kind
        return any(
            isinstance(f, SetTimer | CancelTimer) and f.kind is kind
            for f in folded[at + 1 :]
        )

    @precondition(lambda self: self.outside < OUTSIDE_LIMIT)
    @rule(data=st.data())
    def outside_event(self, data: st.DataObject) -> None:
        """바깥의 사건 하나를 넣는다."""
        self.outside += 1
        state = self.rig.sup.state
        kind = data.draw(st.sampled_from(KINDS))
        event: Intent | RunEnded | AccountSuspended | AccountResumed | Shutdown
        if kind == "intent":
            rid = None
            if data.draw(st.booleans()):
                self.counter += 1
                rid = f"q{self.counter}"
            desired = data.draw(st.sampled_from(INTENT_WEIGHTS))
            event = Intent(desired, data.draw(st.sampled_from(IntentReason)), rid)
        elif kind == "run_ended":
            back = data.draw(st.sampled_from((0, 0, 0, 1)))
            event = RunEnded(state.run - back, data.draw(st.sampled_from(RunEnd)))
        elif kind == "account_suspended":
            event = AccountSuspended()
        elif kind == "account_resumed":
            event = AccountResumed()
        else:
            event = Shutdown()
        before = len(self.rig.recorder.calls)

        async def put() -> None:
            future = self.rig.sup.put(event)
            if future is not None and isinstance(event, Intent):
                assert event.request_id is not None
                self.futures[event.request_id] = future
            await drain(self.rig.sup)

        self._run(put())
        assert self.rig.recorder.events[before:] == [event]

    @precondition(lambda self: bool(self.rig.timers.live()))
    @rule(data=st.data())
    def fire_timer(self, data: st.DataObject) -> None:
        """살아 있는 가짜 타이머 하나를 발화한다(낡은 것도 고른다)."""
        seconds = data.draw(st.sampled_from(self.rig.timers.live()))
        effect = self.rig.timers.effects[seconds]
        state = self.rig.sup.state
        before = len(self.rig.recorder.calls)
        replaced = self._replaced(seconds)

        async def fire() -> None:
            self.rig.timers.fire(seconds)
            await drain(self.rig.sup)

        self._run(fire())
        reached = self.rig.recorder.events[before:]
        note(f"타이머 {effect.kind.value}: {'거름' if replaced else '닿음'}")
        if replaced:
            assert reached == []
            assert step(state, timer_event(effect), self.policy) == (state, ())
        else:
            assert reached == [timer_event(effect)]

    @precondition(lambda self: bool(self.rig.executor.pending_steps()))
    @rule(data=st.data())
    def end_step(self, data: st.DataObject) -> None:
        """넘겨진 단계 하나를 끝낸다(예외면 실패의 끝)."""
        fake: FakeStep = data.draw(st.sampled_from(self.rig.executor.pending_steps()))
        how = data.draw(st.sampled_from(("ok", "failed", "partial", "raise")))
        tally = data.draw(TALLY)
        before = len(self.rig.recorder.calls)

        async def end() -> None:
            if how == "raise":
                fake.result.set_exception(RuntimeError("단계의 가짜 실패"))
            else:
                fake.result.set_result((Outcome(how), tally))
            await drain(self.rig.sup)

        self._run(end())
        reached = self.rig.recorder.events[before:]
        assert len(reached) == 1
        assert isinstance(reached[0], StepEnded)
        assert reached[0].step is fake.step
        if how == "raise":
            assert (reached[0].outcome, reached[0].tally) == (Outcome.FAILED, Tally())

    @rule()
    def wait(self) -> None:
        """아무것도 넣지 않는다(바깥의 사건이 다하고 타이머·단계가 없을 때의 진행)."""
        self._run(drain(self.rig.sup))

    @invariant()
    def handed_effects_are_the_fold(self) -> None:
        state, folded = self._fold()
        assert self.rig.sup.state == state
        expected = [f for f in folded if not isinstance(f, SUPERVISED)]
        assert self.rig.executor.handed == expected
        sets = [f for f in folded if isinstance(f, SetTimer)]
        asked = [self.rig.timers.effects[float(i + 1)] for i in range(len(sets))]
        assert asked == sets
        assert self.rig.timers.count == len(sets)
        replies = [f for f in folded if isinstance(f, Reply)]
        ids = [r.request_id for r in replies]
        assert len(ids) == len(set(ids))
        for reply in replies:
            assert self.futures[reply.request_id].result() == reply
        for rid, future in self.futures.items():
            assert future.done() == (rid in ids)

    @invariant()
    def blocking_is_down_when_idle(self) -> None:
        assert not self.rig.sup.blocking


TestBotSupervisorMachine = SupervisorMachine.TestCase
TestBotSupervisorMachine.settings = settings(max_examples=200, stateful_step_count=40)
