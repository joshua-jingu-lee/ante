"""봇 수명주기의 순수 전이 함수: (상태, 사건)에서 (새 상태, 효과들).

시간을 읽지 않고 효과를 실행하지 않는다. 효과는 자료이고 실행은 감독자의 몫이다."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import assert_never

from ante.bot.config import BotStatus

BOT_NOT_FOUND = "BOT_NOT_FOUND"
BOT_STATE_CONFLICT = "BOT_STATE_CONFLICT"
ACCOUNT_SUSPENDED = "ACCOUNT_SUSPENDED"
SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"


class Desired(Enum):
    """바라는 상태."""

    RUN = "run"
    STOP = "stop"
    DELETE = "delete"


class IntentReason(Enum):
    """바깥의 의도가 싣는 사유(입구)."""

    COMMAND = "command"
    APPROVAL = "approval"
    TELEGRAM = "telegram"
    RULE_ENGINE = "rule_engine"


class Reason(Enum):
    """상태와 저장이 싣는 사유. 입구 넷과 안에서 생기는 넷이다."""

    COMMAND = "command"
    APPROVAL = "approval"
    TELEGRAM = "telegram"
    RULE_ENGINE = "rule_engine"
    ACCOUNT_SUSPENDED = "account_suspended"
    RESTART_EXHAUSTED = "restart_exhausted"
    SERVER_RESTART = "server_restart"
    SHUTDOWN = "shutdown"


class StopStep(Enum):
    """정지의 단계."""

    END_RUN = "end_run"
    DROP_ACTIONS = "drop_actions"
    CANCEL_ORDERS = "cancel_orders"
    RECLAIM = "reclaim"


class DeleteStep(Enum):
    """삭제의 단계."""

    DROP_ACTIONS = "drop_actions"
    CANCEL_ORDERS = "cancel_orders"
    DETACH = "detach"
    SAVE = "save"


type Step = StopStep | DeleteStep


class Stage(Enum):
    """실제 단계."""

    IDLE = "idle"
    RUNNING = "running"
    STOPPING = "stopping"
    RESTART_WAIT = "restart_wait"
    DELETING = "deleting"
    DELETE_STALLED = "delete_stalled"
    DELETED = "deleted"


class Leftover(Enum):
    """멈춘 봇의 열린 주문 가운데 다시 취소할 것."""

    NONE = "none"
    BEFORE_STOP = "before_stop"
    ALL = "all"


class RunEnd(Enum):
    """실행이 끝난 종류."""

    CANCELLED = "cancelled"
    EXCEPTION = "exception"
    TIMEOUT_LIMIT = "timeout_limit"
    SIGNAL_LIMIT = "signal_limit"


class Outcome(Enum):
    """단계의 결과."""

    OK = "ok"
    FAILED = "failed"
    PARTIAL = "partial"


class TimerKind(Enum):
    """타이머의 종류. 같은 종류의 설정은 앞의 것을 대신한다."""

    RESET = "reset"
    RESTART = "restart"
    DEADLINE = "deadline"


class PublishKind(Enum):
    """발행하는 이벤트의 종류."""

    STARTED = "started"
    STOPPED = "stopped"
    ERROR = "error"
    EXHAUSTED = "exhausted"


class NotifyKind(Enum):
    """알림의 종류."""

    STARTED = "started"
    STOPPED = "stopped"
    ERROR = "error"
    EXHAUSTED = "exhausted"
    CLEANUP_FAILED = "cleanup_failed"


class ChannelClose(Enum):
    """시그널 채널을 닫는 사유."""

    DELETED = "deleted"
    BOT_STOPPED = "bot_stopped"


@dataclass(frozen=True, slots=True)
class Tally:
    """정리의 결과의 집계."""

    cancelled: int = 0
    failed: int = 0
    lookup_failed: int = 0
    incomplete: int = 0
    skipped: int = 0
    steps_failed: int = 0
    awaiting_confirmation: int = 0

    def __add__(self, other: Tally) -> Tally:
        return Tally(
            self.cancelled + other.cancelled,
            self.failed + other.failed,
            self.lookup_failed + other.lookup_failed,
            self.incomplete + other.incomplete,
            self.skipped + other.skipped,
            self.steps_failed + other.steps_failed,
            self.awaiting_confirmation + other.awaiting_confirmation,
        )

    @property
    def has_failure(self) -> bool:
        """취소 실패, 단계의 실패, 조회 실패, 미완 가운데 하나라도 있으면 참."""
        failures = (self.failed, self.steps_failed, self.lookup_failed, self.incomplete)
        return any(n > 0 for n in failures)


@dataclass(frozen=True, slots=True)
class Policy:
    """재시작의 정책."""

    max_restart_attempts: int
    auto_restart: bool


@dataclass(frozen=True, slots=True)
class Lifecycle:
    """봇 하나의 수명주기 상태."""

    desired: Desired
    reason: Reason
    stage: Stage
    step: Step | None
    remaining: tuple[Step, ...]
    "지금의 단계 뒤에 남은 단계들."
    run: int
    "마지막으로 시작한 실행의 번호."
    entry: int
    "마지막으로 들어간 단계의 번호."
    never_ran: bool
    shown: BotStatus
    attempts: int
    has_error: bool
    tally: Tally
    waiters: frozenset[tuple[Desired, str]]
    "답을 기다리는 (바라는 상태, 요청의 식별자)."
    account_suspended: bool
    shutting_down: bool


@dataclass(frozen=True, slots=True)
class Saved:
    """DB에 저장된 바라는 상태. 삭제면 다시 들어갈 단계를 싣는다."""

    desired: Desired
    reason: Reason
    never_ran: bool
    delete_from: DeleteStep = DeleteStep.DROP_ACTIONS


@dataclass(frozen=True, slots=True)
class Intent:
    """바깥의 의도. 식별자가 없으면 답을 기다리지 않는다."""

    desired: Desired
    reason: IntentReason
    request_id: str | None


@dataclass(frozen=True, slots=True)
class RunEnded:
    """실행의 끝."""

    run: int
    kind: RunEnd


@dataclass(frozen=True, slots=True)
class StepEnded:
    """정리의 단계의 끝. 그 단계에 들어간 번호를 싣는다."""

    step: Step
    entry: int
    outcome: Outcome
    tally: Tally


@dataclass(frozen=True, slots=True)
class Deadline:
    """정리의 단계의 기한. 그 단계에 들어간 번호를 싣는다."""

    step: Step
    entry: int


@dataclass(frozen=True, slots=True)
class RestartDue:
    """재시작의 때."""


@dataclass(frozen=True, slots=True)
class RestartCountReset:
    """재시작 횟수를 지울 때."""


@dataclass(frozen=True, slots=True)
class AccountSuspended:
    """계좌 정지."""


@dataclass(frozen=True, slots=True)
class AccountResumed:
    """계좌 재개."""


@dataclass(frozen=True, slots=True)
class Shutdown:
    """서비스의 종료."""


type Event = (
    Intent
    | RunEnded
    | StepEnded
    | Deadline
    | RestartDue
    | RestartCountReset
    | AccountSuspended
    | AccountResumed
    | Shutdown
)


@dataclass(frozen=True, slots=True)
class CloseGate:
    """실행의 주문 관문을 닫는다."""

    run: int


@dataclass(frozen=True, slots=True)
class StartRun:
    """실행을 시작한다."""

    run: int


@dataclass(frozen=True, slots=True)
class CancelRun:
    """실행을 취소한다."""

    run: int


@dataclass(frozen=True, slots=True)
class CallOnStop:
    """전략의 종료 콜백을 부른다."""

    run: int


@dataclass(frozen=True, slots=True)
class DropActions:
    """대기 액션(아직 내지 않은 취소와 정정)을 버린다."""


@dataclass(frozen=True, slots=True)
class CancelOpenOrders:
    """열린 주문을 취소한다."""


@dataclass(frozen=True, slots=True)
class ReclaimReservations:
    """열린 주문 밖의 남은 예약을 회수한다."""


@dataclass(frozen=True, slots=True)
class Unsubscribe:
    """구독을 해제한다."""


@dataclass(frozen=True, slots=True)
class ReleaseVirtualExecutor:
    """가상 실행기를 해제한다."""


@dataclass(frozen=True, slots=True)
class RevokeSignalKey:
    """시그널 키를 폐기한다."""


@dataclass(frozen=True, slots=True)
class ClearSnapshot:
    """스냅샷을 정리한다."""


@dataclass(frozen=True, slots=True)
class RefundBudget:
    """예산을 환수한다."""


@dataclass(frozen=True, slots=True)
class SaveDesired:
    """바라는 상태를 저장한다."""

    desired: Desired
    reason: Reason


@dataclass(frozen=True, slots=True)
class SaveDeleted:
    """삭제를 저장한다."""


@dataclass(frozen=True, slots=True)
class ShowStatus:
    """밖에 보이는 상태를 바꾼다."""

    before: BotStatus
    after: BotStatus


@dataclass(frozen=True, slots=True)
class Publish:
    """이벤트를 발행한다."""

    kind: PublishKind


@dataclass(frozen=True, slots=True)
class Notify:
    """알림을 보낸다. 정지의 알림은 사유를 싣는다."""

    kind: NotifyKind
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class SetTimer:
    """타이머를 건다. 기한은 단계와 그 단계에 들어간 번호를 싣는다."""

    kind: TimerKind
    step: Step | None = None
    entry: int | None = None


@dataclass(frozen=True, slots=True)
class CancelTimer:
    """타이머를 지운다."""

    kind: TimerKind


@dataclass(frozen=True, slots=True)
class CloseSignalChannel:
    """시그널 채널을 닫는다."""

    reason: ChannelClose


@dataclass(frozen=True, slots=True)
class Reply:
    """기다리는 호출자에게 답한다."""

    request_id: str
    ok: bool
    tally: Tally | None
    code: str | None


type StepEffect = (
    CloseGate
    | CancelRun
    | DropActions
    | CancelOpenOrders
    | ReclaimReservations
    | Unsubscribe
    | ReleaseVirtualExecutor
    | RevokeSignalKey
    | ClearSnapshot
    | RefundBudget
    | SaveDeleted
)

type Effect = (
    StepEffect
    | StartRun
    | CallOnStop
    | SaveDesired
    | ShowStatus
    | Publish
    | Notify
    | SetTimer
    | CancelTimer
    | CloseSignalChannel
    | Reply
)

type Transition = tuple[Lifecycle, tuple[Effect, ...]]

_ROW_STOP: tuple[StopStep, ...] = (
    StopStep.END_RUN,
    StopStep.DROP_ACTIONS,
    StopStep.CANCEL_ORDERS,
    StopStep.RECLAIM,
)

STOP_PLAN: dict[Reason, tuple[StopStep, ...]] = {
    Reason.COMMAND: _ROW_STOP,
    Reason.APPROVAL: _ROW_STOP,
    Reason.TELEGRAM: _ROW_STOP,
    Reason.RULE_ENGINE: _ROW_STOP,
    Reason.ACCOUNT_SUSPENDED: (
        StopStep.END_RUN,
        StopStep.DROP_ACTIONS,
        StopStep.RECLAIM,
    ),
    Reason.SHUTDOWN: (StopStep.END_RUN, StopStep.RECLAIM),
    Reason.RESTART_EXHAUSTED: (
        StopStep.DROP_ACTIONS,
        StopStep.CANCEL_ORDERS,
        StopStep.RECLAIM,
    ),
}

DELETE_PLAN: tuple[DeleteStep, ...] = (
    DeleteStep.DROP_ACTIONS,
    DeleteStep.CANCEL_ORDERS,
    DeleteStep.DETACH,
    DeleteStep.SAVE,
)

STEP_EFFECTS: dict[Step, tuple[type[StepEffect], ...]] = {
    StopStep.END_RUN: (CloseGate, CancelRun),
    StopStep.DROP_ACTIONS: (DropActions,),
    StopStep.CANCEL_ORDERS: (CancelOpenOrders,),
    StopStep.RECLAIM: (ReclaimReservations,),
    DeleteStep.DROP_ACTIONS: (DropActions,),
    DeleteStep.CANCEL_ORDERS: (CancelOpenOrders,),
    DeleteStep.DETACH: (
        Unsubscribe,
        ReleaseVirtualExecutor,
        RevokeSignalKey,
        ClearSnapshot,
    ),
    DeleteStep.SAVE: (RefundBudget, SaveDeleted),
}

HALTING_STEPS: frozenset[Step] = frozenset({DeleteStep.SAVE})
"멈춤 단계: 효과는 첫 실패에서 멈추고, 실패나 기한으로 끝나면 삭제가 멈춘다."

SHOWN_PAIRS: frozenset[tuple[BotStatus, BotStatus]] = frozenset(
    {
        (BotStatus.CREATED, BotStatus.RUNNING),
        (BotStatus.CREATED, BotStatus.DELETED),
        (BotStatus.RUNNING, BotStatus.STOPPING),
        (BotStatus.RUNNING, BotStatus.ERROR),
        (BotStatus.STOPPING, BotStatus.STOPPED),
        (BotStatus.STOPPED, BotStatus.RUNNING),
        (BotStatus.STOPPED, BotStatus.DELETED),
        (BotStatus.ERROR, BotStatus.RUNNING),
        (BotStatus.ERROR, BotStatus.STOPPING),
        (BotStatus.ERROR, BotStatus.DELETED),
    }
)

ALIVE_SHOWN: frozenset[BotStatus] = frozenset({BotStatus.RUNNING, BotStatus.STOPPING})
"실행이 살아 있는 보이는 상태: 단계가 실행 중이나 정지 중이다."
RESTING_SHOWN: frozenset[BotStatus] = frozenset({BotStatus.CREATED, BotStatus.STOPPED})
"쉬는 보이는 상태: 정지할 것이 없다."
STOPPABLE_SHOWN: frozenset[BotStatus] = frozenset(
    {BotStatus.RUNNING, BotStatus.ERROR, BotStatus.STOPPING}
)
"정지할 것이 있는 보이는 상태: 실행이 살아 있거나 오류다."
NAMED_SHOWN: dict[str, frozenset[BotStatus]] = {
    "ALIVE_SHOWN": ALIVE_SHOWN,
    "RESTING_SHOWN": RESTING_SHOWN,
    "STOPPABLE_SHOWN": STOPPABLE_SHOWN,
}
"이름 붙은 보이는 상태의 집합 전부(생성 문서와 구조 테스트가 읽는다)."

_BUSY = (Stage.STOPPING, Stage.DELETING)

STEP_DEADLINE_SECONDS = 30.0
"실행 끝냄 밖의 정리의 단계 하나의 기한."
SHUTDOWN_RUN_DEADLINE_SECONDS = 5.0
"서버 종료의 바깥 30초 가운데 봇의 실행 끝냄의 몫."
SHUTDOWN_TOTAL_DEADLINE_SECONDS = 10.0
"서버 종료의 바깥 30초 가운데 봇들의 정지와 남은 태스크의 정리의 몫."


def can_edit(state: Lifecycle) -> bool:
    """설정을 고쳐도 되는 상태: 쉼이고 삭제 중이 아니다."""
    return state.stage is Stage.IDLE and not _deleting(state)


def is_deleting(state: Lifecycle) -> bool:
    """삭제의 의도가 받아들여진 상태: 삭제 중이거나 삭제됨."""
    return _deleting(state) or state.stage is Stage.DELETED


def stop_reason(state: Lifecycle) -> Reason | None:
    """멈춘 사유: 돈 적이 있고 삭제 중이 아닌 쉼이나 정지 중에서만 사유를 낸다.

    바라는 상태가 정지이거나 실행 중에 서비스의 종료를 맞은 봇이어야 한다. 재시작 대기와
    실행 중, 생성됨, 삭제 중과 삭제 멈춤은 ``None`` 이다.
    """
    if state.never_ran or is_deleting(state):
        return None
    if state.stage not in (Stage.IDLE, Stage.STOPPING):
        return None
    if state.desired is Desired.STOP or state.reason is Reason.SHUTDOWN:
        return state.reason
    return None


def leftover_scope(state: Lifecycle, *, closed: bool = False) -> Leftover:
    """그 상태의 봇의 열린 주문 가운데 정지가 취소하기로 한 것. ``closed`` 는 결함."""
    if closed or state.stage is Stage.DELETE_STALLED:
        return Leftover.ALL
    if state.stage is not Stage.IDLE:
        return Leftover.NONE
    if state.account_suspended:
        return Leftover.ALL
    reason = stop_reason(state)
    if reason is None:
        return Leftover.NONE
    cancels = StopStep.CANCEL_ORDERS in STOP_PLAN.get(reason, ())
    if cancels or reason is Reason.ACCOUNT_SUSPENDED:
        return Leftover.BEFORE_STOP
    return Leftover.NONE


def unlisted(saved: Saved, *, account_suspended: bool) -> Lifecycle:
    """목록에 없는 봇의 저장된 값이 뜻하는 상태. 잇는 이가 없는 삭제는 멈춘 것이다."""
    state = replace(restore(saved)[0], account_suspended=account_suspended)
    if state.stage is Stage.DELETING:
        return replace(state, stage=Stage.DELETE_STALLED)
    return state


def step_deadline(step_: Step, run_timeout: float) -> float:
    """단계 하나의 기한. 실행 끝냄은 스텝의 시간 제한이다."""
    return run_timeout if step_ is StopStep.END_RUN else STEP_DEADLINE_SECONDS


def reply_budget(plan: tuple[Step, ...], run_timeout: float) -> float:
    """정리의 단계들의 기한의 합. 그 정리를 기다리는 답의 대기 시간의 바닥이다."""
    return sum(step_deadline(s, run_timeout) for s in plan)


def restore(saved: Saved) -> Transition:
    """기동 때 저장된 바라는 상태에서 첫 상태와 효과를 만든다.

    삭제는 저장된 단계부터 이어 가고, 실행은 서버 재시작을 사유로 정지로 바꾼다.
    """
    shown = BotStatus.CREATED if saved.never_ran else BotStatus.STOPPED
    state = Lifecycle(
        desired=saved.desired,
        reason=saved.reason,
        stage=Stage.IDLE,
        step=None,
        remaining=(),
        run=0,
        entry=0,
        never_ran=saved.never_ran,
        shown=shown,
        attempts=0,
        has_error=False,
        tally=Tally(),
        waiters=frozenset(),
        account_suspended=False,
        shutting_down=False,
    )
    match saved.desired:
        case Desired.DELETE:
            plan = DELETE_PLAN[DELETE_PLAN.index(saved.delete_from) :]
            return _enter(replace(state, stage=Stage.DELETING), plan, ())
        case Desired.RUN:
            stopped = replace(state, desired=Desired.STOP, reason=Reason.SERVER_RESTART)
            return _saved(
                SaveDesired(Desired.STOP, Reason.SERVER_RESTART), (stopped, ())
            )
        case Desired.STOP:
            return state, ()
        case _:
            assert_never(saved.desired)


def step(state: Lifecycle, event: Event, policy: Policy) -> Transition:
    """(상태, 사건)에서 (새 상태, 효과들). 모든 칸에 값이 있다."""
    match event:
        case Intent():
            return _on_intent(state, event)
        case RunEnded():
            return _on_run_ended(state, event, policy)
        case StepEnded():
            return _on_step_ended(state, event)
        case Deadline():
            return _on_deadline(state, event)
        case RestartDue():
            return _on_restart_due(state)
        case RestartCountReset():
            return _on_restart_count_reset(state)
        case AccountSuspended():
            return _on_account_suspended(state)
        case AccountResumed():
            return _on_account_resumed(state)
        case Shutdown():
            return _on_shutdown(state)
        case _:
            assert_never(event)


def _reason(intent: Intent) -> Reason:
    """의도의 입구를 상태의 사유로 바꾼다."""
    return Reason(intent.reason.value)


def _reply(
    intent: Intent, ok: bool, tally: Tally | None = None, code: str | None = None
) -> tuple[Effect, ...]:
    """식별자가 있는 의도에만 답한다."""
    if intent.request_id is None:
        return ()
    return (Reply(intent.request_id, ok, tally, code),)


def _saved(save: SaveDesired, transition: Transition) -> Transition:
    """저장을 그 전이의 효과의 끝, 맨 뒤의 답들의 앞에 둔다."""
    state, effects = transition
    cut = len(effects)
    while cut and isinstance(effects[cut - 1], Reply):
        cut -= 1
    return state, (*effects[:cut], save, *effects[cut:])


def _wait(state: Lifecycle, intent: Intent) -> Lifecycle:
    """식별자가 있는 의도를 대기에 올린다."""
    if intent.request_id is None:
        return state
    return replace(state, waiters=state.waiters | {(intent.desired, intent.request_id)})


def _answer(
    state: Lifecycle,
    desired: Desired,
    ok: bool,
    tally: Tally | None = None,
    code: str | None = None,
) -> tuple[Lifecycle, tuple[Effect, ...]]:
    """그 종류의 대기자 전부에 답하고 대기에서 뺀다."""
    ids = sorted(rid for kind, rid in state.waiters if kind is desired)
    left = frozenset(w for w in state.waiters if w[0] is not desired)
    return replace(state, waiters=left), tuple(
        Reply(rid, ok, tally, code) for rid in ids
    )


def _make(kind: type[StepEffect], state: Lifecycle) -> StepEffect:
    """단계의 효과 하나를 지금의 상태로 채운다."""
    if issubclass(kind, (CloseGate, CancelRun)):
        return kind(state.run)
    return kind()


def _enter(
    state: Lifecycle, plan: tuple[Step, ...], before: tuple[Effect, ...]
) -> Transition:
    """계획의 첫 단계에 들어가고 그 단계의 효과와 기한을 낸다."""
    first, rest = plan[0], plan[1:]
    entry = state.entry + 1
    made = tuple(_make(kind, state) for kind in STEP_EFFECTS[first])
    timer = SetTimer(TimerKind.DEADLINE, first, entry)
    entered = replace(state, step=first, remaining=rest, entry=entry)
    return entered, (*before, *made, timer)


def _begin(
    state: Lifecycle, stage: Stage, plan: tuple[Step, ...], before: tuple[Effect, ...]
) -> Transition:
    """새 정리를 시작한다. 집계는 비운다."""
    return _enter(replace(state, stage=stage, tally=Tally()), plan, before)


def _stop_running(
    state: Lifecycle, plan: tuple[Step, ...], after: tuple[Effect, ...]
) -> Transition:
    """실행 중에서 정지 중으로 간다. 관문 닫기가 걸음의 맨 앞이다."""
    stopping, entered = _begin(state, Stage.STOPPING, plan, ())
    shown = ShowStatus(state.shown, BotStatus.STOPPING)
    effects = (*entered, CancelTimer(TimerKind.RESET), *after, shown)
    return replace(stopping, shown=BotStatus.STOPPING), effects


def _without_end_run(plan: tuple[StopStep, ...]) -> tuple[Step, ...]:
    """실행이 이미 끝난 정지의 단계들."""
    return tuple(s for s in plan if s is not StopStep.END_RUN)


def _start(state: Lifecycle, clear: bool, announce: bool) -> Transition:
    """다음 번호의 실행을 시작한다."""
    run = state.run + 1
    started = replace(
        state,
        stage=Stage.RUNNING,
        step=None,
        remaining=(),
        run=run,
        never_ran=False,
        shown=BotStatus.RUNNING,
        attempts=0 if clear else state.attempts,
        has_error=False if clear else state.has_error,
    )
    effects: tuple[Effect, ...] = (
        StartRun(run),
        ShowStatus(state.shown, BotStatus.RUNNING),
    )
    if announce:
        effects = (*effects, Publish(PublishKind.STARTED), Notify(NotifyKind.STARTED))
    return started, (*effects, SetTimer(TimerKind.RESET))


def _deleting(state: Lifecycle) -> bool:
    """삭제됨 밖의 삭제 중인 상태."""
    if state.stage in (Stage.DELETING, Stage.DELETE_STALLED):
        return True
    return state.stage is Stage.STOPPING and state.desired is Desired.DELETE


def _on_intent(state: Lifecycle, intent: Intent) -> Transition:
    """바깥의 의도. 거부의 우선순위가 먼저다."""
    if state.stage is Stage.DELETED:
        return state, _reply(intent, False, code=BOT_NOT_FOUND)
    if _deleting(state) and intent.desired is not Desired.DELETE:
        return state, _reply(intent, False, code=BOT_NOT_FOUND)
    match intent.desired:
        case Desired.RUN:
            if state.shutting_down:
                return state, _reply(intent, False, code=SERVICE_UNAVAILABLE)
            if state.account_suspended:
                return state, _reply(intent, False, code=ACCOUNT_SUSPENDED)
            return _intent_run(state, intent)
        case Desired.STOP:
            return _intent_stop(state, intent)
        case Desired.DELETE:
            return _intent_delete(state, intent)
        case _:
            assert_never(intent.desired)


def _intent_run(state: Lifecycle, intent: Intent) -> Transition:
    """실행의 의도(쉼, 실행 중, 정지 중, 재시작 대기)."""
    reason = _reason(intent)
    save = SaveDesired(Desired.RUN, reason)
    wanted = replace(state, desired=Desired.RUN, reason=reason)
    if state.stage is Stage.RUNNING:
        return state, _reply(intent, True)
    if state.stage is Stage.STOPPING:
        return _saved(save, (_wait(wanted, intent), ()))
    if state.stage is Stage.RESTART_WAIT:
        started, effects = _start(wanted, clear=True, announce=False)
        cancel = CancelTimer(TimerKind.RESTART)
        return _saved(save, (started, (cancel, *effects, *_reply(intent, True))))
    started, effects = _start(wanted, clear=True, announce=True)
    return _saved(save, (started, (*effects, *_reply(intent, True))))


def _intent_stop(state: Lifecycle, intent: Intent) -> Transition:
    """정지의 의도(쉼, 실행 중, 정지 중, 재시작 대기)."""
    reason = _reason(intent)
    save = SaveDesired(Desired.STOP, reason)
    wanted = replace(state, desired=Desired.STOP, reason=reason)
    if state.stage is Stage.IDLE:
        return state, _reply(intent, True, Tally())
    if state.stage is Stage.RUNNING:
        stopping, effects = _stop_running(wanted, STOP_PLAN[reason], ())
        return _saved(save, (_wait(stopping, intent), effects))
    if state.stage is Stage.STOPPING:
        if state.desired is not Desired.RUN:
            return _wait(state, intent), ()
        answered, replies = _answer(wanted, Desired.RUN, False, code=BOT_STATE_CONFLICT)
        return _saved(save, (_wait(answered, intent), replies))
    shown = ShowStatus(state.shown, BotStatus.STOPPING)
    before = (CancelTimer(TimerKind.RESTART), shown)
    plan = _without_end_run(STOP_PLAN[reason])
    stopping, effects = _begin(
        replace(wanted, shown=BotStatus.STOPPING), Stage.STOPPING, plan, before
    )
    return _saved(save, (_wait(stopping, intent), effects))


def _intent_delete(state: Lifecycle, intent: Intent) -> Transition:
    """삭제의 의도(삭제됨 밖의 모든 단계)."""
    reason = _reason(intent)
    close = CloseSignalChannel(ChannelClose.DELETED)
    save = SaveDesired(Desired.DELETE, reason)
    wanted = replace(state, desired=Desired.DELETE, reason=reason)
    if state.stage is Stage.DELETE_STALLED:
        again, effects = _begin(state, Stage.DELETING, DELETE_PLAN, ())
        same = SaveDesired(Desired.DELETE, state.reason)
        return _saved(same, (_wait(again, intent), effects))
    if _deleting(state):
        return _wait(state, intent), ()
    if state.stage is Stage.RUNNING:
        stopping, effects = _stop_running(wanted, STOP_PLAN[reason], (close,))
        return _saved(save, (_wait(stopping, intent), effects))
    if state.stage is Stage.STOPPING:
        answered, replies = _answer(wanted, Desired.RUN, False, code=BOT_NOT_FOUND)
        return _saved(save, (_wait(answered, intent), (close, *replies)))
    before: tuple[Effect, ...] = (close,)
    if state.stage is Stage.RESTART_WAIT:
        before = (CancelTimer(TimerKind.RESTART), *before)
    deleting, effects = _begin(wanted, Stage.DELETING, DELETE_PLAN, before)
    return _saved(save, (_wait(deleting, intent), effects))


def _on_run_ended(state: Lifecycle, event: RunEnded, policy: Policy) -> Transition:
    """실행의 끝. 지금의 실행이 아니면 무시한다."""
    if event.run != state.run:
        return state, ()
    if state.stage is Stage.STOPPING and state.step is StopStep.END_RUN:
        return _advance(state, _end_run(state))
    if state.stage is not Stage.RUNNING:
        return state, ()
    return _fail(state, policy)


def _fail(state: Lifecycle, policy: Policy) -> Transition:
    """실행 중의 실패. 재시작 대기 또는 한도 소진의 정리로 간다."""
    effects: tuple[Effect, ...] = (
        CloseGate(state.run),
        CallOnStop(state.run),
        CancelTimer(TimerKind.RESET),
        CloseSignalChannel(ChannelClose.BOT_STOPPED),
        ShowStatus(state.shown, BotStatus.ERROR),
        Publish(PublishKind.ERROR),
        Notify(NotifyKind.ERROR),
    )
    failed = replace(state, has_error=True, shown=BotStatus.ERROR)
    if policy.auto_restart and state.attempts < policy.max_restart_attempts:
        attempts = min(state.attempts + 1, policy.max_restart_attempts + 1)
        waiting = replace(failed, stage=Stage.RESTART_WAIT, attempts=attempts)
        return waiting, (*effects, SetTimer(TimerKind.RESTART))
    exhausted = replace(
        failed,
        desired=Desired.STOP,
        reason=Reason.RESTART_EXHAUSTED,
        shown=BotStatus.STOPPING,
    )
    before = (
        *effects,
        ShowStatus(BotStatus.ERROR, BotStatus.STOPPING),
        Publish(PublishKind.EXHAUSTED),
        Notify(NotifyKind.EXHAUSTED),
    )
    plan = _without_end_run(STOP_PLAN[Reason.RESTART_EXHAUSTED])
    save = SaveDesired(Desired.STOP, Reason.RESTART_EXHAUSTED)
    return _saved(save, _begin(exhausted, Stage.STOPPING, plan, before))


def _current(state: Lifecycle, step_: Step, entry: int) -> bool:
    """정리 중이고 사건의 단계와 번호가 지금의 것이다."""
    return state.stage in _BUSY and state.step is step_ and state.entry == entry


def _end_run(state: Lifecycle) -> tuple[Effect, ...]:
    """실행 끝냄의 끝: 종료 콜백, 삭제가 아직 닫지 않았으면 시그널 채널."""
    if state.desired is Desired.DELETE:
        return (CallOnStop(state.run),)
    return (CallOnStop(state.run), CloseSignalChannel(ChannelClose.BOT_STOPPED))


def _step_tally(outcome: Outcome, tally: Tally) -> Tally:
    """성공이 아닌 단계의 끝은 집계에 실패가 없어도 단계의 실패 하나로 센다."""
    if outcome is Outcome.OK or tally.has_failure:
        return tally
    return tally + Tally(steps_failed=1)


def _summed(tally: Tally, event: StepEnded) -> Tally:
    """집계에 단계의 끝을 더한다. 조회에 성공한 삭제의 취소가 주문의 끝을 정한다."""
    if event.step is not DeleteStep.CANCEL_ORDERS:
        return tally + _step_tally(event.outcome, event.tally)
    if event.outcome is not Outcome.FAILED and event.tally.lookup_failed == 0:
        own = _step_tally(event.outcome, event.tally)
        return replace(
            tally + own,
            failed=own.failed,
            lookup_failed=0,
            skipped=own.skipped,
            awaiting_confirmation=own.awaiting_confirmation,
        )
    kept = replace(event.tally, failed=0, skipped=0, awaiting_confirmation=0)
    own = _step_tally(event.outcome, kept)
    lookup = int(tally.lookup_failed > 0 or own.lookup_failed > 0)
    return replace(tally + own, lookup_failed=lookup)


def _on_step_ended(state: Lifecycle, event: StepEnded) -> Transition:
    """정리의 단계의 끝. 실행 끝냄은 실행의 끝과 기한으로만 끝난다."""
    if _saved_late(state, event):
        return _deleted_late(state)
    if event.step is StopStep.END_RUN or not _current(state, event.step, event.entry):
        return state, ()
    added = replace(state, tally=_summed(state.tally, event))
    if state.step not in HALTING_STEPS:
        return _advance(added, ())
    if event.outcome is Outcome.OK:
        return _deleted(added)
    return _stalled(added)


def _on_deadline(state: Lifecycle, event: Deadline) -> Transition:
    """정리의 단계의 기한. 미완으로 세고 다음으로 간다."""
    if not _current(state, event.step, event.entry):
        return state, ()
    late = replace(state, tally=state.tally + Tally(incomplete=1))
    if state.step is StopStep.END_RUN:
        return _advance(late, _end_run(late))
    if state.step in HALTING_STEPS:
        return _stalled(late)
    return _advance(late, ())


def _advance(state: Lifecycle, before: tuple[Effect, ...]) -> Transition:
    """다음 단계에 들어가거나, 남은 단계가 없으면 정지를 끝낸다."""
    if state.remaining:
        return _enter(state, state.remaining, before)
    return _stopped(state, before)


def _closing(state: Lifecycle) -> tuple[Effect, ...]:
    """정리가 끝나는 걸음의 공통 효과."""
    failed = (Notify(NotifyKind.CLEANUP_FAILED),) if state.tally.has_failure else ()
    return (CancelTimer(TimerKind.DEADLINE), *failed)


def _stopped(state: Lifecycle, before: tuple[Effect, ...]) -> Transition:
    """정지의 마지막 단계의 끝. 바라는 상태에 따라 삭제나 시작으로 잇는다."""
    idle = replace(
        state, stage=Stage.IDLE, step=None, remaining=(), shown=BotStatus.STOPPED
    )
    cancel, *failed = _closing(state)
    if state.desired is Desired.DELETE:
        failed = []
    effects: tuple[Effect, ...] = (
        *before,
        cancel,
        ShowStatus(state.shown, BotStatus.STOPPED),
        Publish(PublishKind.STOPPED),
        Notify(NotifyKind.STOPPED, state.reason),
        *failed,
    )
    idle, replies = _answer(idle, Desired.STOP, True, state.tally)
    effects = (*effects, *replies)
    if idle.desired is Desired.DELETE:
        return _enter(replace(idle, stage=Stage.DELETING), DELETE_PLAN, effects)
    if idle.desired is Desired.RUN and not (
        idle.shutting_down or idle.account_suspended
    ):
        started, start_effects = _start(idle, clear=True, announce=True)
        started, run_replies = _answer(started, Desired.RUN, True)
        return started, (*effects, *start_effects, *run_replies)
    return idle, effects


def _deleted(state: Lifecycle) -> Transition:
    """삭제의 저장이 끝났다."""
    gone = replace(
        state, stage=Stage.DELETED, step=None, remaining=(), shown=BotStatus.DELETED
    )
    cancel, *failed = _closing(state)
    effects = (cancel, ShowStatus(state.shown, BotStatus.DELETED), *failed)
    gone, replies = _answer(gone, Desired.DELETE, True, state.tally)
    return gone, (*effects, *replies)


def _saved_late(state: Lifecycle, event: StepEnded) -> bool:
    """멈춘 삭제에 그 멈춤 단계의 같은 번호의 성공이 늦게 왔다."""
    return (
        state.stage is Stage.DELETE_STALLED
        and state.step is event.step
        and state.entry == event.entry
        and event.outcome is Outcome.OK
    )


def _deleted_late(state: Lifecycle) -> Transition:
    """늦게 끝난 저장의 삭제됨. 알림과 답은 멈출 때 냈다."""
    gone = replace(
        state, stage=Stage.DELETED, step=None, remaining=(), shown=BotStatus.DELETED
    )
    shown = ShowStatus(state.shown, BotStatus.DELETED)
    return gone, (CancelTimer(TimerKind.DEADLINE), shown)


def _stalled(state: Lifecycle) -> Transition:
    """삭제의 멈춤 단계가 실패했거나 기한이 지났다."""
    stalled = replace(state, stage=Stage.DELETE_STALLED, remaining=())
    effects = (CancelTimer(TimerKind.DEADLINE), Notify(NotifyKind.CLEANUP_FAILED))
    stalled, replies = _answer(stalled, Desired.DELETE, False, state.tally)
    return stalled, (*effects, *replies)


def _on_restart_due(state: Lifecycle) -> Transition:
    """재시작의 때. 횟수와 오류는 지우지 않는다."""
    if state.stage is not Stage.RESTART_WAIT:
        return state, ()
    return _start(state, clear=False, announce=False)


def _on_restart_count_reset(state: Lifecycle) -> Transition:
    """안정 실행 뒤 재시작 횟수를 지운다."""
    if state.stage is not Stage.RUNNING or state.attempts == 0:
        return state, ()
    return replace(state, attempts=0), ()


def _on_account_suspended(state: Lifecycle) -> Transition:
    """계좌 정지. 대기 액션을 곧바로 버리고 열린 주문은 계좌의 정리에 맡긴다."""
    if state.stage is Stage.DELETED:
        return state, ()
    flagged = replace(state, account_suspended=True)
    if _deleting(state):
        return flagged, ()
    reason = Reason.ACCOUNT_SUSPENDED
    now = (DropActions(),)
    save = SaveDesired(Desired.STOP, reason)
    wanted = replace(flagged, desired=Desired.STOP, reason=reason)
    if state.stage is Stage.RUNNING:
        return _saved(save, _stop_running(wanted, STOP_PLAN[reason], now))
    if state.stage is Stage.RESTART_WAIT:
        shown = ShowStatus(state.shown, BotStatus.STOPPING)
        before = (CancelTimer(TimerKind.RESTART), *now, shown)
        plan = _without_end_run(STOP_PLAN[reason])
        return _saved(
            save,
            _begin(
                replace(wanted, shown=BotStatus.STOPPING), Stage.STOPPING, plan, before
            ),
        )
    if state.desired is not Desired.RUN:
        return flagged, now
    answered, replies = _answer(wanted, Desired.RUN, False, code=ACCOUNT_SUSPENDED)
    return _saved(save, (answered, (*now, *replies)))


def _on_account_resumed(state: Lifecycle) -> Transition:
    """계좌 재개. 아무것도 시작하지 않는다."""
    if state.stage is Stage.DELETED or not state.account_suspended:
        return state, ()
    return replace(state, account_suspended=False), ()


def _on_shutdown(state: Lifecycle) -> Transition:
    """서비스의 종료. 실행만 끝내고 바라는 상태는 저장하지 않는다."""
    if state.stage is Stage.DELETED:
        return state, ()
    flagged = replace(state, shutting_down=True)
    if state.stage is Stage.RUNNING:
        plan = STOP_PLAN[Reason.SHUTDOWN]
        return _stop_running(replace(flagged, reason=Reason.SHUTDOWN), plan, ())
    if state.stage is Stage.RESTART_WAIT:
        idle = replace(flagged, stage=Stage.IDLE)
        return idle, (CancelTimer(TimerKind.RESTART),)
    if state.stage is Stage.STOPPING:
        return _answer(flagged, Desired.RUN, False, code=SERVICE_UNAVAILABLE)
    if state.shutting_down:
        return state, ()
    return flagged, ()
