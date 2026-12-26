"""EventBus 이벤트 타입 정의."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, ClassVar
from uuid import UUID, uuid4

from ante.core import clock
from ante.core.account_id import InvalidAccountIdError, is_invalid_account_id


@dataclass(frozen=True)
class Event:
    """모든 이벤트의 기본 클래스.

    Attributes:
        _requires_account_id: 하위 클래스에서 ``True`` 로 override하면
            ``__post_init__`` 이 ``account_id`` 필드를 runtime 검증한다.
            system-wide 이벤트는 ``False`` (default).
    """

    _requires_account_id: ClassVar[bool] = False

    event_id: UUID = field(default_factory=uuid4)
    timestamp: datetime = field(
        default_factory=lambda: clock.now(UTC),
    )

    def __post_init__(self) -> None:
        if self._requires_account_id:
            account_id = getattr(self, "account_id", None)
            if is_invalid_account_id(account_id):
                raise InvalidAccountIdError(
                    "AccountScopedEvent에는 valid account_id가 필수입니다: "
                    f"{type(self).__name__} account_id={account_id!r}. "
                    "fallback ('', None, 'default') 또는 "
                    "형식 위반 값은 사용할 수 없습니다."
                )


@dataclass(frozen=True)
class OrderRequestEvent(Event):
    """신규 주문 요청."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    order_type: str = ""
    price: float | None = None
    stop_price: float | None = None
    reason: str = ""
    exchange: str = "KRX"
    """봇은 계좌의 거래소로, 스탑 주문이 바꾼 주문은 스탑 주문의 거래소로 채운다."""


@dataclass(frozen=True)
class OrderCancelEvent(Event):
    """주문 취소 요청."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    order_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class OrderModifyEvent(Event):
    """주문 정정 요청."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    order_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float | None = None
    reason: str = ""


@dataclass(frozen=True)
class OrderModifyRejectedEvent(Event):
    """주문 정정 룰 위반으로 거부."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float | None = None
    reason: str = ""


@dataclass(frozen=True)
class OrderValidatedEvent(Event):
    """룰 검증 통과."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float | None = None
    order_type: str = ""
    stop_price: float | None = None
    reason: str = ""
    exchange: str = "KRX"


@dataclass(frozen=True)
class OrderRejectedEvent(Event):
    """주문 거부."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float | None = None
    order_type: str = ""
    reason: str = ""
    exchange: str = "KRX"


@dataclass(frozen=True)
class OrderApprovedEvent(Event):
    """자금 확보 완료, 주문 실행 허가."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float | None = None
    order_type: str = ""
    stop_price: float | None = None
    reserved_amount: float = 0.0
    exchange: str = "KRX"


@dataclass(frozen=True)
class OrderSubmittedEvent(Event):
    """증권사에 주문 전송됨.

    ``price`` 는 원주문 가격(지정가 단가)이며, OrderTracker 의
    ``order_price`` seed 출처다. 주문 정정(modify) v1(price-only)에서 buy 가격↓
    fail-closed 판정(``new_price ≤ order_price``)에 쓰인다. market/미지정 주문은
    ``None`` 이며, gateway 가 publish 시 ``OrderApprovedEvent.price`` 로 채운다.
    ``stop_price`` 는 스톱지정가의 조건 가격이고 다른 유형은 ``None`` 이다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    broker_order_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    order_type: str = ""
    price: float | None = None
    exchange: str = "KRX"
    stop_price: float | None = None


@dataclass(frozen=True)
class OrderFilledEvent(Event):
    """체결 완료.

    ``fill_dedup_key``: 동일 체결을 결정적으로 식별하는 키.
    FillApplier 경로는 ``f"{order_id}:{canonical(confirmed_cumulative)}"``
    (CAS RETURNING 확정 누적값 기준)로 채운다. outbox at-least-once 재전달 시
    소비자가 이중처리를 식별·억제하는 데 쓰인다. default ``""`` 로
    backward-compat 을 유지하며, outbox 가 없는 구성의 직접 발행만 빈키(``""``)를
    그대로 둔다(dedup 비대상 — eventbus 스펙 참조). 가상 체결의 누적은 수량이다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    broker_order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float = 0.0
    requested_quantity: float = 0.0
    remaining_quantity: float = 0.0
    commission: float = 0.0
    order_type: str = ""
    reason: str = ""
    exchange: str = "KRX"
    fill_dedup_key: str = ""


