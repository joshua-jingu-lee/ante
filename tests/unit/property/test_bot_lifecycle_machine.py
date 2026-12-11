"""봇 수명주기 전이 함수의 상태 기반 속성 테스트 (#3552).

전수 탐색의 길이 밖의 긴 임의의 사건의 순서에서 같은 불변식을 본다. 걸음마다
``step_violations`` (불변식 1·2·3·4·6·7·8과 효과 순서)와 무시 칸의 범주를 보고,
효과의 기록 위에서 다음을 본다.

- T1: 관문이 열린 실행은 많아야 하나이고, 닫힌 실행은 다시 열리지 않는다
- T2: 종료 콜백은 실행마다 많아야 한 번이고, 실행이 살아 있지 않으면 모두 불렸다
- T3: 식별자가 있는 의도는 정확히 한 번 답을 받는다(답을 받지 않은 것은 대기에 있다)
- T4: 같은 종류의 타이머가 둘 살아 있지 않다(기한은 앞의 것을 대신한다)
- T5: 시그널 채널은 실행이 시작된 뒤 그 실행의 종료 콜백까지 정확히 한 번 닫힌다
- 가라앉음: 지금의 상태에서 안의 사건만 넣으면 20걸음 안에 끝점(또는 실행 중)에 닿고
  대기가 비어 있다

정책은 전수 탐색에 없는 한도(3, 켬)를 포함한다. 사건의 번호는 대개 지금의 것이고
가끔 그 앞의 것이다. 요청의 식별자는 매번 새것이다. 삭제와 종료는 되돌릴 수 없어
덜 고른다(삭제의 멈춤에서는 셋을 고르게).
"""

from __future__ import annotations

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from ante.bot.lifecycle import (
    AccountResumed,
    AccountSuspended,
    CallOnStop,
    CancelTimer,
    CloseGate,
    CloseSignalChannel,
    Deadline,
    Desired,
    Effect,
    Event,
    Intent,
    IntentReason,
    Lifecycle,
    Outcome,
    Policy,
    Reason,
    Reply,
    RestartCountReset,
    RestartDue,
    RunEnd,
    RunEnded,
    Saved,
    SetTimer,
    Shutdown,
    Stage,
    StartRun,
    StepEnded,
    StopStep,
    Tally,
    TimerKind,
    restore,
    step,
)
from tests.unit._bot_lifecycle_helpers import (
    ALL_STEPS,
    ignored_category,
    internal_events,
    is_terminal,
    step_violations,
)

POLICIES = (Policy(1, True), Policy(2, True), Policy(3, True), Policy(3, False))
SAVED = st.builds(
    Saved,
    st.sampled_from((Desired.RUN, Desired.STOP) * 3 + (Desired.DELETE,)),
    st.sampled_from(
        [r for r in Reason if r not in (Reason.SHUTDOWN, Reason.SERVER_RESTART)]
    ),
    st.booleans(),
)
TALLY = st.builds(
    Tally,
    st.integers(0, 3),
    st.integers(0, 1),
    st.integers(0, 1),
    st.just(0),
)
SETTLE_LIMIT = 20
INTENT_WEIGHTS = (*[Desired.RUN] * 8, *[Desired.STOP] * 6, Desired.DELETE)
KINDS = (
    *["intent"] * 12,
    *["run_ended"] * 6,
    *["step_ended"] * 12,
    *["deadline"] * 4,
    *["restart_due"] * 4,
    *["restart_count_reset"] * 2,
    *["account_suspended"] * 2,
    *["account_resumed"] * 2,
    "shutdown",
)
BACK = (0, 0, 0, 0, 1, 2)
NULLARY: dict[str, Event] = {
    "restart_due": RestartDue(),
    "restart_count_reset": RestartCountReset(),
    "account_suspended": AccountSuspended(),
    "account_resumed": AccountResumed(),
    "shutdown": Shutdown(),
}


