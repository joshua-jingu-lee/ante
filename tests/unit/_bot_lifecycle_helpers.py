"""봇 수명주기 전이 함수의 탐색 도구: 사건의 알파벳, 정규화, 불변식의 검사.

전수 탐색(``test_bot_lifecycle_exhaustive``)과 속성 테스트
(``property/test_bot_lifecycle_machine``)가 같은 검사를 쓴다.

정규화: 실행의 번호와 단계의 번호를 상태의 것이 0이 되도록 옮기고, 집계는 0과
1로 포화하고, 요청의 식별자는 ``"a"``·``"b"`` 로 다시 이름 붙인다. 알파벳은
「현재」와 「하나 전」의 번호만 내고, 새 식별자는 대기에 없는 가장 앞의 것 하나만
낸다. 단계의 끝이 싣는 집계는 ``TALLIES`` 의 셋이다(취소의 수는 판정에 쓰이지 않아
사례 테스트가 본다).

불변식(번호는 이슈의 계획의 것):
(1) 관문이 열린 실행은 많아야 하나 (2) 시작은 바라는 상태가 실행이고 종료·계좌
정지가 아닐 때만 (3) 삭제의 의도 뒤에는 시작이 없다 (4) 정지 표시는 정지의 마지막
단계의 끝에서만 (5) 가라앉음 — 그래프 검사 ``settle_violations`` (6) 종료 콜백은
실행마다 정확히 한 번 (7) 식별자가 있는 의도는 정확히 한 번 답을 받는다 (8) 같은
종류의 타이머가 둘 살아 있지 않고 떠나는 단계의 타이머는 지워져 있다 (9) 삭제로 가는
상태(``is_deleting``)는 되돌아가지 않고, 봇을 관리자의 목록에서 빼는 효과(삭제의 저장)는
그 상태로 든 걸음만 낸다(#3748) (10) 멈춘 삭제에 온 삭제의 의도는 언제나 그 삭제의
의도를 지금의 사유로 다시 저장한다(#3755).
덧붙여: 관문 닫기는 걸음의 맨 앞, 단계의 효과 바로 뒤에 번호가 하나 오른 기한,
정리의 집계는 단계의 끝마다 기대 집계(``expected_tally``)와 같고 답에 실린다,
실패·미완이 있으면 정리 실패의 알림(정지에서 삭제로 잇는 걸음은 내지 않는다),
저장의 사유에 종료·서버 재시작이 없고 저장과 상태가 같다.

알려진 한계(탐색의 범위): 새 정리를 시작할 때 집계를 비우는 것은 사례 테스트가 본다.
"""

from __future__ import annotations

import itertools
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from ante.bot.config import BotStatus
from ante.bot.lifecycle import (
    STEP_EFFECTS,
    CallOnStop,
    CancelRun,
    CancelTimer,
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
    Lifecycle,
    Notify,
    NotifyKind,
    Outcome,
    Policy,
    Reason,
    Reply,
    RestartCountReset,
    RestartDue,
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
    is_deleting,
    restore,
    step,
    stop_reason,
)
from ante.bot.lifecycle import AccountResumed as Resumed
from ante.bot.lifecycle import AccountSuspended as Suspended