@dataclass(frozen=True)
class OrderCancelledEvent(Event):
    """취소 완료."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    broker_order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float = 0.0
    reason: str = ""
    exchange: str = "KRX"


@dataclass(frozen=True)
class OrderModifyExecutedEvent(Event):
    """주문 정정 완료 (v1=price-only).

    ``OrderCancelledEvent`` 를 미러링하되 정정 신규 ``price`` 를 추가로 보유한다.
    v1 은 가격 정정(수량 불변)만 지원하므로 ``quantity`` 는 원주문 수량
    (``OrderTrackerRecord.ordered_qty``)을 그대로 유지하고, ``price`` 는 신규 정정
    가격이다. ``broker_order_id`` 는 의도적으로 포함하지 않는다(OrderCancelledEvent
    와 동일 — 전략/소비자는 내부 ``order_id`` 로 식별). 고급 케이스(수량 변경 등)는
    deferred.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float | None = None
    reason: str = ""
    exchange: str = "KRX"


@dataclass(frozen=True)
class OrderFailedEvent(Event):
    """주문 실패."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    price: float = 0.0
    order_type: str = ""
    error_message: str = ""
    error_code: str = ""
    exchange: str = "KRX"


@dataclass(frozen=True)
class OrderUpdateEvent(Event):
    """주문 상태 변경을 하나로 묶는 꼴이며, EventBus로 발행하지 않는다.

    ``src/ante``에 이 이벤트를 만드는 곳이 없다.
    """

    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    status: str = ""
    symbol: str = ""
    side: str = ""
    order_type: str = ""
    quantity: float = 0.0
    reason: str = ""
    exchange: str = "KRX"


@dataclass(frozen=True)
class BotStartedEvent(Event):
    """봇 시작."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""


@dataclass(frozen=True)
class BotStopEvent(Event):
    """봇 중지 요청.

    ``BotStopEvent`` 는 봇 계좌(``RuleEngine._account_id``)에
    귀속되는 account-scoped 이벤트다. 다른 봇 lifecycle 이벤트
    (``BotStartedEvent``/``BotStoppedEvent``/``BotErrorEvent``) 와 동일한
    컨벤션으로 ``account_id`` 를 첫 데이터 필드로 배치하고,
    ``_requires_account_id`` 마커로 invalid fallback (``""``, ``None``,
    ``"default"``, 형식 위반) 을 ``Event.__post_init__`` 에서 차단한다.
    발행자(``RuleEngine._execute_actions``)는 봇 계좌를 명시 전달한다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class BotStoppedEvent(Event):
    """봇 중지 완료."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""


@dataclass(frozen=True)
class BotErrorEvent(Event):
    """봇 에러 발생."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    error_message: str = ""


@dataclass(frozen=True)
class BotStepCompletedEvent(Event):
    """봇 실행 사이클 완료.

    매 on_step() 호출 후 결과를 기록한다.
    result 값: success, timeout, signal_overflow, error
    """

    _requires_account_id: ClassVar[bool] = True

    bot_id: str = ""
    account_id: str = ""
    result: str = ""
    message: str = ""
    signal_count: int = 0
    duration_ms: int = 0


@dataclass(frozen=True)
class BotRestartExhaustedEvent(Event):
    """봇 재시작 한도 소진."""

    _requires_account_id: ClassVar[bool] = True

    bot_id: str = ""
    account_id: str = ""
    restart_attempts: int = 0
    last_error: str = ""


@dataclass(frozen=True)
class SystemStartedEvent(Event):
    """시스템 초기화 완료."""

    auto_started_bots: int = 0
    """늘 0이다(만드는 곳이 값을 넘기지 않는다)."""


@dataclass(frozen=True)
class SystemShutdownEvent(Event):
    """시스템 종료 시작.

    ``src/ante``에 이 이벤트를 만드는 곳이 없어 발행되지 않는다.
    """

    reason: str = ""


@dataclass(frozen=True)
class NotificationEvent(Event):
    """알림 발송 트리거."""

    level: str = "info"
    """``NotificationLevel``의 값(``critical``, ``error``, ``warning``, ``info``)."""
    title: str = ""
    message: str = ""
    category: str = ""
    buttons: list[Any] | None = None


@dataclass(frozen=True)
class BacktestCompleteEvent(Event):
    """백테스트 완료."""

    backtest_id: str = ""
    strategy_id: str = ""
    status: str = ""
    """늘 ``completed``이다(백테스트가 성공으로 끝났을 때만 만든다)."""
    result_path: str = ""
    error_message: str = ""


@dataclass(frozen=True)
class PositionMismatchEvent(Event):
    """포지션 불일치 감지.

    ``PositionMismatchEvent`` 는 대사(reconcile) 대상 계좌에
    귀속되는 account-scoped 이벤트다. 다른 account-scoped 이벤트와 동일한
    컨벤션으로 ``account_id`` 를 첫 데이터 필드로 배치하고,
    ``_requires_account_id`` 마커로 invalid fallback (``""``, ``None``,
    ``"default"``, 형식 위반) 을 ``Event.__post_init__`` 에서 차단한다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    symbol: str = ""
    internal_qty: float = 0.0
    broker_qty: float = 0.0
    reason: str = ""


