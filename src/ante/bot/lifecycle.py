"""봇 수명주기의 순수 전이 함수: (상태, 사건)에서 (새 상태, 효과들).

시간을 읽지 않고 효과를 실행하지 않는다. 효과는 자료이고 실행은 감독자의 몫이다.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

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
    EXPIRE_STOPS = "expire_stops"
    CANCEL_ORDERS = "cancel_orders"
    RECLAIM = "reclaim"


class DeleteStep(Enum):
    """삭제의 단계."""

    EXPIRE_STOPS = "expire_stops"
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

    def __add__(self, other: Tally) -> Tally:
        return Tally(
            self.cancelled + other.cancelled,
            self.failed + other.failed,
            self.lookup_failed + other.lookup_failed,
            self.incomplete + other.incomplete,
        )

    @property
    def has_failure(self) -> bool:
        """실패, 조회 실패, 미완 가운데 하나라도 있으면 참."""
        return self.failed > 0 or self.lookup_failed > 0 or self.incomplete > 0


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
    delete_from: DeleteStep = DeleteStep.EXPIRE_STOPS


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
class ExpireStops:
    """스탑 주문을 만료시킨다."""

    reason: Reason


@dataclass(frozen=True, slots=True)
class CancelOpenOrders:
    """열린 주문을 취소한다."""


@dataclass(frozen=True, slots=True)
class LeaveOrdersToAccount:
    """열린 주문을 계좌의 정리에 맡긴다."""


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
    | ExpireStops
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
    | LeaveOrdersToAccount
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
    StopStep.EXPIRE_STOPS,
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

DELETE_PLAN: tuple[DeleteStep, ...] = (
    DeleteStep.EXPIRE_STOPS,
    DeleteStep.CANCEL_ORDERS,
    DeleteStep.DETACH,
    DeleteStep.SAVE,
)

STEP_EFFECTS: dict[Step, tuple[type[StepEffect], ...]] = {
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
        RefundBudget,
    ),
    DeleteStep.SAVE: (SaveDeleted,),
}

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