IDS = ("a", "b")
ALL_STEPS: tuple[Step, ...] = (*StopStep, *DeleteStep)
TALLIES = (Tally(), Tally(failed=1), Tally(lookup_failed=1))
ENTRY_REASONS = (
    Reason.COMMAND,
    Reason.APPROVAL,
    Reason.TELEGRAM,
    Reason.RULE_ENGINE,
)
SAVED = (
    Saved(Desired.RUN, Reason.COMMAND, never_ran=False),
    Saved(Desired.STOP, Reason.COMMAND, never_ran=True),
    Saved(Desired.DELETE, Reason.COMMAND, never_ran=False),
)
BOOT_SAVED = (
    *SAVED,
    *(Saved(Desired.RUN, r, never_ran=False) for r in ENTRY_REASONS[1:]),
    *(
        Saved(Desired.STOP, r, never_ran=False)
        for r in (
            *ENTRY_REASONS,
            Reason.ACCOUNT_SUSPENDED,
            Reason.RESTART_EXHAUSTED,
            Reason.SERVER_RESTART,
        )
    ),
    *(
        Saved(Desired.DELETE, r, never_ran=never_ran)
        for r in ENTRY_REASONS
        for never_ran in (False, True)
        if (r, never_ran) != (Reason.COMMAND, False)
    ),
)
"""전수 탐색의 출발점: ``SAVED`` 와, 거기서 탐색과 기동이 낸 저장의 값(#3718).

양쪽으로 잠근다(전수 탐색): 낸 값은 모두 이 안에 있고, 저장 없는 봇의 출발점 하나
밖의 값은 모두 탐색이나 기동이 실제로 낸다."""
NULLARY: tuple[Event, ...] = (
    RestartDue(),
    RestartCountReset(),
    Suspended(),
    Resumed(),
    Shutdown(),
)
BUSY = (Stage.STOPPING, Stage.DELETING)
ROW_INTENT = (
    StopStep.END_RUN,
    StopStep.EXPIRE_STOPS,
    StopStep.CANCEL_ORDERS,
    StopStep.RECLAIM,
)
EXPECTED_STOP_PLAN: dict[Reason, tuple[StopStep, ...]] = {
    Reason.COMMAND: ROW_INTENT,
    Reason.APPROVAL: ROW_INTENT,
    Reason.TELEGRAM: ROW_INTENT,
    Reason.RULE_ENGINE: ROW_INTENT,
    Reason.ACCOUNT_SUSPENDED: (
        StopStep.END_RUN,
        StopStep.EXPIRE_STOPS,
        StopStep.RECLAIM,
    ),
    Reason.SHUTDOWN: (StopStep.END_RUN, StopStep.RECLAIM),
    Reason.RESTART_EXHAUSTED: (
        StopStep.EXPIRE_STOPS,
        StopStep.CANCEL_ORDERS,
        StopStep.RECLAIM,
    ),
}
EXPECTED_DELETE_PLAN = (
    DeleteStep.EXPIRE_STOPS,
    DeleteStep.CANCEL_ORDERS,
    DeleteStep.DETACH,
    DeleteStep.SAVE,
)


def expected_boot(live: Lifecycle) -> tuple[Stage, BotStatus, Reason | None]:
    """기동의 표(#3718): 살아 있는 상태에서 다시 뜬 뒤의 (단계, 표시, 멈춘 사유).

    삭제면 삭제 중이고 사유 없음, 돈 적이 없으면 생성됨이고 사유 없음, 실행이면
    정지됨과 서버 재시작, 정지면 정지됨과 살아 있는 사유. 모델의 복원을 쓰지 않는다.
    """
    shown = BotStatus.CREATED if live.never_ran else BotStatus.STOPPED
    if live.desired is Desired.DELETE:
        return Stage.DELETING, shown, None
    if live.never_ran:
        return Stage.IDLE, shown, None
    if live.desired is Desired.RUN:
        return Stage.IDLE, shown, Reason.SERVER_RESTART
    return Stage.IDLE, shown, live.reason


def booted(saved: Saved) -> tuple[tuple[Stage, BotStatus, Reason | None], bool]:
    """저장의 값을 복원한 (단계, 표시, 멈춘 사유)와 실행을 시작하는 효과가 있는가."""
    state, effects = restore(saved)
    started = any(isinstance(f, StartRun) for f in effects)
    return (state.stage, state.shown, stop_reason(state)), started


def fresh_ids(state: Lifecycle) -> list[str | None]:
    """식별자 없음과, 풀에서 대기에 없는 가장 앞의 식별자."""
    used = {rid for _, rid in state.waiters}
    free = [rid for rid in IDS if rid not in used]
    return [None, *free[:1]]


def alphabet(state: Lifecycle) -> list[Event]:
    """상태에서 낼 사건들. 지금의 단계가 아닌 단계의 끝은 대표 하나만 낸다."""
    events: list[Event] = [
        Intent(desired, reason, rid)
        for desired in Desired
        for reason in IntentReason
        for rid in fresh_ids(state)
    ]
    for run in (state.run, state.run - 1):
        events.extend(RunEnded(run, kind) for kind in RunEnd)
    for s, entry in itertools.product(ALL_STEPS, (state.entry, state.entry - 1)):
        current = state.stage in BUSY and state.step is s and state.entry == entry
        if current:
            events.extend(
                StepEnded(s, entry, outcome, tally)
                for outcome in Outcome
                for tally in TALLIES
            )
        else:
            events.append(StepEnded(s, entry, Outcome.OK, Tally()))
        events.append(Deadline(s, entry))
    events.extend(NULLARY)
    return events


def internal_events(state: Lifecycle) -> list[Event]:
    """가라앉음의 그래프의 안의 사건(지금의 번호만, 재시작 횟수의 리셋은 뺀다)."""
    events: list[Event] = [RunEnded(state.run, kind) for kind in RunEnd]
    if state.step is not None:
        events.extend(
            StepEnded(state.step, state.entry, outcome, tally)
            for outcome in Outcome
            for tally in TALLIES
        )
        events.append(Deadline(state.step, state.entry))
    events.append(RestartDue())
    return events