@dataclass(frozen=True)
class ReconcileEvent(Event):
    """대사 보정 완료."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    discrepancy_count: int = 0
    corrections: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class ExternalSignalEvent(Event):
    """외부 AI Agent 시그널.

    ``ExternalSignalEvent`` 는 봇 계좌(``bot.config.account_id``)에
    귀속되는 account-scoped 이벤트다. 다른 account-scoped 이벤트와 동일한
    컨벤션으로 ``account_id`` 를 첫 데이터 필드로 배치하고,
    ``_requires_account_id`` 마커로 invalid fallback (``""``, ``None``,
    ``"default"``, 형식 위반) 을 ``Event.__post_init__`` 에서 차단한다.
    발행자(``SignalChannel._handle_signal``)는 봇 계좌를 명시 전달한다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    bot_id: str = ""
    signal_id: str = ""
    symbol: str = ""
    action: str = ""
    """시그널 채널의 메시지의 ``side``(없으면 ``action``)의 값 그대로다."""
    reason: str = ""
    confidence: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)
    exchange: str = "KRX"


@dataclass(frozen=True)
class ConfigChangedEvent(Event):
    """동적 설정 변경 알림."""

    category: str = ""
    key: str = ""
    old_value: str = ""
    new_value: str = ""
    changed_by: str = ""


@dataclass(frozen=True)
class ApprovalCreatedEvent(Event):
    """결재 요청 생성."""

    approval_id: str = ""
    approval_type: str = ""
    requester: str = ""
    title: str = ""
    auto_approved: bool = False


@dataclass(frozen=True)
class ApprovalResolvedEvent(Event):
    """결재 처리 완료 (승인/거절/철회/만료)."""

    approval_id: str = ""
    approval_type: str = ""
    resolution: str = ""
    resolved_by: str = ""


@dataclass(frozen=True)
class MemberRegisteredEvent(Event):
    """멤버 등록 완료."""

    member_id: str = ""
    member_type: str = ""
    role: str = ""
    registered_by: str = ""


@dataclass(frozen=True)
class MemberSuspendedEvent(Event):
    """멤버 정지."""

    member_id: str = ""
    suspended_by: str = ""


@dataclass(frozen=True)
class MemberReactivatedEvent(Event):
    """멤버 재활성화."""

    member_id: str = ""
    reactivated_by: str = ""


@dataclass(frozen=True)
class MemberRevokedEvent(Event):
    """멤버 폐기."""

    member_id: str = ""
    revoked_by: str = ""


@dataclass(frozen=True)
class MemberAuthFailedEvent(Event):
    """인증 실패."""

    member_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class MemberTokenRotatedEvent(Event):
    """토큰 재발급."""

    member_id: str = ""
    rotated_by: str = ""


@dataclass(frozen=True)
class MemberPasswordChangedEvent(Event):
    """패스워드 변경/리셋."""

    member_id: str = ""
    changed_by: str = ""
    reason: str = ""


@dataclass(frozen=True)
class MemberRecoveryKeyRegeneratedEvent(Event):
    """recovery key 재발급."""

    member_id: str = ""
    regenerated_by: str = ""


@dataclass(frozen=True)
class DailyReportEvent(Event):
    """일일 성과 리포트 발행."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    report_date: str = ""
    """대상 날짜(``YYYY-MM-DD``, KST)."""
    trade_count: int = 0
    has_trades: bool = False
    """``trade_count > 0``."""
    daily_pnl: float = 0.0
    daily_return: float = 0.0
    net_trade_amount: float = 0.0
    unrealized_pnl: float = 0.0


@dataclass(frozen=True)
class BalanceSyncedEvent(Event):
    """계좌 잔고 동기화 완료."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    account_balance: float = 0.0
    purchasable_amount: float = 0.0
    total_evaluation: float = 0.0
    external_purchase_amount: float = 0.0
    external_eval_amount: float = 0.0


