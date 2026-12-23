"""봇 수명주기 전이 함수(``ante.bot.lifecycle``)의 전수 탐색과 표의 테스트 (#3552).

- 전수 탐색: 정책 셋마다 ``restore`` 의 출발점(``BOOT_SAVED``)에서 정규화한 상태를
  너비 우선으로 돌며 모든 (상태, 사건)에서 불변식 아홉과 효과 순서, 무시 칸의 목록,
  표시의 쌍, 저장의 국소 불변식과 기동의 표(#3718)를 보고 도달 상태의 수를 잠근다.
- 정규화의 건전성: 세 출발점(``SAVED``)에서 정규화하지 않은 깊이 6의 탐색에서 같은
  검사와 교환(``step(norm(s), norm(e)) == norm(step(s, e))``)을 본다.
- 표: 정리의 표 일곱 행, 단계의 효과 여덟 행, 결정 여덟과 유지관리자의 결정 둘의 칸,
  지금의 동작과 같아야 하는 칸, 사례(다시 밟기, 기한이 지난 정리의 미완).

배선이 없는 순수 함수의 호출만 한다(비동기·시계 없음).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

import pytest

import ante.bot.lifecycle as lifecycle
from ante.bot.config import BotStatus
from ante.bot.lifecycle import (
    ACCOUNT_SUSPENDED,
    BOT_NOT_FOUND,
    BOT_STATE_CONFLICT,
    DELETE_PLAN,
    HALTING_STEPS,
    SERVICE_UNAVAILABLE,
    SHOWN_PAIRS,
    SHUTDOWN_RUN_DEADLINE_SECONDS,
    SHUTDOWN_TOTAL_DEADLINE_SECONDS,
    STEP_DEADLINE_SECONDS,
    STEP_EFFECTS,
    STOP_PLAN,
    AccountResumed,
    AccountSuspended,
    CallOnStop,
    CancelOpenOrders,
    CancelRun,
    CancelTimer,
    ChannelClose,
    ClearSnapshot,
    CloseGate,
    CloseSignalChannel,
    Deadline,
    DeleteStep,
    Desired,
    Effect,
    Event,
    ExpireStops,
    Intent,
    IntentReason,
    LeaveOrdersToAccount,
    Lifecycle,
    Notify,
    NotifyKind,
    Outcome,
    Policy,
    Publish,
    PublishKind,
    Reason,
    ReclaimReservations,
    RefundBudget,
    ReleaseVirtualExecutor,
    Reply,
    RestartCountReset,
    RestartDue,
    RevokeSignalKey,
    RunEnd,
    RunEnded,
    Saved,
    SaveDeleted,
    SaveDesired,
    SetTimer,
    ShowStatus,
    Shutdown,
    Stage,
    StartRun,
    Step,
    StepEnded,
    StopStep,
    Tally,
    TimerKind,
    Unsubscribe,
    can_edit,
    reply_budget,
    restore,
    step,
    step_deadline,
)
from ante.contracts import error_registry
from tests.unit._bot_lifecycle_helpers import (
    BOOT_SAVED,
    EXPECTED_DELETE_PLAN,
    EXPECTED_STOP_PLAN,
    IGNORED_CATEGORIES,
    ROW_INTENT,
    SAVED,
    Shift,
    booted,
    expected_boot,
    explore,
    settle_violations,
    shift_for,
    step_violations,
)

POLICIES = (Policy(1, True), Policy(2, True), Policy(3, False))
P1 = Policy(1, True)
OFF = Policy(3, False)
CMD = IntentReason.COMMAND
RESET, RESTART, DEADLINE = TimerKind.RESET, TimerKind.RESTART, TimerKind.DEADLINE
C, R, SG, S, E, D = (
    BotStatus.CREATED,
    BotStatus.RUNNING,
    BotStatus.STOPPING,
    BotStatus.STOPPED,
    BotStatus.ERROR,
    BotStatus.DELETED,
)
MAX_STATES = 100_000
EXPECTED_STATES = {"1-True": 32687, "2-True": 44104, "3-False": 18933}
"정책마다 도달 상태의 수(#3718에서 잠금). 바뀌면 이 숫자를 고친다 — 리뷰가 본다."
UNSAVED_REASONS = frozenset({Reason.SHUTDOWN})
"바라는 상태나 사유를 바꾸고도 저장하지 않는 전이의 사유: 서비스의 종료 하나다."
FROM_BOOT = frozenset({Saved(Desired.STOP, Reason.SERVER_RESTART, never_ran=False)})
"기동의 복원만 내는 저장의 값: 실행이 저장된 봇이 다시 뜨면 정지와 서버 재시작."
WITHOUT_SAVE = frozenset({Saved(Desired.STOP, Reason.COMMAND, never_ran=True)})
"어느 저장도 내지 않는 출발점: 저장된 값이 없는 봇(관리자가 등록할 때의 값)."

EXPECTED_STEP_EFFECTS = {
    StopStep.END_RUN: (CloseGate, CancelRun),
    StopStep.EXPIRE_STOPS: (ExpireStops,),
    StopStep.CANCEL_ORDERS: (CancelOpenOrders,),
    StopStep.RECLAIM: (ReclaimReservations,),
    DeleteStep.EXPIRE_STOPS: (ExpireStops,),
    DeleteStep.CANCEL_ORDERS: (CancelOpenOrders,),
    DeleteStep.DETACH: (
        Unsubscribe,
        ReleaseVirtualExecutor,
        RevokeSignalKey,
        ClearSnapshot,
    ),
    DeleteStep.SAVE: (RefundBudget, SaveDeleted),
}
EXPECTED_SHOWN_PAIRS = {
    (C, R),
    (C, D),
    (R, SG),
    (R, E),
    (SG, S),
    (S, R),
    (S, D),
    (E, R),
    (E, SG),
    (E, D),
}
EXPECTED_IGNORED = {
    "stale-run",
    "stopping-after-end-run",
    "step-not-current",
    "step-outside-cleanup",
    "restart-due-outside-wait",
    "count-reset-outside-running",
    "deleted-non-intent",
    "flag-already",
    "step-ended-end-run",
    "id-less-answer",
    "count-reset-already-zero",
}


class Bot:
    """순수 함수를 차례로 부르는 사례용 운전기."""

    def __init__(self, policy: Policy = P1, saved: Saved | None = None) -> None:
        self.policy = policy
        saved = saved or Saved(Desired.STOP, Reason.COMMAND, never_ran=False)
        self.state, self.effects = restore(saved)

    def send(self, event: Event) -> tuple[Effect, ...]:
        self.state, self.effects = step(self.state, event, self.policy)
        return self.effects

    def intent(
        self, desired: Desired, rid: str | None = None, reason: IntentReason = CMD
    ) -> tuple[Effect, ...]:
        return self.send(Intent(desired, reason, rid))

    def end_step(
        self, outcome: Outcome = Outcome.OK, tally: Tally | None = None
    ) -> tuple[Effect, ...]:
        assert self.state.step is not None
        return self.send(
            StepEnded(self.state.step, self.state.entry, outcome, tally or Tally())
        )

    def deadline(self) -> tuple[Effect, ...]:
        assert self.state.step is not None
        return self.send(Deadline(self.state.step, self.state.entry))

    def run_ended(self, kind: RunEnd = RunEnd.EXCEPTION) -> tuple[Effect, ...]:
        return self.send(RunEnded(self.state.run, kind))

    def finish(self) -> list[Effect]:
        """정리가 끝날 때까지 지금의 단계를 성공으로 끝낸다."""
        log: list[Effect] = []
        while self.state.stage in (Stage.STOPPING, Stage.DELETING):
            if self.state.step is StopStep.END_RUN:
                log.extend(self.run_ended(RunEnd.CANCELLED))
            else:
                log.extend(self.end_step())
        return log


def running(policy: Policy = P1) -> Bot:
    bot = Bot(policy)
    bot.intent(Desired.RUN)
    assert bot.state.stage is Stage.RUNNING
    return bot


def waiting(policy: Policy = P1) -> Bot:
    bot = running(policy)
    bot.run_ended()
    assert bot.state.stage is Stage.RESTART_WAIT
    return bot


def stopping(policy: Policy = P1) -> Bot:
    bot = running(policy)
    bot.intent(Desired.STOP, "s")
    assert bot.state.stage is Stage.STOPPING
    return bot


def replies(effects: tuple[Effect, ...] | list[Effect]) -> list[Reply]:
    return [f for f in effects if isinstance(f, Reply)]


def assert_only_the_save_moved(
    got: tuple[Effect, ...], new: tuple[Effect, ...], old: tuple[Effect, ...]
) -> None:
    """효과가 새 차례와 같고, 옛 차례와는 저장의 자리만 다르다(#3718)."""
    assert got == new
    saves = [f for f in old if isinstance(f, SaveDesired)]
    assert [f for f in new if isinstance(f, SaveDesired)] == saves
    assert [f for f in new if not isinstance(f, SaveDesired)] == [
        f for f in old if not isinstance(f, SaveDesired)
    ]


def _report(violations: dict[str, list[str]]) -> str:
    return "\n".join(
        f"[{name}] {items[0][:2000]}" for name, items in violations.items()
    )


_BUSY_STAGES = (Stage.STOPPING, Stage.DELETING)
_EXECUTOR_KINDS = (*{k for kinds in STEP_EFFECTS.values() for k in kinds},)


def cleanup_boundary_violations(
    s: Lifecycle, e: Event, s2: Lifecycle, effects: tuple[Effect, ...]
) -> list[str]:
    """실행기가 정리의 시작과 끝을 효과로 보는가(정리의 스탑 목록을 비우는 근거).

    쉼에서 정리로 드는 걸음은 단계의 효과를 내고, 정리에서 쉼으로 나는 걸음은 표시나
    알림을 내며, 정리 안의 걸음은 집계를 줄이지 않는다(새 정리는 쉼에서만 시작한다).
    삭제의 취소 단계의 끝만 취소 실패와 조회 실패를 다시 정한다(주문의 끝의 상태).
    """
    bad: list[str] = []
    was, now = s.stage in _BUSY_STAGES, s2.stage in _BUSY_STAGES
    if not was and now and not any(isinstance(f, _EXECUTOR_KINDS) for f in effects):
        bad.append(f"들어감에 단계의 효과 없음: {s} {e}")
    if was and not now and not any(isinstance(f, ShowStatus | Notify) for f in effects):
        bad.append(f"나감에 표시·알림 없음: {s} {e}")
    if was and now:
        t, t2 = s.tally, s2.tally
        firm = [(t.cancelled, t2.cancelled), (t.incomplete, t2.incomplete)]
        firm.append((t.steps_failed, t2.steps_failed))
        decides = isinstance(e, StepEnded) and e.step is DeleteStep.CANCEL_ORDERS
        if not decides:
            firm += [(t.failed, t2.failed), (t.lookup_failed, t2.lookup_failed)]
        if any(b < a for a, b in firm):
            bad.append(f"정리 안에서 집계가 줄었다: {s} {e}")
    return bad


def can_edit_violations(states: Iterable[Lifecycle]) -> tuple[list[str], set[bool]]:
    """설정 수정은 쉼에서만: 정리의 단계와 실행이 없고 삭제 중이 아니다."""
    bad: list[str] = []
    seen: set[bool] = set()
    for state in states:
        edit = can_edit(state)
        seen.add(edit)
        if edit != (state.stage is Stage.IDLE):
            bad.append(f"can_edit {edit}: {state}")
        elif edit and (state.step is not None or state.remaining != ()):
            bad.append(f"쉼에 정리의 단계: {state}")
        elif edit and state.desired is Desired.DELETE:
            bad.append(f"쉼에 삭제: {state}")
    return bad, seen


def halting_violations(
    s: Lifecycle, e: Event, s2: Lifecycle, effects: tuple[Effect, ...]
) -> list[str]:
    """삭제가 멈추는 걸음의 앞 단계는 멈춤 단계의 집합에 든다."""
    if s2.stage is not Stage.DELETE_STALLED or s.stage is Stage.DELETE_STALLED:
        return []
    if s.stage is Stage.DELETING and s.step in HALTING_STEPS:
        return []
    return [f"멈춤 단계 밖에서 삭제가 멈췄다: {s} {e}"]


def channel_violations(
    s: Lifecycle, e: Event, s2: Lifecycle, effects: tuple[Effect, ...]
) -> list[str]:
    """시그널 채널의 연결이 기대는 전이의 사실(#3756).

    채널을 닫는 전이의 끝은 RUNNING이 아니다. RUNNING을 떠나는 전이는 그 자리에서
    닫거나 실행 끝냄에 들고, 실행 끝냄을 떠나는 전이는 닫는다(삭제로 가는 봇은 삭제의
    의도의 전이가 닫았다). RUNNING에서 닫는 전이는 닫기의 바로 다음이 표시다 — 그
    사이에 기다리는 효과가 들면 닫은 뒤의 연결을 아직 받는다.
    """
    bad: list[str] = []
    closes = [i for i, f in enumerate(effects) if isinstance(f, CloseSignalChannel)]
    if closes and s2.shown is R:
        bad.append(f"닫고 RUNNING으로 끝났다: {s} {e}")
    leaves = s.shown is R and s2.shown is not R
    if leaves and not closes and s2.step is not StopStep.END_RUN:
        bad.append(f"닫지 않고 RUNNING을 떠났다: {s} {e}")
    ended = s.step is StopStep.END_RUN and s2.step is not StopStep.END_RUN
    if ended and not closes and s.desired is not Desired.DELETE:
        bad.append(f"닫지 않고 실행 끝냄을 떠났다: {s} {e}")
    deletes = s.desired is not Desired.DELETE and s2.desired is Desired.DELETE
    if deletes and not closes:
        bad.append(f"닫지 않고 삭제로 갔다: {s} {e}")
    for i in closes if s.shown is R else ():
        after = effects[i + 1] if i + 1 < len(effects) else None
        if not isinstance(after, ShowStatus) or after.after is R:
            bad.append(f"닫기의 바로 다음이 표시가 아니다: {s} {e} {after}")
    return bad


def desired_save_violations(
    s: Lifecycle,
    e: Event,
    s2: Lifecycle,
    effects: tuple[Effect, ...],
    unsaved: set[Reason],
) -> list[str]:
    """국소 불변식(#3718): 바라는 상태, 사유, 돈 적이 있는가를 바꾸는 전이는 저장한다.

    예외는 ``UNSAVED_REASONS`` 의 사유로 바뀐 사유뿐이다(만난 예외는 ``unsaved`` 에
    적는다). 저장마다 그 값과 바뀐 뒤의 「돈 적이 있는가」를 복원한 것이 살아 있는
    상태에서 기동의 표가 말하는 것과 같고, 복원은 실행을 시작하지 않는다.
    """
    bad: list[str] = []
    saves = [f for f in effects if isinstance(f, SaveDesired)]
    before = (s.desired, s.reason, s.never_ran)
    after = (s2.desired, s2.reason, s2.never_ran)
    if before != after and not saves:
        only_reason = (s.desired, s.never_ran) == (s2.desired, s2.never_ran)
        if only_reason and s2.reason in UNSAVED_REASONS:
            unsaved.add(s2.reason)
        else:
            bad.append(f"저장 없이 바뀜 {before} -> {after}: {s} {e}")
    for f in saves:
        got, started = booted(Saved(f.desired, f.reason, never_ran=s2.never_ran))
        want = expected_boot(s2)
        if got != want or started:
            bad.append(f"기동의 표 {got} 시작 {started} != {want}: {f} {s2}")
    return bad


def saved_values(effects: tuple[Effect, ...], live: Lifecycle) -> set[Saved]:
    """효과가 낸 저장의 값(바뀐 뒤의 「돈 적이 있는가」와 함께)."""
    return {
        Saved(f.desired, f.reason, never_ran=live.never_ran)
        for f in effects
        if isinstance(f, SaveDesired)
    }


_RESTING_STAGES = (Stage.IDLE, Stage.DELETING, Stage.DELETE_STALLED)
_STOPPABLE_STAGES = (Stage.RUNNING, Stage.STOPPING, Stage.RESTART_WAIT)


def shown_set_violations(states: Iterable[Lifecycle]) -> list[str]:
    """이름 붙은 집합 셋(#3722)과 단계의 합치: 보이는 상태가 단계에 맞는 집합에 든다.

    실행 중이나 정지 중이면 ``ALIVE_SHOWN`` 에 들고 거꾸로도 그렇다. 재시작 대기이면
    오류다. 실행 중, 정지 중, 재시작 대기이면 ``STOPPABLE_SHOWN`` 에 든다. 쉼, 삭제 중,
    삭제 멈춤이면 ``RESTING_SHOWN`` 에 들거나 오류이고, 오류이면
    오류의 표지가 참이며 단계가 쉼이면 종료 중의 표지도 참이다. 삭제됨이면 보이는
    상태도 삭제됨이고 세 집합 어디에도 없다.
    """
    named = lifecycle.ALIVE_SHOWN | lifecycle.RESTING_SHOWN | lifecycle.STOPPABLE_SHOWN
    bad: list[str] = []
    for s in states:
        alive = s.stage in (Stage.RUNNING, Stage.STOPPING)
        if alive != (s.shown in lifecycle.ALIVE_SHOWN):
            bad.append(f"ALIVE_SHOWN과 단계가 어긋난다: {s}")
        elif s.stage is Stage.RESTART_WAIT and s.shown is not E:
            bad.append(f"재시작 대기의 보이는 상태가 오류가 아니다: {s}")
        elif s.stage in _STOPPABLE_STAGES and s.shown not in lifecycle.STOPPABLE_SHOWN:
            bad.append(
                f"정지할 것이 있는 단계의 보이는 상태가 STOPPABLE_SHOWN 밖이다: {s}"
            )
        elif s.stage in _RESTING_STAGES and s.shown is E:
            if not s.has_error or (s.stage is Stage.IDLE and not s.shutting_down):
                bad.append(f"쉬는 단계의 오류에 표지가 없다: {s}")
        elif s.stage in _RESTING_STAGES and s.shown not in lifecycle.RESTING_SHOWN:
            bad.append(f"쉬는 단계의 보이는 상태가 RESTING_SHOWN 밖이다: {s}")
        elif (s.stage is Stage.DELETED) != (s.shown is D) or (
            s.stage is Stage.DELETED and s.shown in named
        ):
            bad.append(f"삭제됨과 보이는 상태가 어긋난다: {s}")
    return bad


def test_named_shown_sets_cover_the_status_without_deleted() -> None:
    alive, resting = lifecycle.ALIVE_SHOWN, lifecycle.RESTING_SHOWN
    stoppable = lifecycle.STOPPABLE_SHOWN
    assert alive == {R, SG}
    assert resting == {C, S}
    assert stoppable == {R, E, SG}
    assert alive <= stoppable
    assert stoppable - alive == {E}
    assert not resting & stoppable
    assert alive | resting | stoppable == set(BotStatus) - {D}
    assert lifecycle.NAMED_SHOWN == {
        "ALIVE_SHOWN": alive,
        "RESTING_SHOWN": resting,
        "STOPPABLE_SHOWN": stoppable,
    }


@pytest.mark.parametrize(
    "policy", POLICIES, ids=lambda p: f"{p.max_restart_attempts}-{p.auto_restart}"
)
def test_exhaustive_search_holds_invariants(policy: Policy) -> None:
    """모든 도달 상태와 사건: 전함수, 불변식 아홉, 효과 순서, 무시 칸, 표시의 쌍.

    같은 탐색에서 정리의 경계와 시그널 채널의 닫힘(걸음마다), ``can_edit`` (도달
    상태마다)도 본다.
    """
    boundaries: list[str] = []
    channels: list[str] = []
    unsaved: set[Reason] = set()
    reached: set[Saved] = set()

    def on_step(
        s: Lifecycle, e: Event, s2: Lifecycle, effects: tuple[Effect, ...]
    ) -> None:
        boundaries.extend(cleanup_boundary_violations(s, e, s2, effects))
        boundaries.extend(halting_violations(s, e, s2, effects))
        channels.extend(channel_violations(s, e, s2, effects))
        if s2 is not s or effects:
            boundaries.extend(desired_save_violations(s, e, s2, effects, unsaved))
            reached.update(saved_values(effects, s2))

    out = explore(policy, on_step=on_step)
    assert not boundaries, boundaries[0][:2000]
    assert not channels, channels[0][:2000]
    assert unsaved == set(UNSAVED_REASONS)
    booted_values: set[Saved] = set()
    for saved in BOOT_SAVED:
        state, effects = restore(saved)
        booted_values.update(saved_values(effects, state))
        assert not any(isinstance(f, SaveDeleted) for f in effects), saved
    assert booted_values == set(FROM_BOOT)
    assert reached == set(BOOT_SAVED) - FROM_BOOT - WITHOUT_SAVE, sorted(
        map(repr, reached ^ (set(BOOT_SAVED) - FROM_BOOT - WITHOUT_SAVE))
    )
    key = f"{policy.max_restart_attempts}-{policy.auto_restart}"
    assert len(out.parents) == EXPECTED_STATES[key]
    assert len(out.parents) <= MAX_STATES
    assert not out.violations, _report(out.violations)
    settle = settle_violations(out)
    assert not settle, settle[0][:2000]
    assert out.categories == EXPECTED_IGNORED
    assert out.shown_pairs <= EXPECTED_SHOWN_PAIRS
    if policy.auto_restart:
        assert out.shown_pairs == EXPECTED_SHOWN_PAIRS
    edits, seen = can_edit_violations(out.parents)
    assert not edits, edits[0][:2000]
    assert seen == {True, False}
    shown = shown_set_violations(out.parents)
    assert not shown, shown[0][:2000]


def test_leaving_the_list_outside_the_delete_is_a_violation() -> None:
    """대조: 삭제로 가지 않는 걸음의 삭제의 저장과, 삭제로 가다 되돌아간 걸음."""
    event = Intent(Desired.RUN, CMD, None)
    alive = running().state
    bot = Bot()
    bot.intent(Desired.DELETE)
    going = bot.state

    def broken(s: Lifecycle, s2: Lifecycle, *effects: Effect) -> bool:
        return "9-list" in {n for n, _ in step_violations(s, event, s2, effects)}

    assert broken(alive, alive, SaveDeleted())
    assert broken(going, alive)
    assert not broken(going, going, SaveDeleted())
    assert not broken(alive, alive)


@pytest.mark.parametrize("asked", ["d2", None])
def test_a_delete_again_without_its_save_is_a_violation(asked: str | None) -> None:
    """대조: 멈춘 삭제에 온 삭제의 의도에서 저장을 빼거나 사유를 바꾼 걸음."""
    bot = Bot()
    bot.intent(Desired.DELETE, "d1", IntentReason.APPROVAL)
    while bot.state.step is not DeleteStep.SAVE:
        bot.end_step()
    bot.end_step(Outcome.FAILED)
    event = Intent(Desired.DELETE, CMD, asked)
    s2, effects = step(bot.state, event, bot.policy)

    def broken(*got: Effect) -> bool:
        found = step_violations(bot.state, event, s2, got)
        return "10-resave" in {name for name, _ in found}

    kept = [f for f in effects if not isinstance(f, SaveDesired)]
    assert not broken(*effects)
    assert broken(*kept)
    assert broken(*kept, SaveDesired(Desired.DELETE, Reason.COMMAND))


def test_a_transition_that_leaves_a_channel_open_is_a_violation() -> None:
    """대조: 닫기를 빼거나, 닫기의 다음에 효과를 넣거나, 닫고 RUNNING으로 끝난다."""

    def broken(
        bot: Bot, event: Event, s2: Lifecycle, effects: tuple[Effect, ...]
    ) -> bool:
        return bool(channel_violations(bot.state, event, s2, effects))

    delete = Intent(Desired.DELETE, CMD, None)
    failed = RunEnded(running().state.run, RunEnd.EXCEPTION)
    ended = RunEnded(stopping().state.run, RunEnd.CANCELLED)
    for bot, event in ((running(), delete), (running(), failed), (stopping(), ended)):
        s2, effects = step(bot.state, event, bot.policy)
        assert not broken(bot, event, s2, effects)
        kept = tuple(f for f in effects if not isinstance(f, CloseSignalChannel))
        assert broken(bot, event, s2, kept)
    for event in (delete, failed):
        bot = running()
        s2, effects = step(bot.state, event, bot.policy)
        [at] = [i for i, f in enumerate(effects) if isinstance(f, CloseSignalChannel)]
        save = SaveDesired(s2.desired, s2.reason)
        late = (*effects[: at + 1], save, *effects[at + 1 :])
        assert broken(bot, event, s2, late)
    bot = running()
    close = CloseSignalChannel(ChannelClose.BOT_STOPPED)
    assert broken(bot, failed, bot.state, (close, ShowStatus(E, R)))


def test_unnormalized_depth_six_and_normalization_commutes() -> None:
    """정규화하지 않은 깊이 6: 같은 검사와 정규화의 교환(번호, 식별자, 집계의 포화)."""
    policy = P1
    same = Shift(0, 0, {})
    mismatches: list[str] = []

    def commute(
        s: Lifecycle, e: Event, s2: Lifecycle, effects: tuple[Effect, ...]
    ) -> None:
        sh = shift_for(s, e)
        got_s, got_f = step(sh.state(s), sh.event(e), policy)
        lhs = (same.state(got_s), tuple(same.effect(f) for f in got_f))
        rhs = (sh.state(s2), tuple(sh.effect(f) for f in effects))
        if lhs != rhs and len(mismatches) < 3:
            mismatches.append(f"{s} {e}\n{lhs}\n{rhs}")

    out = explore(policy, normalized=False, depth=6, on_step=commute, starts=SAVED)
    assert not mismatches, mismatches[0][:3000]
    assert not out.violations, _report(out.violations)
    settle = settle_violations(out, limit=None)
    assert not settle, settle[0][:2000]


def test_stop_plan_rows_are_literal() -> None:
    assert STOP_PLAN == EXPECTED_STOP_PLAN
    assert set(STOP_PLAN) == set(Reason) - {Reason.SERVER_RESTART}


def test_delete_plan_and_step_effects_are_literal() -> None:
    assert DELETE_PLAN == EXPECTED_DELETE_PLAN
    assert STEP_EFFECTS == EXPECTED_STEP_EFFECTS


def test_halting_steps_are_the_last_of_the_delete_plan() -> None:
    assert HALTING_STEPS == frozenset({DeleteStep.SAVE})
    assert HALTING_STEPS == frozenset(DELETE_PLAN[-len(HALTING_STEPS) :])


@pytest.mark.parametrize("ending", ["failed", "deadline"])
def test_halting_step_ending_badly_stalls_and_the_retry_runs_the_whole_plan(
    ending: str,
) -> None:
    bot = Bot()
    bot.intent(Desired.DELETE, "d1")
    while bot.state.step not in HALTING_STEPS:
        bot.end_step(Outcome.FAILED)
        assert bot.state.stage is Stage.DELETING
    halted = bot.state.step
    if ending == "failed":
        bot.end_step(Outcome.FAILED)
    else:
        bot.deadline()
    assert bot.state.stage is Stage.DELETE_STALLED and bot.state.step is halted
    bot.intent(Desired.DELETE, "d2")
    assert bot.state.stage is Stage.DELETING
    assert (bot.state.step, *bot.state.remaining) == EXPECTED_DELETE_PLAN


def _stalled_at_the_deadline() -> Bot:
    """삭제의 멈춤 단계가 기한을 넘겨 멈춘 봇(#3683)."""
    bot = Bot()
    bot.intent(Desired.DELETE, "d1")
    while bot.state.step not in HALTING_STEPS:
        bot.end_step()
    bot.deadline()
    assert bot.state.stage is Stage.DELETE_STALLED
    return bot


def test_3683_late_ok_of_the_stalled_halting_step_ends_the_delete() -> None:
    """기한을 넘긴 저장이 늦게 성공하면 삭제됨: 타이머의 취소와 표시뿐(알림·답 없음)."""
    bot = _stalled_at_the_deadline()
    shown, halted, entry = bot.state.shown, bot.state.step, bot.state.entry
    assert halted is not None
    effects = bot.send(StepEnded(halted, entry, Outcome.OK, Tally()))
    assert effects == (
        CancelTimer(TimerKind.DEADLINE),
        ShowStatus(shown, BotStatus.DELETED),
    )
    assert bot.state.stage is Stage.DELETED
    assert (bot.state.step, bot.state.remaining) == (None, ())
    assert bot.state.shown is BotStatus.DELETED
    assert bot.state.waiters == frozenset()


@pytest.mark.parametrize("late", ["failed", "stale-entry", "after-the-retry"])
def test_3683_late_failure_or_stale_end_after_a_stall_is_ignored(late: str) -> None:
    """늦은 실패와 낡은 번호의 끝은 버린다. 다시 삭제의 새 저장과 헷갈리지 않는다."""
    bot = _stalled_at_the_deadline()
    halted, entry = bot.state.step, bot.state.entry
    assert halted is not None
    if late == "after-the-retry":
        bot.intent(Desired.DELETE, "d2")
        assert bot.state.entry == entry + 1
    outcome = Outcome.FAILED if late == "failed" else Outcome.OK
    late_entry = entry - 1 if late == "stale-entry" else entry
    before = bot.state
    assert bot.send(StepEnded(halted, late_entry, outcome, Tally())) == ()
    assert bot.state == before


def test_shown_pairs_are_literal() -> None:
    assert SHOWN_PAIRS == EXPECTED_SHOWN_PAIRS


def test_ignored_categories_literal() -> None:
    assert IGNORED_CATEGORIES == EXPECTED_IGNORED


def test_reply_codes_are_registered() -> None:
    codes = {
        v.code
        for v in vars(error_registry).values()
        if isinstance(v, error_registry.ErrorSpec)
    }
    for code in (
        BOT_NOT_FOUND,
        BOT_STATE_CONFLICT,
        ACCOUNT_SUSPENDED,
        SERVICE_UNAVAILABLE,
    ):
        assert code in codes


def test_intent_reason_maps_into_reason() -> None:
    for reason in IntentReason:
        assert Reason(reason.value).name == reason.name


def test_row1_intent_stop_from_running() -> None:
    bot = running()
    run = bot.state.run
    effects = bot.intent(Desired.STOP, "s", IntentReason.TELEGRAM)
    old = (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        SaveDesired(Desired.STOP, Reason.TELEGRAM),
        ShowStatus(R, SG),
    )
    new = (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        ShowStatus(R, SG),
        SaveDesired(Desired.STOP, Reason.TELEGRAM),
    )
    assert_only_the_save_moved(effects, new, old)
    assert bot.state.remaining == ROW_INTENT[1:]
    log = bot.finish()
    entered = [
        f
        for f in log
        if isinstance(f, (ExpireStops, CancelOpenOrders, ReclaimReservations))
    ]
    assert entered == [
        ExpireStops(Reason.TELEGRAM),
        CancelOpenOrders(),
        ReclaimReservations(),
    ]
    assert log[0] == CallOnStop(run)
    assert replies(log) == [Reply("s", True, Tally(), None)]
    assert bot.state.stage is Stage.IDLE and bot.state.shown is S


def test_row2_account_suspended_from_running() -> None:
    bot = running()
    run = bot.state.run
    effects = bot.send(AccountSuspended())
    old = (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        LeaveOrdersToAccount(),
        SaveDesired(Desired.STOP, Reason.ACCOUNT_SUSPENDED),
        ShowStatus(R, SG),
    )
    new = (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        LeaveOrdersToAccount(),
        ShowStatus(R, SG),
        SaveDesired(Desired.STOP, Reason.ACCOUNT_SUSPENDED),
    )
    assert_only_the_save_moved(effects, new, old)
    log = bot.finish()
    assert CancelOpenOrders() not in log
    assert ExpireStops(Reason.ACCOUNT_SUSPENDED) in log
    assert ReclaimReservations() in log
    assert bot.state.desired is Desired.STOP and bot.state.account_suspended


def test_row2_account_suspended_from_restart_wait() -> None:
    bot = waiting()
    effects = bot.send(AccountSuspended())
    old = (
        CancelTimer(RESTART),
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        LeaveOrdersToAccount(),
        SaveDesired(Desired.STOP, Reason.ACCOUNT_SUSPENDED),
        ShowStatus(E, SG),
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        SetTimer(DEADLINE, StopStep.EXPIRE_STOPS, 1),
    )
    new = (
        CancelTimer(RESTART),
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        LeaveOrdersToAccount(),
        ShowStatus(E, SG),
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        SetTimer(DEADLINE, StopStep.EXPIRE_STOPS, 1),
        SaveDesired(Desired.STOP, Reason.ACCOUNT_SUSPENDED),
    )
    assert_only_the_save_moved(effects, new, old)
    assert bot.state.remaining == (StopStep.RECLAIM,)


def test_row3_shutdown_ends_run_and_reclaims_only() -> None:
    bot = running()
    run = bot.state.run
    effects = bot.send(Shutdown())
    assert effects == (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        ShowStatus(R, SG),
    )
    assert bot.state.desired is Desired.RUN and bot.state.reason is Reason.SHUTDOWN
    log = bot.finish()
    assert not [
        f for f in log if isinstance(f, (ExpireStops, CancelOpenOrders, SaveDesired))
    ]
    assert ReclaimReservations() in log
    assert Notify(NotifyKind.STOPPED, Reason.SHUTDOWN) in log
    assert bot.state.stage is Stage.IDLE and bot.state.shutting_down
    assert not [f for f in log if isinstance(f, StartRun)]


@pytest.mark.parametrize(
    "policy", [P1, Policy(1, False)], ids=["exhausted", "auto-restart-off"]
)
def test_row4_restart_exhausted_cleans_orders_and_stops(policy: Policy) -> None:
    bot = running(policy)
    if policy.auto_restart:
        bot.run_ended()
        bot.send(RestartDue())
    run = bot.state.run
    effects = bot.run_ended(RunEnd.SIGNAL_LIMIT)
    old = (
        CloseGate(run),
        CallOnStop(run),
        CancelTimer(RESET),
        CloseSignalChannel(ChannelClose.BOT_STOPPED),
        ShowStatus(R, E),
        Publish(PublishKind.ERROR),
        Notify(NotifyKind.ERROR),
        SaveDesired(Desired.STOP, Reason.RESTART_EXHAUSTED),
        ShowStatus(E, SG),
        Publish(PublishKind.EXHAUSTED),
        Notify(NotifyKind.EXHAUSTED),
        ExpireStops(Reason.RESTART_EXHAUSTED),
        SetTimer(DEADLINE, StopStep.EXPIRE_STOPS, 1),
    )
    new = (
        CloseGate(run),
        CallOnStop(run),
        CancelTimer(RESET),
        CloseSignalChannel(ChannelClose.BOT_STOPPED),
        ShowStatus(R, E),
        Publish(PublishKind.ERROR),
        Notify(NotifyKind.ERROR),
        ShowStatus(E, SG),
        Publish(PublishKind.EXHAUSTED),
        Notify(NotifyKind.EXHAUSTED),
        ExpireStops(Reason.RESTART_EXHAUSTED),
        SetTimer(DEADLINE, StopStep.EXPIRE_STOPS, 1),
        SaveDesired(Desired.STOP, Reason.RESTART_EXHAUSTED),
    )
    assert_only_the_save_moved(effects, new, old)
    assert bot.state.desired is Desired.STOP
    assert bot.state.remaining == (StopStep.CANCEL_ORDERS, StopStep.RECLAIM)
    log = bot.finish()
    assert CancelOpenOrders() in log and ReclaimReservations() in log
    assert bot.state.stage is Stage.IDLE and bot.state.shown is S
    assert not [f for f in log if isinstance(f, StartRun)]


def test_row5_delete_from_idle_has_no_callback() -> None:
    bot = Bot()
    effects = bot.intent(Desired.DELETE, "d", IntentReason.APPROVAL)
    old = (
        CloseSignalChannel(ChannelClose.DELETED),
        SaveDesired(Desired.DELETE, Reason.APPROVAL),
        ExpireStops(Reason.APPROVAL),
        SetTimer(DEADLINE, DeleteStep.EXPIRE_STOPS, 1),
    )
    new = (
        CloseSignalChannel(ChannelClose.DELETED),
        ExpireStops(Reason.APPROVAL),
        SetTimer(DEADLINE, DeleteStep.EXPIRE_STOPS, 1),
        SaveDesired(Desired.DELETE, Reason.APPROVAL),
    )
    assert_only_the_save_moved(effects, new, old)
    assert bot.state.shown is S
    log = bot.finish()
    assert not [f for f in log if isinstance(f, CallOnStop)]
    assert [f for f in log if isinstance(f, ShowStatus)] == [ShowStatus(S, D)]
    steps = [
        f for f in log if not isinstance(f, (SetTimer, CancelTimer, Reply, ShowStatus))
    ]
    assert steps == [
        CancelOpenOrders(),
        Unsubscribe(),
        ReleaseVirtualExecutor(),
        RevokeSignalKey(),
        ClearSnapshot(),
        RefundBudget(),
        SaveDeleted(),
    ]
    assert replies(log) == [Reply("d", True, Tally(), None)]
    assert bot.state.stage is Stage.DELETED


def test_row5_delete_from_running_stops_first() -> None:
    bot = running()
    run = bot.state.run
    effects = bot.intent(Desired.DELETE, "d")
    old = (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        CloseSignalChannel(ChannelClose.DELETED),
        SaveDesired(Desired.DELETE, Reason.COMMAND),
        ShowStatus(R, SG),
    )
    new = (
        CloseGate(run),
        CancelRun(run),
        SetTimer(DEADLINE, StopStep.END_RUN, 1),
        CancelTimer(RESET),
        CloseSignalChannel(ChannelClose.DELETED),
        ShowStatus(R, SG),
        SaveDesired(Desired.DELETE, Reason.COMMAND),
    )
    assert_only_the_save_moved(effects, new, old)
    log = bot.finish()
    shown = [f for f in log if isinstance(f, ShowStatus)]
    assert shown == [ShowStatus(SG, S), ShowStatus(S, D)]
    assert log.count(CallOnStop(run)) == 1
    assert bot.state.stage is Stage.DELETED


def test_row6_failure_before_limit_keeps_orders_and_reservations() -> None:
    bot = running(Policy(2, True))
    run = bot.state.run
    effects = bot.run_ended(RunEnd.TIMEOUT_LIMIT)
    assert effects == (
        CloseGate(run),
        CallOnStop(run),
        CancelTimer(RESET),
        CloseSignalChannel(ChannelClose.BOT_STOPPED),
        ShowStatus(R, E),
        Publish(PublishKind.ERROR),
        Notify(NotifyKind.ERROR),
        SetTimer(RESTART),
    )
    assert bot.state.stage is Stage.RESTART_WAIT
    assert bot.state.attempts == 1 and bot.state.has_error


@pytest.mark.parametrize("never_ran,shown", [(False, S), (True, C)])
def test_row7_restore_running_becomes_stopped_by_server_restart(
    never_ran: bool, shown: BotStatus
) -> None:
    state, effects = restore(Saved(Desired.RUN, Reason.COMMAND, never_ran))
    assert effects == (SaveDesired(Desired.STOP, Reason.SERVER_RESTART),)
    assert state.stage is Stage.IDLE and state.shown is shown
    assert (state.desired, state.reason) == (Desired.STOP, Reason.SERVER_RESTART)


def test_restore_stop_and_delete() -> None:
    state, effects = restore(Saved(Desired.STOP, Reason.ACCOUNT_SUSPENDED, False))
    assert effects == () and state.reason is Reason.ACCOUNT_SUSPENDED
    state, effects = restore(
        Saved(Desired.DELETE, Reason.COMMAND, False, DeleteStep.DETACH)
    )
    assert state.stage is Stage.DELETING and state.entry == 1
    assert state.remaining == (DeleteStep.SAVE,)
    assert effects == (
        Unsubscribe(),
        ReleaseVirtualExecutor(),
        RevokeSignalKey(),
        ClearSnapshot(),
        SetTimer(DEADLINE, DeleteStep.DETACH, 1),
    )


def test_idle_account_suspended_only_expires_stops() -> None:
    bot = Bot()
    assert bot.send(AccountSuspended()) == (
        ExpireStops(Reason.ACCOUNT_SUSPENDED),
        LeaveOrdersToAccount(),
    )
    assert bot.state.account_suspended and bot.state.stage is Stage.IDLE


def test_restart_due_keeps_attempts_and_error() -> None:
    bot = waiting(Policy(2, True))
    run = bot.state.run
    assert bot.send(RestartDue()) == (
        StartRun(run + 1),
        ShowStatus(E, R),
        SetTimer(RESET),
    )
    assert bot.state.attempts == 1 and bot.state.has_error


def test_restart_count_reset_clears_attempts_only() -> None:
    bot = waiting(Policy(2, True))
    bot.send(RestartDue())
    assert bot.send(RestartCountReset()) == ()
    assert bot.state.attempts == 0 and bot.state.stage is Stage.RUNNING


def test_attempts_limit_is_strict() -> None:
    bot = running(Policy(1, True))
    bot.run_ended()
    assert bot.state.attempts == 1
    bot.send(RestartDue())
    bot.run_ended()
    assert bot.state.stage is Stage.STOPPING
    assert bot.state.reason is Reason.RESTART_EXHAUSTED
    assert bot.state.attempts == 1


def test_save_ok_does_not_save_again() -> None:
    bot = Bot()
    bot.intent(Desired.DELETE, "d")
    while bot.state.step is not DeleteStep.SAVE:
        bot.end_step()
    effects = bot.end_step()
    assert effects == (
        CancelTimer(DEADLINE),
        ShowStatus(S, D),
        Reply("d", True, Tally(), None),
    )


def test_account_resumed_only_lowers_flag() -> None:
    bot = running()
    bot.send(AccountSuspended())
    bot.finish()
    assert bot.send(AccountResumed()) == ()
    assert not bot.state.account_suspended
    assert bot.state.stage is Stage.IDLE and bot.state.desired is Desired.STOP


def test_decision1_idempotent_intents() -> None:
    bot = running()
    assert bot.intent(Desired.RUN, "r") == (Reply("r", True, None, None),)
    bot.intent(Desired.STOP, "s1")
    assert bot.intent(Desired.STOP, "s2") == ()
    log = bot.finish()
    assert replies(log) == [
        Reply("s1", True, Tally(), None),
        Reply("s2", True, Tally(), None),
    ]
    assert Bot().intent(Desired.STOP, "s") == (Reply("s", True, Tally(), None),)
    bot = Bot()
    bot.intent(Desired.DELETE, "d1")
    assert bot.intent(Desired.DELETE, "d2") == ()
    log = bot.finish()
    assert {r.request_id for r in replies(log)} == {"d1", "d2"}


def test_decision1_run_during_stop_starts_after_stop() -> None:
    bot = stopping()
    assert bot.intent(Desired.RUN, "r") == (SaveDesired(Desired.RUN, Reason.COMMAND),)
    log = bot.finish()
    assert bot.state.stage is Stage.RUNNING
    assert replies(log) == [
        Reply("s", True, Tally(), None),
        Reply("r", True, None, None),
    ]
    assert ShowStatus(S, R) in log and Publish(PublishKind.STARTED) in log


@pytest.mark.parametrize(
    "stage", ["deleted", "deleting", "stalled", "stopping-to-delete"]
)
@pytest.mark.parametrize("desired", [Desired.RUN, Desired.STOP])
def test_decision1_deleting_rejects_run_and_stop(stage: str, desired: Desired) -> None:
    bot = running() if stage == "stopping-to-delete" else Bot()
    bot.intent(Desired.DELETE)
    if stage == "deleted":
        bot.finish()
    if stage == "stalled":
        while bot.state.step is not DeleteStep.SAVE:
            bot.end_step()
        bot.end_step(Outcome.FAILED)
    before = bot.state
    assert bot.intent(desired, "x") == (Reply("x", False, None, BOT_NOT_FOUND),)
    assert bot.state == before


def test_decision1_deleted_rejects_delete() -> None:
    bot = Bot()
    bot.intent(Desired.DELETE)
    bot.finish()
    assert bot.intent(Desired.DELETE, "x") == (Reply("x", False, None, BOT_NOT_FOUND),)


def test_decision2_human_start_clears_attempts_and_error() -> None:
    """옛 튜플은 main 8617a7f7의 전이 함수의 출력이다(단언을 옛 튜플에 대어 확인)."""
    bot = waiting(Policy(2, True))
    run = bot.state.run + 1
    effects = bot.intent(Desired.RUN, "r")
    assert bot.state.attempts == 0 and not bot.state.has_error
    old = (
        SaveDesired(Desired.RUN, Reason.COMMAND),
        CancelTimer(RESTART),
        StartRun(run),
        ShowStatus(E, R),
        SetTimer(RESET),
        Reply("r", True, None, None),
    )
    new = (
        CancelTimer(RESTART),
        StartRun(run),
        ShowStatus(E, R),
        SetTimer(RESET),
        SaveDesired(Desired.RUN, Reason.COMMAND),
        Reply("r", True, None, None),
    )
    assert_only_the_save_moved(effects, new, old)
    bot = waiting(Policy(2, True))
    bot.intent(Desired.STOP)
    bot.finish()
    assert bot.state.attempts == 1 and bot.state.has_error
    bot.intent(Desired.RUN)
    assert bot.state.attempts == 0 and not bot.state.has_error


def test_decision2_start_after_stop_clears_attempts() -> None:
    bot = waiting(Policy(2, True))
    bot.send(RestartDue())
    bot.intent(Desired.STOP)
    bot.intent(Desired.RUN)
    bot.finish()
    assert bot.state.stage is Stage.RUNNING
    assert bot.state.attempts == 0 and not bot.state.has_error


@pytest.mark.parametrize("reason", list(STOP_PLAN), ids=lambda r: r.value)
def test_decision5_every_step_has_a_deadline(reason: Reason) -> None:
    plan = STOP_PLAN[reason]
    bot = running()
    if reason is Reason.RESTART_EXHAUSTED:
        bot = running(Policy(1, False))
        bot.run_ended()
    elif reason is Reason.ACCOUNT_SUSPENDED:
        bot.send(AccountSuspended())
    elif reason is Reason.SHUTDOWN:
        bot.send(Shutdown())
    else:
        bot.intent(Desired.STOP, "s", IntentReason(reason.value))
    seen = []
    while bot.state.stage is Stage.STOPPING:
        seen.append(bot.state.step)
        bot.deadline()
    assert tuple(seen) == plan
    assert bot.state.tally == Tally(incomplete=len(plan))
    assert Notify(NotifyKind.CLEANUP_FAILED) in bot.effects


def test_decision5_delete_deadlines_end_in_stall() -> None:
    bot = Bot()
    bot.intent(Desired.DELETE, "d")
    seen = []
    while bot.state.stage is Stage.DELETING:
        seen.append(bot.state.step)
        bot.deadline()
    assert tuple(seen) == DELETE_PLAN
    assert bot.state.stage is Stage.DELETE_STALLED
    assert replies(bot.effects) == [Reply("d", False, Tally(incomplete=4), None)]


def test_decision5_end_run_deadline_abandons_run_once() -> None:
    bot = stopping()
    run = bot.state.run
    effects = bot.deadline()
    assert effects[0] == CallOnStop(run)
    assert bot.send(RunEnded(run, RunEnd.CANCELLED)) == ()


def test_decision6_reply_carries_tally_and_failure_notifies() -> None:
    bot = stopping()
    bot.run_ended(RunEnd.CANCELLED)
    bot.end_step(tally=Tally(cancelled=2))
    bot.end_step(Outcome.PARTIAL, Tally(cancelled=1, lookup_failed=1))
    log = list(bot.end_step())
    assert replies(log) == [Reply("s", True, Tally(cancelled=3, lookup_failed=1), None)]
    assert Notify(NotifyKind.CLEANUP_FAILED) in log
    bot = stopping()
    log = bot.finish()
    assert Notify(NotifyKind.CLEANUP_FAILED) not in log


def test_decision7_callback_once_per_run_on_error_and_stop() -> None:
    bot = running(Policy(2, True))
    first = bot.state.run
    assert bot.run_ended().count(CallOnStop(first)) == 1
    bot.send(RestartDue())
    second = bot.state.run
    bot.intent(Desired.STOP)
    log = bot.finish()
    assert log.count(CallOnStop(second)) == 1 and CallOnStop(first) not in log


def test_decision8_account_resumed_does_not_start() -> None:
    bot = running()
    bot.send(AccountSuspended())
    bot.finish()
    bot.send(AccountResumed())
    assert bot.state.stage is Stage.IDLE
    assert bot.state.reason is Reason.ACCOUNT_SUSPENDED


@pytest.mark.parametrize(
    "displace,code",
    [
        (Intent(Desired.STOP, CMD, None), BOT_STATE_CONFLICT),
        (AccountSuspended(), ACCOUNT_SUSPENDED),
        (Intent(Desired.DELETE, CMD, None), BOT_NOT_FOUND),
        (Shutdown(), SERVICE_UNAVAILABLE),
    ],
    ids=["stop", "account", "delete", "shutdown"],
)
def test_maintainer_displaced_run_waiter_is_answered(
    displace: Event, code: str
) -> None:
    bot = stopping()
    bot.intent(Desired.RUN, "r")
    effects = bot.send(displace)
    assert Reply("r", False, None, code) in effects
    assert all(d is not Desired.RUN for d, _ in bot.state.waiters)
    log = bot.finish()
    assert not [f for f in log if isinstance(f, StartRun)]


def test_rejection_priority() -> None:
    bot = Bot()
    bot.send(AccountSuspended())
    bot.send(Shutdown())
    assert bot.intent(Desired.RUN, "r") == (
        Reply("r", False, None, SERVICE_UNAVAILABLE),
    )
    bot = Bot()
    bot.send(AccountSuspended())
    assert bot.intent(Desired.RUN, "r") == (Reply("r", False, None, ACCOUNT_SUSPENDED),)
    bot = running()
    bot.intent(Desired.DELETE)
    bot.send(Shutdown())
    assert bot.intent(Desired.RUN, "r") == (Reply("r", False, None, BOT_NOT_FOUND),)


def test_case_retry_after_stalled_save_ignores_late_signals() -> None:
    bot = Bot()
    bot.intent(Desired.DELETE, "d1")
    while bot.state.step is not DeleteStep.SAVE:
        bot.end_step()
    old = bot.state.entry
    bot.end_step(Outcome.FAILED)
    assert bot.state.stage is Stage.DELETE_STALLED
    assert Notify(NotifyKind.CLEANUP_FAILED) in bot.effects
    effects = bot.intent(Desired.DELETE, "d2")
    assert effects == (
        ExpireStops(Reason.COMMAND),
        SetTimer(DEADLINE, DeleteStep.EXPIRE_STOPS, old + 1),
        SaveDesired(Desired.DELETE, Reason.COMMAND),
    )
    assert bot.state.stage is Stage.DELETING and bot.state.entry == old + 1
    before = bot.state
    assert bot.send(Deadline(DeleteStep.SAVE, old)) == ()
    assert bot.send(StepEnded(DeleteStep.SAVE, old, Outcome.FAILED, Tally())) == ()
    assert bot.state == before
    while bot.state.step is not DeleteStep.SAVE:
        effects = bot.end_step()
    assert effects == (
        RefundBudget(),
        SaveDeleted(),
        SetTimer(DEADLINE, DeleteStep.SAVE, old + 4),
    )
    before = bot.state
    assert bot.send(Deadline(DeleteStep.SAVE, old)) == ()
    assert bot.send(StepEnded(DeleteStep.SAVE, old, Outcome.FAILED, Tally())) == ()
    assert bot.state == before
    effects = bot.end_step()
    assert bot.state.stage is Stage.DELETED
    assert replies(effects) == [Reply("d2", True, Tally(), None)]


def test_case_cancel_orders_deadline_counts_incomplete() -> None:
    bot = stopping()
    bot.run_ended(RunEnd.CANCELLED)
    bot.end_step()
    assert bot.state.step is StopStep.CANCEL_ORDERS
    bot.deadline()
    log = list(bot.end_step())
    assert replies(log) == [Reply("s", True, Tally(incomplete=1), None)]
    assert Notify(NotifyKind.CLEANUP_FAILED) in log


def test_case_reaches_delete_stalled_terminal() -> None:
    bot = Bot()
    bot.intent(Desired.DELETE)
    while bot.state.step is not DeleteStep.SAVE:
        bot.end_step()
    bot.deadline()
    assert bot.state.stage is Stage.DELETE_STALLED and not bot.state.waiters


@pytest.mark.parametrize("start", ["running", "restart-wait"])
def test_case_reaches_shutting_down_idle_terminal(start: str) -> None:
    bot = running() if start == "running" else waiting()
    bot.send(Shutdown())
    bot.finish()
    assert bot.state.stage is Stage.IDLE and bot.state.shutting_down
    assert bot.state.desired is Desired.RUN
    assert bot.intent(Desired.RUN, "r") == (
        Reply("r", False, None, SERVICE_UNAVAILABLE),
    )


def test_case_new_cleanup_starts_with_empty_tally() -> None:
    bot = stopping()
    bot.deadline()
    bot.finish()
    assert bot.state.tally == Tally(incomplete=1)
    bot.intent(Desired.RUN)
    bot.intent(Desired.STOP, "s2")
    log = bot.finish()
    assert replies(log) == [Reply("s2", True, Tally(), None)]
    assert Notify(NotifyKind.CLEANUP_FAILED) not in log
    bot = Bot()
    bot.intent(Desired.DELETE, "d1")
    while bot.state.stage is Stage.DELETING:
        bot.deadline()
    bot.intent(Desired.DELETE, "d2")
    assert bot.state.tally == Tally()
    log = bot.finish()
    assert replies(log) == [Reply("d2", True, Tally(), None)]
    assert Notify(NotifyKind.CLEANUP_FAILED) not in log


@pytest.mark.parametrize("end", ["run-ended", "deadline"])
@pytest.mark.parametrize("cause", ["stop", "shutdown", "account"])
def test_end_run_closes_signal_channel_with_callback(end: str, cause: str) -> None:
    bot = running()
    run = bot.state.run
    if cause == "stop":
        bot.intent(Desired.STOP)
    elif cause == "shutdown":
        bot.send(Shutdown())
    else:
        bot.send(AccountSuspended())
    effects = bot.run_ended(RunEnd.CANCELLED) if end == "run-ended" else bot.deadline()
    assert effects[:2] == (
        CallOnStop(run),
        CloseSignalChannel(ChannelClose.BOT_STOPPED),
    )


def test_signal_channel_closes_once_per_run_on_delete_paths() -> None:
    bot = running()
    effects = bot.intent(Desired.DELETE)
    log = [*effects, *bot.finish()]
    closes = [f for f in log if isinstance(f, CloseSignalChannel)]
    assert closes == [CloseSignalChannel(ChannelClose.DELETED)]
    bot = stopping()
    bot.intent(Desired.DELETE)
    log = bot.finish()
    closes = [f for f in log if isinstance(f, CloseSignalChannel)]
    assert closes == []
    bot = running()
    log = list(bot.run_ended())
    closes = [f for f in log if isinstance(f, CloseSignalChannel)]
    assert closes == [CloseSignalChannel(ChannelClose.BOT_STOPPED)]


@pytest.mark.parametrize("outcome", [Outcome.FAILED, Outcome.PARTIAL])
def test_step_not_ok_counts_as_failure_even_with_empty_tally(outcome: Outcome) -> None:
    bot = stopping()
    bot.run_ended(RunEnd.CANCELLED)
    bot.end_step()
    bot.end_step(outcome)
    log = bot.finish()
    assert replies(log) == [Reply("s", True, Tally(steps_failed=1), None)]
    assert Notify(NotifyKind.CLEANUP_FAILED) in log


def test_account_suspended_while_stopping_to_delete_only_flags() -> None:
    bot = running()
    bot.intent(Desired.DELETE)
    assert bot.send(AccountSuspended()) == ()
    assert bot.state.account_suspended
    assert bot.state.desired is Desired.DELETE


def test_case_stop_then_delete_keeps_tally() -> None:
    bot = running()
    bot.intent(Desired.DELETE, "d")
    bot.run_ended(RunEnd.CANCELLED)
    bot.end_step()
    bot.end_step(tally=Tally(cancelled=2, lookup_failed=1))
    bot.end_step()
    assert bot.state.stage is Stage.DELETING
    assert bot.state.tally == Tally(cancelled=2, lookup_failed=1)
    log = bot.finish()
    assert replies(log) == [Reply("d", True, Tally(cancelled=2), None)]
    assert Notify(NotifyKind.CLEANUP_FAILED) not in log


CLEANUP = Notify(NotifyKind.CLEANUP_FAILED)


def stop_into_delete(
    stop_cancel: Tally, reclaim: Outcome = Outcome.OK, rid: str = "d"
) -> tuple[Bot, list[Effect]]:
    """실행 중인 봇을 삭제해 정지의 네 단계를 돌고, 정지의 끝의 걸음까지의 효과."""
    bot = running()
    log = list(bot.intent(Desired.DELETE, rid))
    log.extend(bot.run_ended(RunEnd.CANCELLED))
    log.extend(bot.end_step())
    assert bot.state.step is StopStep.CANCEL_ORDERS
    partial = stop_cancel.failed or stop_cancel.lookup_failed
    log.extend(bot.end_step(Outcome.PARTIAL if partial else Outcome.OK, stop_cancel))
    assert bot.state.step is StopStep.RECLAIM
    log.extend(bot.end_step(reclaim))
    assert bot.state.stage is Stage.DELETING
    assert bot.state.step is DeleteStep.EXPIRE_STOPS
    log.extend(bot.end_step())
    assert bot.state.step is DeleteStep.CANCEL_ORDERS
    return bot, log


def test_case_stop_into_delete_notifies_cleanup_once_at_the_delete_end() -> None:
    """정지의 끝의 걸음은 「봇 중지」만 내고, 미완의 알림은 삭제의 끝에서 한 번이다."""
    bot, log = stop_into_delete(Tally(failed=1))
    assert Notify(NotifyKind.STOPPED, Reason.COMMAND) in log
    assert CLEANUP not in log
    bot.end_step(Outcome.PARTIAL, Tally(failed=1))
    assert bot.state.tally == Tally(failed=1)
    end = bot.finish()
    assert bot.state.stage is Stage.DELETED
    assert end.count(CLEANUP) == 1
    assert replies(end) == [Reply("d", True, Tally(failed=1), None)]


def test_case_delete_retry_replaces_the_stop_cancel_failure() -> None:
    """정지가 취소하지 못한 주문을 삭제의 취소가 취소하면 실패가 없고 알림도 없다."""
    bot, log = stop_into_delete(Tally(failed=1))
    bot.end_step(tally=Tally(cancelled=1))
    end = bot.finish()
    assert replies(end) == [Reply("d", True, Tally(cancelled=1), None)]
    assert CLEANUP not in [*log, *end]


def test_case_stop_step_failure_lasts_to_the_delete_end() -> None:
    """정지의 회수가 예외로 끝난 것(단계의 실패)은 삭제의 취소가 지우지 않는다."""
    bot, log = stop_into_delete(Tally(cancelled=1), reclaim=Outcome.FAILED)
    assert CLEANUP not in log
    bot.end_step()
    end = bot.finish()
    want = Tally(cancelled=1, steps_failed=1)
    assert replies(end) == [Reply("d", True, want, None)]
    assert end.count(CLEANUP) == 1


@pytest.mark.parametrize(
    ("stop_cancel", "ending", "want"),
    [
        (
            Tally(lookup_failed=1),
            (Outcome.PARTIAL, Tally(lookup_failed=1)),
            Tally(lookup_failed=1),
        ),
        (
            Tally(cancelled=1, failed=1, skipped=1),
            (Outcome.PARTIAL, Tally(lookup_failed=1)),
            Tally(cancelled=1, failed=1, lookup_failed=1, skipped=1),
        ),
        (
            Tally(cancelled=1, failed=1, skipped=1),
            (Outcome.FAILED, Tally()),
            Tally(cancelled=1, failed=1, skipped=1, steps_failed=1),
        ),
        (
            Tally(failed=1, skipped=1),
            None,
            Tally(failed=1, incomplete=1, skipped=1),
        ),
    ],
    ids=["lookup-twice", "lookup-after-failure", "raised", "deadline"],
)
def test_case_delete_cancel_without_a_lookup_keeps_the_stop_values(
    stop_cancel: Tally, ending: tuple[Outcome, Tally] | None, want: Tally
) -> None:
    """삭제의 취소가 조회에 실패했거나 예외나 기한으로 끝나면 앞의 값을 둔다."""
    bot, _ = stop_into_delete(stop_cancel)
    if ending is None:
        bot.deadline()
    else:
        bot.end_step(*ending)
    assert bot.state.tally == want
    end = bot.finish()
    assert replies(end) == [Reply("d", True, want, None)]
    assert end.count(CLEANUP) == 1


@pytest.mark.parametrize("carried", [Tally(), Tally(failed=1)], ids=["empty", "failed"])
def test_case_raised_delete_cancel_keeps_the_failures_and_adds_a_step_failure(
    carried: Tally,
) -> None:
    """예외로 끝난 삭제의 취소는 앞의 취소 실패를 두고 단계의 실패 하나를 더한다."""
    bot, _ = stop_into_delete(Tally(failed=1))
    bot.end_step(Outcome.FAILED, carried)
    want = Tally(failed=1, steps_failed=1)
    assert bot.state.tally == want
    end = bot.finish()
    assert replies(end) == [Reply("d", True, want, None)]
    assert end.count(CLEANUP) == 1


_BEFORE = Tally(
    cancelled=1, failed=1, lookup_failed=1, incomplete=1, skipped=1, steps_failed=1
)
_CARRIED = Tally(cancelled=2, failed=2, incomplete=2, skipped=2)


@pytest.mark.parametrize(
    ("before", "ending", "want"),
    [
        (
            _BEFORE,
            (Outcome.PARTIAL, _CARRIED),
            Tally(
                cancelled=3,
                failed=2,
                lookup_failed=0,
                incomplete=3,
                skipped=2,
                steps_failed=1,
            ),
        ),
        (
            _BEFORE,
            (Outcome.PARTIAL, replace(_CARRIED, lookup_failed=1)),
            Tally(
                cancelled=3,
                failed=1,
                lookup_failed=1,
                incomplete=3,
                skipped=1,
                steps_failed=1,
            ),
        ),
        (
            replace(_BEFORE, lookup_failed=0),
            (Outcome.PARTIAL, replace(_CARRIED, lookup_failed=1)),
            Tally(
                cancelled=3,
                failed=1,
                lookup_failed=1,
                incomplete=3,
                skipped=1,
                steps_failed=1,
            ),
        ),
        (
            _BEFORE,
            (Outcome.FAILED, _CARRIED),
            Tally(
                cancelled=3,
                failed=1,
                lookup_failed=1,
                incomplete=3,
                skipped=1,
                steps_failed=1,
            ),
        ),
        (
            _BEFORE,
            (Outcome.FAILED, replace(_CARRIED, incomplete=0)),
            Tally(
                cancelled=3,
                failed=1,
                lookup_failed=1,
                incomplete=1,
                skipped=1,
                steps_failed=2,
            ),
        ),
        (
            _BEFORE,
            None,
            Tally(
                cancelled=1,
                failed=1,
                lookup_failed=1,
                incomplete=2,
                skipped=1,
                steps_failed=1,
            ),
        ),
    ],
    ids=[
        "looked-up",
        "lookup-failed",
        "lookup-failed-fresh",
        "raised-counted",
        "raised",
        "deadline",
    ],
)
def test_case_delete_cancel_rule_for_every_tally_field(
    before: Tally, ending: tuple[Outcome, Tally] | None, want: Tally
) -> None:
    """칸마다 삭제의 취소 단계의 끝의 규칙: 바꾼다, 더한다, 앞의 값을 둔다(bot 03).

    앞의 값 1과 그 단계의 값 2가 달라 세 규칙이 다른 답을 낸다(바꾸면 2, 더하면 3,
    두면 1). 기대값은 스펙의 문장으로 손으로 셈한 것이다.
    """
    bot, _ = stop_into_delete(Tally())
    bot.state = replace(bot.state, tally=before)
    if ending is None:
        bot.deadline()
    else:
        bot.end_step(*ending)
    assert bot.state.tally == want
    end = bot.finish()
    assert bot.state.stage is Stage.DELETED
    assert replies(end) == [Reply("d", True, want, None)]


def test_case_delete_again_after_a_stall_is_a_new_delete() -> None:
    """다시 삭제는 그 정리의 집계만 싣고, 다시 멈추면 한 번 더 알린다."""
    bot, log = stop_into_delete(Tally(failed=1))
    bot.end_step(Outcome.PARTIAL, Tally(failed=1))
    bot.end_step()
    assert bot.state.step is DeleteStep.SAVE
    stalled = list(bot.end_step(Outcome.FAILED))
    assert bot.state.stage is Stage.DELETE_STALLED
    assert replies(stalled) == [
        Reply("d", False, Tally(failed=1, steps_failed=1), None)
    ]
    assert [*log, *stalled].count(CLEANUP) == 1
    bot.intent(Desired.DELETE, "d2")
    again = []
    while bot.state.step is not DeleteStep.SAVE:
        again.extend(bot.end_step())
    again.extend(bot.end_step(Outcome.FAILED))
    assert bot.state.stage is Stage.DELETE_STALLED
    assert replies(again) == [Reply("d2", False, Tally(steps_failed=1), None)]
    assert again.count(CLEANUP) == 1
    bot.intent(Desired.DELETE, "d3")
    done = bot.finish()
    assert bot.state.stage is Stage.DELETED
    assert replies(done) == [Reply("d3", True, Tally(), None)]
    assert CLEANUP not in done


MAX_RUN_TIMEOUT = 120.0


@pytest.mark.parametrize(
    ("plan", "seconds"),
    [
        (STOP_PLAN[Reason.COMMAND], 210.0),
        (STOP_PLAN[Reason.RESTART_EXHAUSTED], 90.0),
        (
            tuple(s for s in STOP_PLAN[Reason.COMMAND] if s is not StopStep.END_RUN),
            90.0,
        ),
        (STOP_PLAN[Reason.ACCOUNT_SUSPENDED], 180.0),
        ((*STOP_PLAN[Reason.COMMAND], *DELETE_PLAN), 330.0),
        (DELETE_PLAN, 120.0),
        (STOP_PLAN[Reason.SHUTDOWN], 150.0),
    ],
    ids=[
        "stop-running",
        "exhausted",
        "stop-restart-wait",
        "account-suspended",
        "delete-running",
        "delete-idle",
        "shutdown-model-sum",
    ],
)
def test_reply_budget_at_the_largest_step_timeout(
    plan: tuple[Step, ...], seconds: float
) -> None:
    """최대 설정(스텝 시간 제한 120초) 기준의 정리의 기한의 합."""
    assert reply_budget(plan, MAX_RUN_TIMEOUT) == seconds


def test_step_deadline_constants() -> None:
    assert STEP_DEADLINE_SECONDS == 30.0
    assert step_deadline(StopStep.END_RUN, 45.0) == 45.0
    assert all(
        step_deadline(s, 45.0) == STEP_DEADLINE_SECONDS
        for s in STEP_EFFECTS
        if s is not StopStep.END_RUN
    )


def test_shutdown_budget_fits_the_outer_thirty_seconds() -> None:
    """바깥 30초 = 알림 유예 5 + IPC drain 5 + 브로커와 DB 닫기의 여유 + 봇의 몫."""
    assert SHUTDOWN_RUN_DEADLINE_SECONDS == 5.0
    assert SHUTDOWN_TOTAL_DEADLINE_SECONDS == 10.0
    assert SHUTDOWN_RUN_DEADLINE_SECONDS < SHUTDOWN_TOTAL_DEADLINE_SECONDS
    assert 5.0 + 5.0 + SHUTDOWN_TOTAL_DEADLINE_SECONDS < 30.0


# ── #3658: 집계의 건너뜀 칸과 멈춘 사유의 판정(전수 탐색을 되풀이하지 않는 작은 표) ──


def test_tally_add_carries_all_six_fields() -> None:
    total = Tally(1, 2, 3, 4, 5, 6) + Tally(10, 20, 30, 40, 50, 60)
    assert total == Tally(
        cancelled=11,
        failed=22,
        lookup_failed=33,
        incomplete=44,
        skipped=55,
        steps_failed=66,
    )


def test_tally_skipped_alone_is_not_a_failure() -> None:
    assert not Tally(skipped=3).has_failure
    assert Tally(skipped=3, failed=1).has_failure
    assert Tally(steps_failed=1).has_failure


_RAN = restore(Saved(Desired.STOP, Reason.COMMAND, never_ran=False))[0]
_STOP_REASON_ROWS: dict[str, tuple[dict[str, object], Reason | None]] = {
    "command_idle": ({}, Reason.COMMAND),
    "stopping": ({"stage": Stage.STOPPING, "reason": Reason.APPROVAL}, Reason.APPROVAL),
    "restart_wait": (
        {"desired": Desired.RUN, "stage": Stage.RESTART_WAIT, "has_error": True},
        None,
    ),
    "running": ({"desired": Desired.RUN, "stage": Stage.RUNNING}, None),
    "created": ({"never_ran": True}, None),
    "suspended_never_ran": ({"never_ran": True, "account_suspended": True}, None),
    "suspended_then_resumed": (
        {"reason": Reason.ACCOUNT_SUSPENDED},
        Reason.ACCOUNT_SUSPENDED,
    ),
    "exhausted": (
        {"reason": Reason.RESTART_EXHAUSTED, "has_error": True},
        Reason.RESTART_EXHAUSTED,
    ),
    "shutdown_stopping": (
        {
            "desired": Desired.RUN,
            "reason": Reason.SHUTDOWN,
            "stage": Stage.STOPPING,
            "shutting_down": True,
        },
        Reason.SHUTDOWN,
    ),
    "shutdown_idle": (
        {"desired": Desired.RUN, "reason": Reason.SHUTDOWN, "shutting_down": True},
        Reason.SHUTDOWN,
    ),
    "delete_stopping": ({"desired": Desired.DELETE, "stage": Stage.STOPPING}, None),
    "deleting": ({"desired": Desired.DELETE, "stage": Stage.DELETING}, None),
    "delete_stalled": (
        {"desired": Desired.DELETE, "stage": Stage.DELETE_STALLED},
        None,
    ),
    "delete_stopping_with_the_shutdown_reason": (
        {
            "desired": Desired.DELETE,
            "reason": Reason.SHUTDOWN,
            "stage": Stage.STOPPING,
            "shutting_down": True,
        },
        None,
    ),
}


@pytest.mark.parametrize("row", list(_STOP_REASON_ROWS))
def test_stop_reason_table(row: str) -> None:
    fields, expected = _STOP_REASON_ROWS[row]
    state = replace(_RAN, **fields)  # type: ignore[arg-type]
    assert lifecycle.stop_reason(state) is expected


@pytest.mark.parametrize(
    ("never_ran", "expected"), [(False, Reason.SERVER_RESTART), (True, None)]
)
def test_stop_reason_after_the_restore_of_a_running_bot(
    never_ran: bool, expected: Reason | None
) -> None:
    """``restore`` 가 실행을 바라던 봇에 쓰는 ``server_restart`` 의 답을 고정한다."""
    state, _ = restore(Saved(Desired.RUN, Reason.COMMAND, never_ran=never_ran))
    assert state.reason is Reason.SERVER_RESTART
    assert lifecycle.stop_reason(state) is expected


# ── #3682: 정지 중에 겹친 요청과 「봇 중지」 알림의 사유(겹침의 표 열두 행) ──

TG, APR, RULE = IntentReason.TELEGRAM, IntentReason.APPROVAL, IntentReason.RULE_ENGINE
type _Act = tuple[str, IntentReason | None]
type _Row = tuple[tuple[_Act, ...], _Act, Reason, list[tuple[str, str]]]


def _act(bot: Bot, act: _Act, rid: str) -> tuple[Effect, ...]:
    kind, reason = act
    if kind == "account":
        return bot.send(AccountSuspended())
    if kind == "shutdown":
        return bot.send(Shutdown())
    assert reason is not None
    return bot.intent(Desired(kind), rid, reason)


def _stop(reason: IntentReason) -> _Act:
    return ("stop", reason)


def _run(reason: IntentReason = CMD) -> _Act:
    return ("run", reason)


DEL: _Act = ("delete", CMD)
ACC: _Act = ("account", None)
SHUT: _Act = ("shutdown", None)

_OVERLAP_ROWS: dict[str, _Row] = {
    "1-telegram-then-command": ((_stop(TG),), _stop(CMD), Reason.TELEGRAM, []),
    "1-command-then-telegram": ((_stop(CMD),), _stop(TG), Reason.COMMAND, []),
    "2-telegram-then-delete": ((_stop(TG),), DEL, Reason.COMMAND, []),
    "2-rule-then-delete": ((_stop(RULE),), DEL, Reason.COMMAND, []),
    "3-account-then-delete": ((ACC,), DEL, Reason.COMMAND, []),
    "4-telegram-then-start": ((_stop(TG),), _run(CMD), Reason.COMMAND, []),
    "4-telegram-then-resume": ((_stop(TG),), _run(APR), Reason.APPROVAL, []),
    "5-account-then-start": (
        (ACC,),
        _run(CMD),
        Reason.ACCOUNT_SUSPENDED,
        [("x", ACCOUNT_SUSPENDED)],
    ),
    "5-shutdown-then-start": (
        (SHUT,),
        _run(CMD),
        Reason.SHUTDOWN,
        [("x", SERVICE_UNAVAILABLE)],
    ),
    "6-telegram-then-account": ((_stop(TG),), ACC, Reason.TELEGRAM, []),
    "7-telegram-then-shutdown": ((_stop(TG),), SHUT, Reason.TELEGRAM, []),
    "7-waiting-start-then-shutdown": (
        (_stop(TG), _run(APR)),
        SHUT,
        Reason.APPROVAL,
        [("r", SERVICE_UNAVAILABLE)],
    ),
    "8-waiting-start-then-telegram": (
        (_stop(CMD), _run(CMD)),
        _stop(TG),
        Reason.TELEGRAM,
        [("r", BOT_STATE_CONFLICT)],
    ),
    "8-waiting-resume-then-rule": (
        (_stop(TG), _run(APR)),
        _stop(RULE),
        Reason.RULE_ENGINE,
        [("r", BOT_STATE_CONFLICT)],
    ),
    "9-waiting-resume-then-delete": (
        (_stop(TG), _run(APR)),
        DEL,
        Reason.COMMAND,
        [("r", BOT_NOT_FOUND)],
    ),
    "10-waiting-start-then-account": (
        (_stop(TG), _run(CMD)),
        ACC,
        Reason.ACCOUNT_SUSPENDED,
        [("r", ACCOUNT_SUSPENDED)],
    ),
    "11-shutdown-then-telegram": ((SHUT,), _stop(TG), Reason.TELEGRAM, []),
    "11-shutdown-then-delete": ((SHUT,), DEL, Reason.COMMAND, []),
    "11-shutdown-then-account": ((SHUT,), ACC, Reason.ACCOUNT_SUSPENDED, []),
    "12-delete-then-resume": (
        (DEL,),
        _run(APR),
        Reason.COMMAND,
        [("x", BOT_NOT_FOUND)],
    ),
    "12-delete-then-stop": ((DEL,), _stop(TG), Reason.COMMAND, [("x", BOT_NOT_FOUND)]),
    "12-delete-then-account": ((DEL,), ACC, Reason.COMMAND, []),
    "12-delete-then-shutdown": ((DEL,), SHUT, Reason.COMMAND, []),
    "12-delete-then-delete": ((DEL,), DEL, Reason.COMMAND, []),
}


def _stop_notes(log: list[Effect]) -> list[Effect]:
    return [f for f in log if isinstance(f, Notify) and f.kind is NotifyKind.STOPPED]


@pytest.mark.parametrize("row", list(_OVERLAP_ROWS))
def test_overlap_during_stop_sets_the_stop_notification_reason(row: str) -> None:
    """알림의 사유는 바라는 상태를 바꾼 요청의 것, 남은 단계는 처음 정지의 것이다."""
    first, later, expected, rejected = _OVERLAP_ROWS[row]
    bot = running()
    for index, act in enumerate(first):
        _act(bot, act, "sr"[index])
    assert bot.state.stage is Stage.STOPPING
    planned = (bot.state.step, *bot.state.remaining)
    log = [*_act(bot, later, "x"), *bot.finish()]

    assert _stop_notes(log) == [Notify(NotifyKind.STOPPED, expected)]
    entered = [
        f.step for f in log if isinstance(f, SetTimer) and isinstance(f.step, StopStep)
    ]
    assert (planned[0], *entered) == planned
    assert [(r.request_id, r.code) for r in replies(log) if not r.ok] == rejected


def test_sequential_telegram_stop_suppresses_only_its_own_stop() -> None:
    """텔레그램 정지가 끝난 뒤 시작하고 명령으로 정지하면 그 정지의 사유로 알린다."""
    bot = running()
    bot.intent(Desired.STOP, "s1", TG)
    first = bot.finish()
    bot.intent(Desired.RUN, "r")
    bot.intent(Desired.STOP, "s2", CMD)
    second = bot.finish()

    assert _stop_notes(first) == [Notify(NotifyKind.STOPPED, Reason.TELEGRAM)]
    assert _stop_notes(second) == [Notify(NotifyKind.STOPPED, Reason.COMMAND)]