def saturate(tally: Tally) -> Tally:
    return Tally(
        cancelled=min(tally.cancelled, 1),
        failed=min(tally.failed, 1),
        lookup_failed=min(tally.lookup_failed, 1),
        incomplete=min(tally.incomplete, 1),
        steps_failed=min(tally.steps_failed, 1),
    )


@dataclass(frozen=True)
class Shift:
    """정규화의 사상: 번호를 옮기고 식별자를 바꾸고 집계를 포화한다."""

    run: int
    entry: int
    ids: dict[str, str]

    def rid(self, rid: str | None) -> str | None:
        return None if rid is None else self.ids.get(rid, rid)

    def state(self, s: Lifecycle) -> Lifecycle:
        waiters = frozenset((d, self.ids.get(r, r)) for d, r in s.waiters)
        return replace(
            s,
            run=s.run - self.run,
            entry=s.entry - self.entry,
            tally=saturate(s.tally),
            waiters=waiters,
        )

    def event(self, e: Event) -> Event:
        match e:
            case Intent():
                return replace(e, request_id=self.rid(e.request_id))
            case RunEnded():
                return replace(e, run=e.run - self.run)
            case StepEnded():
                return replace(e, entry=e.entry - self.entry, tally=saturate(e.tally))
            case Deadline():
                return replace(e, entry=e.entry - self.entry)
        return e

    def effect(self, f: Effect) -> Effect:
        match f:
            case CloseGate() | StartRun() | CancelRun() | CallOnStop():
                return replace(f, run=f.run - self.run)
            case SetTimer() if f.entry is not None:
                return replace(f, entry=f.entry - self.entry)
            case Reply():
                tally = None if f.tally is None else saturate(f.tally)
                return replace(
                    f, request_id=self.ids.get(f.request_id, f.request_id), tally=tally
                )
        return f


def canonical_ids(state: Lifecycle) -> dict[str, str]:
    """대기의 식별자를 ``IDS`` 로 다시 이름 붙이는 사상(가장 작은 꼴을 고른다)."""
    used = sorted({r for _, r in state.waiters})
    best: tuple[tuple[str, str], ...] | None = None
    chosen: dict[str, str] = {}
    for names in itertools.permutations(IDS, len(used)):
        mapping = dict(zip(used, names, strict=True))
        form = tuple(sorted((d.value, mapping[r]) for d, r in state.waiters))
        if best is None or form < best:
            best, chosen = form, mapping
    return chosen


def shift_for(state: Lifecycle, event: Event | None = None) -> Shift:
    """상태를 정규화하는 사상. 사건이 새 식별자를 실으면 남은 이름을 준다."""
    ids = canonical_ids(state)
    if isinstance(event, Intent) and event.request_id is not None:
        if event.request_id not in ids:
            free = [n for n in IDS if n not in ids.values()]
            ids = {**ids, event.request_id: free[0]}
    return Shift(state.run, state.entry, ids)


def normalize(state: Lifecycle) -> Lifecycle:
    return shift_for(state).state(state)


def expected_tally(state: Lifecycle, event: Event) -> Tally:
    """앞 집계와 사건으로 만든 기대 집계(구현이 아니라 스펙의 문장에서 적는다).

    문장은 bot 03 「정지 때의 미체결 주문」의 것이다: (가) 「기한을 넘긴 단계는
    미완으로 세고」 (나) 「단계가 예외로 끝나면 실패로 세고」 (다) 「실행 중이거나
    정지 중인 봇의 삭제는 정지와 삭제의 정리를 한 정리로 센다. 주문의 끝의 상태는
    마지막으로 열린 주문의 조회에 성공한 취소 단계가 정한다」 (라) 「취소한 주문 수와
    단계의 실패와 미완은 더하고, 취소 실패·조회 실패·건너뜀은 조회에 성공한 삭제의 취소
    단계의 값으로 둔다」 (마) 「삭제의 취소 단계가 조회에 실패했거나 예외로 끝나면 취소
    실패와 건너뜀은 앞의 값을 두고, 조회 실패는 더하지 않는다 — 앞이나 그 단계에 조회
    실패가 있으면 한 건」 (바) 「그 단계가 기한을 넘기면 미완만 더한다」.
    """
    before = state.tally
    if isinstance(event, Deadline):
        # (가)·(바): 기한은 어느 단계든 미완 하나만 더한다.
        return replace(before, incomplete=before.incomplete + 1)
    if not isinstance(event, StepEnded):
        return before
    got = event.tally
    if event.step is not DeleteStep.CANCEL_ORDERS:
        # 삭제의 취소 단계 밖: 집계는 단계의 끝마다 쌓인다.
        failed = before.failed + got.failed
        lookup = before.lookup_failed + got.lookup_failed
        skipped = before.skipped + got.skipped
        counted = got.failed + got.lookup_failed + got.incomplete
    elif event.outcome is not Outcome.FAILED and got.lookup_failed == 0:
        # (다)·(라): 조회에 성공한 삭제의 취소 단계가 주문의 끝의 상태를 정한다.
        failed, lookup, skipped = got.failed, 0, got.skipped
        counted = got.failed + got.incomplete
    else:
        # (마): 앞의 값을 두고, 조회 실패는 앞이나 그 단계에 있으면 한 건.
        failed, skipped = before.failed, before.skipped
        lookup = int(before.lookup_failed > 0 or got.lookup_failed > 0)
        # (나)·(마): 「취소 실패와 건너뜀은 앞의 값을 두고」 그 끝의 취소 실패는
        # 세지 않으므로, 「단계가 예외로 끝나면 실패로 세고」에 따라 단계의 실패
        # 하나가 남는다.
        counted = got.lookup_failed + got.incomplete
    # (나): 성공이 아닌 단계의 끝은, 그 끝이 센 실패가 없으면 단계의 실패 하나다.
    step_failed = int(event.outcome is not Outcome.OK and counted == 0)
    # (라): 취소한 주문 수와 단계의 실패와 미완은 더한다.
    return Tally(
        cancelled=before.cancelled + got.cancelled,
        failed=failed,
        lookup_failed=lookup,
        incomplete=before.incomplete + got.incomplete,
        skipped=skipped,
        steps_failed=before.steps_failed + step_failed,
    )