class BotLifecycleMachine(RuleBasedStateMachine):
    """순수 전이 함수에 임의의 사건을 넣고 걸음과 기록의 불변식을 본다."""

    def __init__(self) -> None:
        super().__init__()
        self.policy = POLICIES[0]
        self.state: Lifecycle
        self.counter = 0
        self.open_gates: set[int] = set()
        self.closed_gates: set[int] = set()
        self.started: set[int] = set()
        self.called: set[int] = set()
        self.asked: set[str] = set()
        self.answered: set[str] = set()
        self.timers: set[TimerKind] = set()
        self.run_closes: int | None = None

    @initialize(policy=st.sampled_from(POLICIES), saved=SAVED)
    def boot(self, policy: Policy, saved: Saved) -> None:
        self.policy = policy
        self.state, effects = restore(saved)
        self._record(effects)

    def _record(self, effects: tuple[Effect, ...]) -> None:
        ended = False
        for f in effects:
            if isinstance(f, CloseSignalChannel) and self.run_closes is not None:
                self.run_closes += 1
            if isinstance(f, StartRun):
                self.run_closes = 0
                assert not self.open_gates, ("T1", self.open_gates, f)
                assert f.run not in self.started, ("T1", f)
                self.open_gates.add(f.run)
                self.started.add(f.run)
            elif isinstance(f, CloseGate):
                assert f.run in self.open_gates, ("T1", f)
                self.open_gates.discard(f.run)
                self.closed_gates.add(f.run)
            elif isinstance(f, CallOnStop):
                assert f.run in self.started and f.run not in self.called, ("T2", f)
                self.called.add(f.run)
                ended = True
            elif isinstance(f, Reply):
                assert f.request_id in self.asked, ("T3", f)
                assert f.request_id not in self.answered, ("T3", f)
                self.answered.add(f.request_id)
            elif isinstance(f, SetTimer):
                if f.kind is not TimerKind.DEADLINE:
                    assert f.kind not in self.timers, ("T4", f)
                self.timers.add(f.kind)
            elif isinstance(f, CancelTimer):
                self.timers.discard(f.kind)
        if ended:
            assert self.run_closes == 1, ("T5", self.run_closes, effects)
            self.run_closes = None

    def _fired(self, event: Event) -> None:
        s = self.state
        if isinstance(event, RestartDue) and s.stage is Stage.RESTART_WAIT:
            self.timers.discard(TimerKind.RESTART)
        if isinstance(event, RestartCountReset) and s.stage is Stage.RUNNING:
            self.timers.discard(TimerKind.RESET)
        if isinstance(event, Deadline) and (s.step, s.entry) == (
            event.step,
            event.entry,
        ):
            self.timers.discard(TimerKind.DEADLINE)

    def _send(self, event: Event) -> None:
        s = self.state
        if isinstance(event, Intent) and event.request_id is not None:
            self.asked.add(event.request_id)
        s2, effects = step(s, event, self.policy)
        bad = step_violations(s, event, s2, effects)
        assert not bad, (bad, s, event, effects)
        category = ignored_category(s, event)
        assert (s2 == s and not effects) == (category is not None), (category, event)
        self._fired(event)
        self._record(effects)
        self.state = s2

    @rule(data=st.data())
    def send(self, data: st.DataObject) -> None:
        """사건 하나를 고른다. 의도와 지금의 번호의 사건을 자주 고른다."""
        s = self.state
        kind = data.draw(st.sampled_from(KINDS))
        back = data.draw(st.sampled_from(BACK))
        event: Event
        if kind == "intent":
            rid = None
            if data.draw(st.booleans()):
                self.counter += 1
                rid = f"r{self.counter}"
            stalled = s.stage is Stage.DELETE_STALLED
            desired = data.draw(
                st.sampled_from(tuple(Desired) if stalled else INTENT_WEIGHTS)
            )
            event = Intent(desired, data.draw(st.sampled_from(IntentReason)), rid)
        elif kind == "run_ended":
            event = RunEnded(s.run - back, data.draw(st.sampled_from(RunEnd)))
        elif kind in ("step_ended", "deadline"):
            target = s.step or ALL_STEPS[0]
            if data.draw(st.sampled_from(BACK)):
                target = data.draw(st.sampled_from(ALL_STEPS))
            if kind == "deadline":
                event = Deadline(target, s.entry - back)
            else:
                outcome = data.draw(st.sampled_from(Outcome))
                event = StepEnded(target, s.entry - back, outcome, data.draw(TALLY))
        else:
            event = NULLARY[kind]
        self._send(event)

    @invariant()
    def outstanding_requests_are_waiting(self) -> None:
        waiting = {rid for _, rid in self.state.waiters}
        assert self.asked - self.answered == waiting

    @invariant()
    def callbacks_cover_dead_runs(self) -> None:
        s = self.state
        live = s.stage is Stage.RUNNING or (
            s.stage is Stage.STOPPING and s.step is StopStep.END_RUN
        )
        expected = self.started - ({s.run} if live else set())
        assert self.called == expected, (self.called, expected)
        assert self.open_gates == ({s.run} if s.stage is Stage.RUNNING else set())

    @invariant()
    def settles_within_limit(self) -> None:
        s = self.state
        for _ in range(SETTLE_LIMIT):
            if is_terminal(s) or (
                s.stage is Stage.RUNNING and s.desired is Desired.RUN
            ):
                assert not s.waiters, s
                return
            for e in internal_events(s):
                s2, effects = step(s, e, self.policy)
                if s2 != s or effects:
                    s = s2
                    break
            else:
                raise AssertionError(f"끝점이 아닌 곳에서 멈춤 {s}")
        raise AssertionError(f"{SETTLE_LIMIT}걸음 안에 가라앉지 않음 {s}")


TestBotLifecycleMachine = BotLifecycleMachine.TestCase
TestBotLifecycleMachine.settings = settings(stateful_step_count=200)