@dataclass(frozen=True)
class CircuitBreakerEvent(Event):
    """KIS API circuit breaker 상태 변경."""

    broker: str = ""
    old_state: str = ""
    new_state: str = ""
    failure_count: int = 0
    reason: str = ""


@dataclass(frozen=True)
class OrderCancelFailedEvent(Event):
    """주문 취소 실패.

    전략 ``on_order_update(status="cancel_failed")`` 스펙의
    필수 키 ``symbol``/``side`` 를 채우기 위해 ``OrderCancelledEvent`` 와
    동형으로 필드를 보유한다. default 빈값으로 하위호환을 유지하며,
    Gateway 핸들러가 OrderTracker record 에서 채운다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    error_message: str = ""


@dataclass(frozen=True)
class StopOrderRegisteredEvent(Event):
    """스탑 주문 등록.

    본 이벤트는 ``BotManager`` / ``Bot.on_order_update`` /
    ``SignalChannel._on_order_update`` 가 구독하여 전략 ``on_order_update``
    콜백 ``status="stop_registered"`` 로 변환한다. 다른 account-scoped
    주문 이벤트와 같은 컨벤션으로 ``account_id`` 를 첫 데이터 필드로
    배치하고, ``_requires_account_id`` 마커로 invalid fallback (``""``,
    ``"default"``, 형식 위반) 을 ``Event.__post_init__`` 에서 차단한다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    stop_order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    order_type: str = ""
    stop_price: float = 0.0
    limit_price: float | None = None


@dataclass(frozen=True)
class StopOrderTriggeredEvent(Event):
    """스탑 주문 트리거.

    변환된 일반 주문(``OrderRequestEvent``)이 자체 라이프사이클
    이벤트를 발행하지만, stop_order_id 등 stop 식별 단위가 다르므로 본
    이벤트를 별도로 발행하여 전략 ``on_order_update``
    (``status="stop_triggered"``) 로 통보한다. ``account_id`` 는 다른
    account-scoped 이벤트와 동일하게 ``__post_init__`` 에서 검증된다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    stop_order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    trigger_price: float = 0.0
    converted_order_type: str = ""


@dataclass(frozen=True)
class StopOrderExpiredEvent(Event):
    """스탑 주문 만료.

    등록된 stop 주문이 트리거되지 않은 채 자동 해제될 때 발행된다.
    ``reason`` 허용 값 (현재 코드 기준):

    - ``"session_ended"``: ``check_session_expiry()`` 의 세션 종료 만료.
    - ``"manager_stopped"``: ``StopOrderManager.stop()`` 의 일괄 만료.
    - ``"bot_stopped"``: 봇 정지의 ``expire_for_bot()`` 만료.
    - ``"account_suspended"``: 계좌 정지의 ``expire_for_bot()`` 만료.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    stop_order_id: str = ""
    bot_id: str = ""
    strategy_id: str = ""
    symbol: str = ""
    reason: str = ""


@dataclass(frozen=True)
class StreamConnectedEvent(Event):
    """WebSocket 연결 성공.

    KIS multi-account 환경에서 각 계좌마다 별도의
    ``KISStreamClient`` 인스턴스가 생성되며, 발행자는 자신의
    ``account_id`` 를 명시 전달해야 한다. ``StreamIntegration`` 의
    fallback toggle 이 다른 계좌 stream 의 disconnect 로 잘못 켜지지
    않도록 한다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    broker: str = ""
    url: str = ""


@dataclass(frozen=True)
class StreamDisconnectedEvent(Event):
    """WebSocket 연결 해제.

    account-scoped marker 적용. 자세한 내용은
    :class:`StreamConnectedEvent` 를 참조한다.
    """

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    broker: str = ""
    reason: str = ""


@dataclass(frozen=True)
class AccountSuspendedEvent(Event):
    """계좌 정지."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    reason: str = ""
    suspended_by: str = ""


@dataclass(frozen=True)
class AccountActivatedEvent(Event):
    """계좌 활성화."""

    _requires_account_id: ClassVar[bool] = True

    account_id: str = ""
    activated_by: str = ""