def _alive_runs(s: Lifecycle) -> set[int]:
    return {s.run} if s.stage is Stage.RUNNING else set()


def _live_runs(s: Lifecycle) -> set[int]:
    live = s.stage is Stage.RUNNING or (
        s.stage is Stage.STOPPING and s.step is StopStep.END_RUN
    )
    return {s.run} if live else set()


def _allowed_timers(s: Lifecycle) -> set[TimerKind]:
    if s.stage is Stage.RUNNING:
        return {TimerKind.RESET}
    if s.stage is Stage.RESTART_WAIT:
        return {TimerKind.RESTART}
    if s.stage in BUSY:
        return {TimerKind.DEADLINE}
    return set()


def _fired(s: Lifecycle, e: Event) -> TimerKind | None:
    if isinstance(e, RestartDue) and s.stage is Stage.RESTART_WAIT:
        return TimerKind.RESTART
    if isinstance(e, RestartCountReset) and s.stage is Stage.RUNNING:
        return TimerKind.RESET
    if isinstance(e, Deadline) and s.stage in BUSY and s.step is e.step:
        return TimerKind.DEADLINE if s.entry == e.entry else None
    return None


def expected_step_effects(s: Lifecycle) -> list[Effect]:
    """``s`` 가 막 들어간 단계의 효과(``STEP_EFFECTS`` 를 지금의 상태로 채운 것)."""
    assert s.step is not None
    made: list[Effect] = []
    for kind in STEP_EFFECTS[s.step]:
        if kind in (CloseGate, CancelRun):
            made.append(kind(s.run))  # type: ignore[call-arg]
        elif kind is ExpireStops:
            made.append(ExpireStops(s.reason))
        else:
            made.append(kind())  # type: ignore[call-arg]
    return made


def step_violations(
    s: Lifecycle, e: Event, s2: Lifecycle, effects: tuple[Effect, ...]
) -> list[tuple[str, str]]:
    """한 걸음의 불변식(1·2·3·4·6·7·8·9·10)과 효과 순서의 위반. (이름, 설명)의 목록.

    효과 순서: 관문 닫기는 맨 앞이고, 바라는 상태의 저장이 있으면 답은 모두 그 뒤에
    오고 그 뒤에는 답만 온다(#3718).
    """
    bad: list[tuple[str, str]] = []

    def check(ok: bool, name: str, what: str | Callable[[], str]) -> None:
        if not ok:
            bad.append((name, what if isinstance(what, str) else what()))

    gates = _alive_runs(s)
    live = _live_runs(s)
    for f in effects:
        if isinstance(f, StartRun):
            check(not gates, "1-gate", lambda: f"열린 실행이 있는데 {f}")
            gates.add(f.run)
            live.add(f.run)
        elif isinstance(f, CloseGate):
            check(f.run in gates, "1-gate", lambda: f"열리지 않은 실행의 {f}")
            gates.discard(f.run)
        elif isinstance(f, CallOnStop):
            check(f.run in live, "6-callback", lambda: f"살아 있지 않은 실행의 {f}")
            live.discard(f.run)
    check(
        gates == _alive_runs(s2), "1-gate", lambda: f"관문 {gates} != {_alive_runs(s2)}"
    )
    check(
        live == _live_runs(s2), "6-callback", lambda: f"콜백 {live} != {_live_runs(s2)}"
    )

    starts = [f for f in effects if isinstance(f, StartRun)]
    if starts:
        check(
            s2.desired is Desired.RUN
            and not s2.shutting_down
            and not s2.account_suspended,
            "2-start",
            lambda: (
                f"시작의 조건이 아니다: {s2.desired} {s2.shutting_down} "
                f"{s2.account_suspended}"
            ),
        )
    if s.desired is Desired.DELETE:
        check(
            s2.desired is Desired.DELETE,
            "3-delete",
            lambda: f"삭제가 되돌려짐 {s2.desired}",
        )
        check(not starts, "3-delete", "삭제의 의도 뒤의 시작")
    if s.stage is Stage.DELETED:
        check(s2.stage is Stage.DELETED, "3-delete", lambda: f"삭제됨에서 {s2.stage}")
    if is_deleting(s) or any(isinstance(f, SaveDeleted) for f in effects):
        check(is_deleting(s2), "9-list", lambda: f"삭제로 가지 않는 {s2.stage}")

    if s.stage is Stage.DELETE_STALLED and isinstance(e, Intent):
        want_saves = (
            [SaveDesired(Desired.DELETE, s.reason)]
            if e.desired is Desired.DELETE
            else []
        )
        saved = [f for f in effects if isinstance(f, SaveDesired)]
        check(
            saved == want_saves,
            "10-resave",
            lambda: f"멈춘 삭제의 저장 {saved} != {want_saves}",
        )

    shown = s.shown
    for f in effects:
        if isinstance(f, ShowStatus):
            check(
                f.before == shown,
                "4-shown",
                lambda: f"표시의 앞이 {shown}이 아니다: {f}",
            )
            shown = f.after
            if f.after is BotStatus.STOPPED:
                check(
                    s.stage is Stage.STOPPING
                    and not s.remaining
                    and s2.stage is not Stage.STOPPING,
                    "4-shown",
                    "정지의 마지막 단계의 끝이 아닌데 정지 표시",
                )
    check(shown == s2.shown, "4-shown", lambda: f"표시 {shown} != {s2.shown}")

    replies = [f for f in effects if isinstance(f, Reply)]
    replied = [f.request_id for f in replies]
    check(len(replied) == len(set(replied)), "7-reply", lambda: f"답이 둘: {replied}")
    own = e.request_id if isinstance(e, Intent) else None
    waiting = {r for _, r in s.waiters}
    for rid in replied:
        check(
            rid in waiting or rid == own, "7-reply", lambda: f"기다리지 않는 {rid}에 답"
        )
    for w in s.waiters:
        check((w[1] in replied) != (w in s2.waiters), "7-reply", lambda: f"대기자 {w}")
    new = s2.waiters - s.waiters
    check(
        all(own is not None and w == (e.desired, own) for w in new)  # type: ignore[union-attr]
        and len(new) <= 1,
        "7-reply",
        lambda: f"대기에 오른 것 {new}",
    )
    if own is not None:
        joined = any(r == own for _, r in new)
        check(
            (own in replied) != joined, "7-reply", lambda: f"의도 {own}의 답 또는 대기"
        )

    alive = _allowed_timers(s)
    fired = _fired(s, e)
    if fired is not None:
        alive.discard(fired)
    for f in effects:
        if isinstance(f, SetTimer):
            check(
                f.kind is TimerKind.DEADLINE or f.kind not in alive,
                "8-timer",
                lambda: f"살아 있는 {f.kind}를 다시 건다",
            )
            alive.add(f.kind)
        elif isinstance(f, CancelTimer):
            alive.discard(f.kind)
    check(
        alive <= _allowed_timers(s2),
        "8-timer",
        lambda: f"남은 타이머 {alive} ({s2.stage})",
    )
    if s2.stage is Stage.RESTART_WAIT:
        check(TimerKind.RESTART in alive, "8-timer", "재시작 대기에 타이머가 없다")
    if s2.stage in BUSY:
        check(TimerKind.DEADLINE in alive, "8-timer", "정리의 단계에 기한이 없다")
    if s2.stage is Stage.RUNNING and s.stage is not Stage.RUNNING:
        check(TimerKind.RESET in alive, "8-timer", "실행에 들어가며 리셋 타이머가 없다")

    gates_closed = [i for i, f in enumerate(effects) if isinstance(f, CloseGate)]
    if gates_closed:
        check(
            gates_closed == [0],
            "order-gate",
            lambda: f"관문 닫기의 자리 {gates_closed}",
        )
    saves = [i for i, f in enumerate(effects) if isinstance(f, SaveDesired)]
    if saves:
        after_save = effects[saves[0] + 1 :]
        check(
            all(isinstance(f, Reply) for f in after_save),
            "order-save",
            lambda: f"저장 뒤에 답 밖의 효과 {after_save}",
        )
        before_save = effects[: saves[0]]
        check(
            not any(isinstance(f, Reply) for f in before_save),
            "order-save",
            lambda: f"저장 앞에 답 {before_save}",
        )
    deadlines = [
        i
        for i, f in enumerate(effects)
        if isinstance(f, SetTimer) and f.kind is TimerKind.DEADLINE
    ]
    if s2.entry != s.entry:
        check(
            s2.entry == s.entry + 1,
            "order-entry",
            lambda: f"번호 {s.entry}->{s2.entry}",
        )
        check(len(deadlines) == 1, "order-entry", lambda: f"기한이 {len(deadlines)}개")
        if len(deadlines) == 1 and s2.step is not None:
            i = deadlines[0]
            want = expected_step_effects(s2)
            got = list(effects[i - len(want) : i])
            check(got == want, "order-entry", lambda: f"단계의 효과 {got} != {want}")
            check(
                effects[i] == SetTimer(TimerKind.DEADLINE, s2.step, s2.entry),
                "order-entry",
                lambda: f"기한 {effects[i]}",
            )
    else:
        check(not deadlines, "order-entry", "단계에 들어가지 않는데 기한")

    total = expected_tally(s, e)
    if s.stage in BUSY and isinstance(e, (StepEnded, Deadline, RunEnded)):
        same = s2.stage is s.stage or (
            s.stage is Stage.STOPPING and s2.stage is Stage.DELETING
        )
        if same and s2.entry == s.entry + 1:
            check(s2.tally == total, "tally", lambda: f"집계 {s2.tally} != {total}")
        for f in replies:
            if f.tally is None:
                continue
            check(f.tally == total, "tally", lambda: f"답의 집계 {f.tally} != {total}")
    if CancelTimer(TimerKind.DEADLINE) in effects:
        notified = Notify(NotifyKind.CLEANUP_FAILED) in effects
        if s.stage is Stage.STOPPING and s2.stage is Stage.DELETING:
            check(
                not notified, "notify-cleanup", "정지에서 삭제로 잇는데 정리 실패 알림"
            )
        elif s.stage is Stage.DELETE_STALLED:
            check(not notified, "notify-cleanup", "멈춤 때 낸 정리 실패 알림을 다시 냄")
        elif total.has_failure:
            check(
                notified, "notify-cleanup", "실패·미완이 있는데 정리 실패 알림이 없다"
            )
        elif s2.stage is not Stage.DELETE_STALLED:
            check(not notified, "notify-cleanup", "실패가 없는데 정리 실패 알림")
    for f in effects:
        if isinstance(f, SaveDesired):
            check(
                f.reason not in (Reason.SHUTDOWN, Reason.SERVER_RESTART),
                "save-reason",
                lambda: f"저장하지 않는 사유 {f}",
            )
            check(
                (s2.desired, s2.reason) == (f.desired, f.reason),
                "save-reason",
                lambda: f"저장 {f} != 상태 {s2.desired} {s2.reason}",
            )
    closes = [f for f in effects if isinstance(f, CloseSignalChannel)]
    check(len(closes) <= 1, "channel", lambda: f"채널 닫기가 둘: {closes}")
    if _live_runs(s):
        before = s.desired is Desired.DELETE
        if _live_runs(s2):
            after = s2.desired is Desired.DELETE
            check(before + len(closes) == after, "channel", lambda: f"실행 중 {closes}")
        else:
            check(
                before + len(closes) == 1,
                "channel",
                lambda: f"끝난 실행의 채널 닫기 {before} {closes}",
            )

    entered = s2.stage in BUSY and s2.entry != s.entry and s2.step is not None
    if entered:
        assert s2.step is not None
        fresh = s2.stage is not s.stage or s.stage not in BUSY
        if fresh:
            if s2.stage is Stage.DELETING:
                want: tuple[Step, ...] = EXPECTED_DELETE_PLAN
            else:
                want = EXPECTED_STOP_PLAN[s2.reason]
                if s.stage is not Stage.RUNNING or isinstance(e, RunEnded):
                    want = tuple(x for x in want if x is not StopStep.END_RUN)
            got_plan = (s2.step, *s2.remaining)
            check(got_plan == want, "plan", lambda: f"계획 {got_plan} != {want}")
        else:
            check(
                bool(s.remaining)
                and s2.step is s.remaining[0]
                and s2.remaining == s.remaining[1:],
                "plan",
                lambda: f"단계를 건너뜀 {s.step}{s.remaining} -> {s2.step}",
            )
    leaving = s.stage in BUSY and (
        s2.stage not in BUSY
        or (s.stage is Stage.STOPPING and s2.stage is Stage.DELETING)
    )
    if leaving:
        check(not s.remaining, "plan", lambda: f"남은 단계 {s.remaining}를 두고 끝남")
    return bad


def _late_halting_ok(s: Lifecycle, e: Event) -> bool:
    """멈춘 삭제에 온 그 멈춤 단계의 같은 번호의 성공(#3683: 삭제됨으로 간다)."""
    return (
        isinstance(e, StepEnded)
        and s.stage is Stage.DELETE_STALLED
        and e.step is s.step
        and e.entry == s.entry
        and e.outcome is Outcome.OK
    )


def ignored_category(s: Lifecycle, e: Event) -> str | None:
    """무시 칸(그대로·효과 없음)의 범주. 무시 칸이 아니면 None."""
    if s.stage is Stage.DELETED:
        if isinstance(e, Intent):
            return "id-less-answer" if e.request_id is None else None
        return "deleted-non-intent"
    if isinstance(e, RunEnded):
        if e.run == s.run and s.stage is Stage.RUNNING:
            return None
        if e.run == s.run and s.stage is Stage.STOPPING:
            return None if s.step is StopStep.END_RUN else "stopping-after-end-run"
        return "stale-run"
    if isinstance(e, (StepEnded, Deadline)):
        if _late_halting_ok(s, e):
            return None
        if s.stage not in BUSY:
            return "step-outside-cleanup"
        if s.step is not e.step or s.entry != e.entry:
            return "step-not-current"
        if isinstance(e, StepEnded) and e.step is StopStep.END_RUN:
            return "step-ended-end-run"
        return None
    if isinstance(e, RestartDue):
        return None if s.stage is Stage.RESTART_WAIT else "restart-due-outside-wait"
    if isinstance(e, RestartCountReset):
        if s.stage is not Stage.RUNNING:
            return "count-reset-outside-running"
        return "count-reset-already-zero" if s.attempts == 0 else None
    if isinstance(e, Suspended):
        flag_only = s.stage in (Stage.DELETING, Stage.DELETE_STALLED) or (
            s.stage is Stage.STOPPING and s.desired is Desired.DELETE
        )
        return "flag-already" if flag_only and s.account_suspended else None
    if isinstance(e, Resumed):
        return None if s.account_suspended else "flag-already"
    if isinstance(e, Shutdown):
        run_waiters = any(d is Desired.RUN for d, _ in s.waiters)
        flag_only = s.stage in (Stage.IDLE, Stage.DELETING, Stage.DELETE_STALLED) or (
            s.stage is Stage.STOPPING and not run_waiters
        )
        return "flag-already" if flag_only and s.shutting_down else None
    assert isinstance(e, Intent)
    if e.request_id is not None:
        return None
    deleting = s.stage in (Stage.DELETING, Stage.DELETE_STALLED) or (
        s.stage is Stage.STOPPING and s.desired is Desired.DELETE
    )
    answer_only = (
        (deleting and e.desired is not Desired.DELETE)
        or (
            e.desired is Desired.RUN
            and (s.shutting_down or s.account_suspended)
            and s.stage is not Stage.DELETE_STALLED
        )
        or (e.desired is Desired.RUN and s.stage is Stage.RUNNING)
        or (e.desired is Desired.STOP and s.stage is Stage.IDLE)
        or (
            e.desired is Desired.STOP
            and s.stage is Stage.STOPPING
            and s.desired is Desired.STOP
        )
        or (
            e.desired is Desired.DELETE
            and deleting
            and s.stage is not Stage.DELETE_STALLED
        )
    )
    return "id-less-answer" if answer_only else None


IGNORED_CATEGORIES = frozenset(
    {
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
)


def is_terminal(s: Lifecycle) -> bool:
    """가라앉음의 끝점: 정지를 바라는 쉼, 종료 중의 쉼, 삭제됨, 삭제의 멈춤."""
    if s.stage is Stage.IDLE:
        return s.desired is Desired.STOP or s.shutting_down
    return s.stage in (Stage.DELETED, Stage.DELETE_STALLED)


@dataclass
class Exploration:
    """탐색의 결과: 도달 상태, 위반, 무시 칸의 범주, 표시의 쌍, 가라앉음의 그래프."""

    policy: Policy
    parents: dict[Lifecycle, tuple[Lifecycle | None, Event | None]] = field(
        default_factory=dict
    )
    violations: dict[str, list[str]] = field(default_factory=dict)
    categories: set[str] = field(default_factory=set)
    shown_pairs: set[tuple[BotStatus, BotStatus]] = field(default_factory=set)
    internal: dict[Lifecycle, set[Lifecycle]] = field(default_factory=dict)
    run_only: set[Lifecycle] = field(default_factory=set)
    transitions: int = 0

    def add(self, name: str, what: Callable[[], str]) -> None:
        """위반을 적는다. 이름마다 처음 셋만 설명을 만든다."""
        found = self.violations.setdefault(name, [])
        if len(found) < 3:
            found.append(what())

    def path(self, s: Lifecycle) -> list[Event]:
        events: list[Event] = []
        node: Lifecycle | None = s
        while node is not None:
            parent, event = self.parents[node]
            if event is not None:
                events.append(event)
            node = parent
        return events[::-1]


def explore(
    policy: Policy,
    normalized: bool = True,
    depth: int | None = None,
    on_step: Callable[[Lifecycle, Event, Lifecycle, tuple[Effect, ...]], None]
    | None = None,
    starts: tuple[Saved, ...] = BOOT_SAVED,
) -> Exploration:
    """``restore`` 의 출발점(``starts``)에서 너비 우선으로 모든 (상태, 사건)을 돈다."""
    out = Exploration(policy)
    norm: Callable[[Lifecycle], Lifecycle] = normalize if normalized else (lambda s: s)
    queue: deque[tuple[Lifecycle, int]] = deque()
    for saved in starts:
        start, _ = restore(saved)
        start = norm(start)
        if start not in out.parents:
            out.parents[start] = (None, None)
            queue.append((start, 0))
    while queue:
        s, d = queue.popleft()
        for e in alphabet(s):
            try:
                s2, effects = step(s, e, policy)
            except Exception as exc:  # noqa: BLE001
                message = f"{s} {e}: {exc!r}"
                out.add("total", lambda: message)
                continue
            out.transitions += 1
            category = ignored_category(s, e)
            still = not effects and s2 == s
            if still != (category is not None):
                out.add(
                    "ignored",
                    lambda: f"{category} {e} 순서 {out.path(s) + [e]} {effects}",
                )
            if category is not None:
                out.categories.add(category)
            if on_step is not None:
                on_step(s, e, s2, effects)
            if still and not (isinstance(e, Intent) and e.request_id is not None):
                continue
            for name, what in step_violations(s, e, s2, effects):
                out.add(name, lambda: f"{what} / 순서 {out.path(s) + [e]}")
            for f in effects:
                if isinstance(f, ShowStatus):
                    out.shown_pairs.add((f.before, f.after))
            n2 = norm(s2)
            if n2 not in out.parents and (depth is None or d + 1 <= depth):
                out.parents[n2] = (s, e)
                queue.append((n2, d + 1))
        record_internal(out, s, norm)
    return out


def record_internal(
    out: Exploration, s: Lifecycle, norm: Callable[[Lifecycle], Lifecycle]
) -> None:
    moved: set[Lifecycle] = set()
    only_run = True
    for e in internal_events(s):
        s2, effects = step(s, e, out.policy)
        if s2 == s and not effects:
            continue
        moved.add(norm(s2))
        only_run = only_run and isinstance(e, RunEnded)
    out.internal[s] = moved
    if moved and only_run:
        out.run_only.add(s)


def settle_violations(out: Exploration, limit: int | None = 20) -> list[str]:
    """(5) 안의 사건의 그래프: 순환 없음, 최장 경로 ``limit`` 이하, 끝점의 꼴."""
    bad: list[str] = []
    for s, moved in out.internal.items():
        if not moved and not is_terminal(s):
            bad.append(f"끝점이 아닌 곳에서 멈춤 {s} / 순서 {out.path(s)}")
        if not moved and s.waiters:
            bad.append(f"끝점에 대기자 {s.waiters} / 순서 {out.path(s)}")
        if s in out.run_only and not (
            s.stage is Stage.RUNNING and s.desired is Desired.RUN
        ):
            bad.append(f"실행의 끝만 남은 곳이 실행 중이 아니다 {s}")
    longest: dict[Lifecycle, int] = {}
    on_path: set[Lifecycle] = set()
    for root in out.internal:
        if root in longest:
            continue
        stack: list[tuple[Lifecycle, Iterable[Lifecycle]]] = [
            (root, iter(out.internal[root]))
        ]
        on_path.add(root)
        while stack:
            node, children = stack[-1]
            child = next(iter(children), None)
            if child is None:
                stack.pop()
                on_path.discard(node)
                longest[node] = 1 + max(
                    (longest.get(c, 0) for c in out.internal[node]), default=-1
                )
                continue
            if child in on_path:
                bad.append(f"순환 {child} / 순서 {out.path(child)}")
                return bad
            if child in longest or child not in out.internal:
                continue
            on_path.add(child)
            stack.append((child, iter(out.internal[child])))
    if limit is not None:
        worst = max(longest.values(), default=0)
        if worst > limit:
            bad.append(f"최장 경로 {worst} > {limit}")
    return bad
