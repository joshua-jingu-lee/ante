"""Ante - AI-Native Trading Engine entrypoint."""

import asyncio
import fcntl
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

from ante.account.errors import AccountAlreadyExistsError
from ante.account.models import TradingMode
from ante.account.readiness import (
    ReadinessFlag,
    RuntimeReadinessRegistry,
    is_flag_exempt,
)
from ante.bot.manager import require_budget_target
from ante.config import Config, DynamicConfigService
from ante.core import Database, clock
from ante.core.time import duration_text, kst_clock_texts
from ante.eventbus import EventBus, EventHistoryStore
from ante.eventbus.events import ConfigChangedEvent, NotificationEvent
from ante.ipc.server import oserror_at, socket_answers
from ante.treasury.treasury import BOT_DELETING_STATUS

logger = logging.getLogger(__name__)

_LEGACY_PID_FALLBACK = Path("db/ante.pid")

STREAM_RETRY_INTERVAL_SECONDS = 60.0


def _write_own_pid_nofollow(path: Path) -> None:
    """링크를 따라가지 않고 ``path``를 비운 뒤 자기 PID를 쓴다."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o666)
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))


def _write_pid_file(config: Config) -> None:
    """PID 파일을 ``config.runtime_pid_path()`` canonical 위치에 기록한다."""
    path = config.runtime_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_own_pid_nofollow(path)
    logger.info("PID 파일 기록: %s (pid=%d)", path, os.getpid())


def _starting_marker_path(config: Config) -> Path:
    """booting marker 경로를 반환한다."""
    return config.runtime_pid_path().parent / ".starting"


def _write_starting_marker(config: Config) -> None:
    """booting marker에 현재 PID를 기록한다."""
    path = _starting_marker_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_own_pid_nofollow(path)
    logger.info("Booting marker 기록: %s (pid=%d)", path, os.getpid())


def _read_starting_marker_pid(config: Config) -> int | None:
    """booting marker의 PID를 반환한다. 부재/파싱 실패 시 ``None``."""
    try:
        return int(_starting_marker_path(config).read_text().strip())
    except (FileNotFoundError, ValueError, OSError):
        return None


def _remove_starting_marker(config: Config) -> None:
    """booting marker를 best-effort로 제거한다."""
    path = _starting_marker_path(config)
    try:
        path.unlink(missing_ok=True)
        logger.info("Booting marker 제거: %s", path)
    except OSError:
        logger.warning("Booting marker 제거 실패: %s", path, exc_info=True)


def _remove_pid_file(config: Config) -> None:
    """canonical + legacy ``db/ante.pid`` 양쪽 PID 파일을 정리한다."""
    canonical = config.runtime_pid_path()
    for path in (canonical, _LEGACY_PID_FALLBACK):
        try:
            path.unlink(missing_ok=True)
            logger.info("PID 파일 삭제: %s", path)
        except OSError:
            logger.warning("PID 파일 삭제 실패: %s", path, exc_info=True)


def _remove_own_pid_file(config: Config) -> None:
    """PID 파일의 값이 자기 PID일 때만 PID 파일을 정리한다."""
    canonical = config.runtime_pid_path()
    try:
        recorded = canonical.read_text().strip()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("PID 파일을 읽지 못해 남겨 둔다: %s", canonical, exc_info=True)
        return
    if recorded != str(os.getpid()):
        logger.warning(
            "PID 파일의 값(%r)이 자기 PID(%d)가 아니라 남겨 둔다: %s",
            recorded,
            os.getpid(),
            canonical,
        )
        return
    _remove_pid_file(config)


def _runtime_lock_path(config: Config) -> Path:
    """PID 파일 이름에 ``.lock``을 붙인 실행 잠금 파일 경로를 반환한다."""
    pid_path = config.runtime_pid_path()
    return pid_path.with_name(pid_path.name + ".lock")


def _acquire_runtime_lock(config: Config) -> int:
    """실행 잠금을 잡아 fd를 돌려주고, 남이 쥐고 있으면 종료 코드 1로 끝낸다."""
    path = _runtime_lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        logger.error("시스템이 이미 실행 중입니다 (lock=%s)", path)
        raise SystemExit(1) from None
    except OSError:
        os.close(fd)
        raise
    return fd


def _release_runtime_lock(fd: int) -> None:
    """실행 잠금 fd를 닫아 잠금을 푼다."""
    os.close(fd)


def runtime_lock_held(config: Config) -> bool:
    """공유 잠금을 걸어 보고 바로 놓아, 남이 실행 잠금을 쥐고 있는지 본다.

    잠금 파일을 만들지 않으며 파일이 없으면 ``False``다. 열거나 걸 수 없으면
    경로를 담은 ``OSError``를 올린다.
    """
    path = _runtime_lock_path(config)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise oserror_at(exc, path) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError as exc:
        raise oserror_at(exc, path) from exc
    finally:
        os.close(fd)
    return False


async def _refuse_if_socket_answers(config: Config) -> None:
    """소켓 경로에 응답하는 서버가 있으면 종료 코드 1로 끝낸다."""
    socket_path = str(config.runtime_socket_path())
    try:
        answers = await socket_answers(socket_path)
    except OSError:
        return
    if answers:
        logger.error("시스템이 이미 실행 중입니다 (socket=%s)", socket_path)
        raise SystemExit(1)


def read_pid_file(config: Config | None = None) -> int | None:
    """PID 파일에서 PID 읽기. canonical 부재/파싱 실패/양수 아님이면 None.

    docs/specs/config/03-design-decisions.md (1.0 단일 active runtime
    정책). 1.0은 single-canonical resolver 모델을 따르므로 legacy cwd-relative
    ``db/ante.pid`` read-fallback은 두지 않는다. canonical
    ``config.runtime_pid_path()``만 본다.
    """
    if config is None:
        config = Config.load()

    canonical = config.runtime_pid_path()
    try:
        pid = int(canonical.read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    return pid if pid > 0 else None


@dataclass
class Services:
    """초기화된 서비스 인스턴스를 전달하는 컨테이너.

    Account 중심 구조:
    - account_service: 계좌 CRUD 및 BrokerAdapter 관리
    - treasury_manager: 계좌별 Treasury 인스턴스 관리
    - rule_engine_manager: 계좌별 RuleEngine 인스턴스 관리
    """

    config: Any = None
    db: Database | None = None
    eventbus: EventBus | None = None
    event_history: EventHistoryStore | None = None
    dynamic_config: DynamicConfigService | None = None
    audit_logger: Any = None
    member_service: Any = None
    instrument_service: Any = None
    account_service: Any = None
    strategy_registry: Any = None
    treasury_manager: Any = None
    rule_engine_manager: Any = None
    trade_recorder: Any = None
    position_history: Any = None
    performance_tracker: Any = None
    trade_service: Any = None
    order_tracker: Any = None
    fill_applier: Any = None
    fill_outbox: Any = None
    fill_outbox_publisher: Any = None
    bot_manager: Any = None
    signal_channel_registry: Any = None
    virtual_executor: Any = None
    live_portfolio: Any = None
    strategy_snapshot: Any = None
    api_gateway: Any = None
    stream_integrations: dict[str, Any] = field(default_factory=dict)
    stream_down_since: dict[str, datetime] = field(default_factory=dict)
    readiness_problems: dict[str, dict[str, datetime]] = field(default_factory=dict)
    reconcile_schedulers: dict[str, Any] = field(default_factory=dict)
    fill_schedulers: dict[str, Any] = field(default_factory=dict)
    fill_catch_up_failed_accounts: set[str] = field(default_factory=set)
    runtime_readiness: RuntimeReadinessRegistry = field(
        default_factory=RuntimeReadinessRegistry
    )
    readiness_self_healing_task: asyncio.Task | None = None  # type: ignore[type-arg]
    daily_report_schedulers: dict[str, Any] = field(default_factory=dict)
    data_provider: Any = None
    parquet_store: Any = None
    data_collector: Any = None
    backtest_service: Any = None
    report_store: Any = None
    approval_service: Any = None
    notification_service: Any = None
    notification_chat_id: str = ""
    notification_telegram_enabled: bool = False
    telegram_receiver: Any = None
    ipc_server: Any = None
    approval_expire_task: asyncio.Task | None = None  # type: ignore[type-arg]
    audit_cleanup_task: asyncio.Task | None = None  # type: ignore[type-arg]
    event_log_cleanup_task: asyncio.Task | None = None  # type: ignore[type-arg]
    stop_session_expiry_task: asyncio.Task | None = None  # type: ignore[type-arg]
    stream_retry_task: asyncio.Task | None = None  # type: ignore[type-arg]
    stop_order_manager: Any = None
    _cleanup_tasks: list[str] = field(default_factory=list)


def _account_trading_mode(account: Any) -> TradingMode:
    """Account 의 trading_mode 를 안전하게 추출(미설정 시 VIRTUAL 디폴트)."""
    return getattr(account, "trading_mode", TradingMode.VIRTUAL)


def _flag_exempt_for_account(flag: ReadinessFlag, account: Any) -> bool:
    """면제 매트릭스 적용 — ``account`` 의 (broker_type, trading_mode) 기준."""
    return is_flag_exempt(
        flag,
        broker_type=getattr(account, "broker_type", "test"),
        trading_mode=_account_trading_mode(account),
    )


def _broker_ready_exempt(account: Any) -> bool:
    """broker_ready 면제 계좌(virtual/test)인지 — connect 시도 전 분기."""
    return _flag_exempt_for_account(ReadinessFlag.BROKER, account)


def _broker_not_ready_live(s: Services, account: Any) -> bool:
    """startup connect 에서 broker not_ready 가 된 **비면제(LIVE)** 계좌인지."""
    if s.runtime_readiness is None:
        return False
    if _broker_ready_exempt(account):
        return False
    return not s.runtime_readiness.is_ready(account.account_id, ReadinessFlag.BROKER)


def _mark_runtime_ready(s: Services, account_id: str, flag: ReadinessFlag) -> None:
    """registry ready mark. registry 미주입 환경(partial wiring)에서는 no-op."""
    if s.runtime_readiness is not None:
        s.runtime_readiness.mark_ready(account_id, flag)


def _mark_runtime_not_ready(
    s: Services, account_id: str, flag: ReadinessFlag, reason: str
) -> None:
    """registry not_ready mark. registry 미주입 환경에서는 no-op."""
    if s.runtime_readiness is not None:
        s.runtime_readiness.mark_not_ready(account_id, flag, reason)


_BROKER_PROBLEM = "Broker 연결 실패"
_TREASURY_PROBLEM = "Treasury 잔고 동기화 실패"

_READINESS_ENDINGS = (
    (_BROKER_PROBLEM, "증권사에 다시 연결했습니다."),
    (
        _TREASURY_PROBLEM,
        "잔고 동기화를 다시 시작했습니다. 첫 결과는 아직 확인하지 않았습니다.",
    ),
)


def _remember_readiness_problem(s: Services, account_id: str, title: str) -> None:
    """계좌에 문제를 처음 알린 시각을 적는다(같은 제목이 되풀이되면 그대로)."""
    problems = s.readiness_problems.setdefault(account_id, {})
    problems.setdefault(title, clock.now(UTC))


async def _notify_readiness_recovered(s: Services, account_id: str) -> None:
    """문제를 알렸던 계좌면 기억을 비우고 「계좌 거래 준비 회복」 알림을 낸다."""
    problems = s.readiness_problems.pop(account_id, None)
    if not problems or s.eventbus is None:
        return
    since, now = min(problems.values()), clock.now(UTC)
    since_text, now_text = kst_clock_texts(since, now)
    lines = [
        f"계좌 {account_id}의 거래 준비가 {now_text}에 돌아왔습니다. 문제를 처음 "
        f"알린 시각은 {since_text}이고, 걸린 시간은 {duration_text(now - since)}입니다."
    ]
    lines.extend(
        f"끝난 문제: {title}. {ending}"
        for title, ending in _READINESS_ENDINGS
        if title in problems
    )
    lines.append(
        "킬 스위치나 거래 규칙으로 막힌 주문, 실시간 시세의 끊김은 이것으로 "
        "풀리지 않습니다."
    )
    await s.eventbus.publish(
        NotificationEvent(
            level="info",
            title="계좌 거래 준비 회복",
            message="\n".join(lines),
            category="system",
        )
    )


def _mark_fill_reconcile_global_skip(s: Services, accounts: list[Any]) -> None:
    """전역 fill skip(connected_count==0 등) 시 면제 우선 mark (이중 실패모드 a)."""
    for account in accounts:
        if _flag_exempt_for_account(ReadinessFlag.FILL_RECONCILE, account):
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.FILL_RECONCILE)
        else:
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.FILL_RECONCILE,
                "fill_init_skipped_no_broker",
            )


def _mark_reconcile_global_skip(s: Services, accounts: list[Any]) -> None:
    """전역 reconcile skip 시 면제 우선 mark (이중 실패모드 a)."""
    for account in accounts:
        if _flag_exempt_for_account(ReadinessFlag.RECONCILE, account):
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.RECONCILE)
        else:
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.RECONCILE,
                "reconcile_init_skipped_no_broker",
            )


def _broker_ready_init_accounts(s: Services, accounts: list[Any]) -> list[Any]:
    """후속 broker-backed startup init 에 넘길 계좌 — broker not_ready LIVE 제외."""
    kept: list[Any] = []
    for account in accounts:
        if _broker_not_ready_live(s, account):
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.TREASURY_SYNC,
                "broker_not_ready_startup",
            )
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.FILL_RECONCILE,
                "broker_not_ready_startup",
            )
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.RECONCILE,
                "broker_not_ready_startup",
            )
            logger.info(
                "후속 broker-backed init skip: account=%s — broker not_ready"
                "(treasury/fill/reconcile self-healing 위임)",
                account.account_id,
            )
            continue
        kept.append(account)
    return kept


async def _init_core(s: Services) -> None:
    """Config, Database, EventBus, DynamicConfig, ParquetStore 초기화."""
    if s.config is None:
        s.config = Config.load()
    s.config.validate()

    from ante.core.log import setup_logging

    setup_logging(s.config)
    log_level = s.config.get("system.log_level", "INFO")
    logger.info("Ante 시작")
    legacy = await asyncio.to_thread(s.config.legacy_data_root)
    if legacy is not None:
        logger.warning(
            "데이터 루트가 설정 디렉터리 기준으로 바뀌었다: 새 자리 %s 가 비어 있고"
            " 옛 자리 %s 에 데이터가 있다 — 옛 자리를 계속 쓰려면 system.toml의"
            " [data] path 에 그 절대 경로를 적는다",
            *legacy,
        )

    db_path = str(s.config.resolve_path("db.path", "db/ante.db"))
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    s.db = Database(db_path)
    await s.db.connect()
    logger.info("Database 연결 완료: %s", db_path)

    history_size = s.config.get("eventbus.history_size", 1000)
    s.eventbus = EventBus(history_size=history_size)
    s.event_history = EventHistoryStore(db=s.db)
    await s.event_history.initialize()
    s.eventbus.use(s.event_history.record)
    logger.info("EventBus 초기화 완료 (history_size=%d)", history_size)

    s.dynamic_config = DynamicConfigService(db=s.db, eventbus=s.eventbus)
    await s.dynamic_config.initialize()

    from ante.config.defaults import DEFAULTS
    from ante.config.dynamic import _on_log_level_changed

    category_map = {
        "rule": "trading",
        "risk": "trading",
        "bot": "trading",
        "broker": "trading",
        "notification": "notification",
        "display": "display",
        "system": "system",
    }

    await s.dynamic_config.register_default(
        "system.log_level", log_level, category="system"
    )
    await s.dynamic_config.register_default(
        "display.currency_position", "suffix", category="display"
    )

    for key, value in DEFAULTS.items():
        prefix = key.split(".")[0]
        category = category_map.get(prefix, "system")
        await s.dynamic_config.register_default(key, str(value), category=category)

    s.eventbus.subscribe(ConfigChangedEvent, _on_log_level_changed)
    logger.info("DynamicConfigService 초기화 완료")

    from ante.data import ParquetStore

    s.parquet_store = ParquetStore(base_path=s.config.data_root())


async def _init_services(s: Services) -> None:
    """AuditLogger, MemberService, InstrumentService 초기화."""
    assert s.db is not None
    assert s.eventbus is not None

    from ante.audit import AuditLogger

    s.audit_logger = AuditLogger(db=s.db)
    await s.audit_logger.initialize()

    s.audit_cleanup_task = _start_retention_cleanup(
        "감사 로그", s.audit_logger, s.config.get("audit.retention_days", 90)
    )
    s.event_log_cleanup_task = _start_retention_cleanup(
        "이벤트 로그", s.event_history, s.config.get("db.event_log_retention_days", 30)
    )

    logger.info("AuditLogger 초기화 완료")

    from ante.member import MemberService

    s.member_service = MemberService(db=s.db, eventbus=s.eventbus)
    await s.member_service.initialize()
    logger.info("MemberService 초기화 완료")

    from ante.instrument import InstrumentService

    s.instrument_service = InstrumentService(db=s.db)
    await s.instrument_service.initialize()


async def _init_account(s: Services) -> None:
    """AccountService 초기화. 계좌 없으면 테스트 계좌 자동 생성."""
    assert s.db is not None
    assert s.eventbus is not None

    from ante.account import AccountService

    s.account_service = AccountService(db=s.db, eventbus=s.eventbus)
    await s.account_service.initialize()

    accounts = await s.account_service.list()
    if not accounts:
        try:
            await s.account_service.create_default_test_account()
        except AccountAlreadyExistsError as e:
            raise AccountAlreadyExistsError(
                f"{e} — 삭제되지 않은 계좌가 없어 테스트 계좌를 만들려 했지만 "
                "같은 ID가 삭제 상태로 남아 있습니다. "
                "서버를 끈 상태에서 `ante account create`로 `test`가 아닌 ID의 "
                "계좌를 만든 뒤 다시 기동하세요."
            ) from e
        logger.info("테스트 계좌 자동 생성: account_id=test")

    logger.info("AccountService 초기화 완료")

    await _migrate_is_paper_to_broker_config(s)

    s.account_service.mark_runtime_started()


async def _migrate_is_paper_to_broker_config(s: Services) -> None:
    """system.toml [broker].is_paper를 Account.broker_config으로 1회성 이관한다."""
    legacy_is_paper = s.config.get("broker.is_paper")
    if legacy_is_paper is None:
        return

    accounts = await s.account_service.list()
    migrated: list[str] = []
    for account in accounts:
        if account.broker_type not in ("kis", "kis-domestic"):
            continue
        if "is_paper" in account.broker_config:
            continue
        new_broker_config = {**account.broker_config, "is_paper": legacy_is_paper}
        await s.account_service.update(
            account.account_id, broker_config=new_broker_config
        )
        migrated.append(account.account_id)

    if migrated:
        logger.info(
            "[마이그레이션] system.toml [broker].is_paper=%s → "
            "Account.broker_config으로 이관 완료: %s\n"
            "  system.toml의 [broker].is_paper 설정은 더 이상 사용되지 않습니다. "
            "제거해도 안전합니다.",
            legacy_is_paper,
            ", ".join(migrated),
        )


def _subscribe_order_tracker(eventbus: Any, order_tracker: Any) -> None:
    """OrderTracker 를 주문 lifecycle 이벤트에 구독시킨다."""
    from ante.eventbus.events import (
        OrderCancelledEvent,
        OrderFailedEvent,
        OrderRejectedEvent,
        OrderSubmittedEvent,
    )

    async def _on_submitted(event: object) -> None:
        if not isinstance(event, OrderSubmittedEvent):
            return
        await order_tracker.open_submitted(event)

    async def _on_terminal(event: object) -> None:
        if isinstance(event, OrderCancelledEvent):
            status = "cancelled"
        elif isinstance(event, OrderRejectedEvent):
            status = "rejected"
        elif isinstance(event, OrderFailedEvent):
            status = "failed"
        else:
            return
        if not event.order_id:
            return
        await order_tracker.mark_terminal(event.order_id, status)

    eventbus.subscribe(OrderSubmittedEvent, _on_submitted, priority=5)
    eventbus.subscribe(OrderCancelledEvent, _on_terminal, priority=5)
    eventbus.subscribe(OrderRejectedEvent, _on_terminal, priority=5)
    eventbus.subscribe(OrderFailedEvent, _on_terminal, priority=5)


async def _init_trading(s: Services) -> None:
    """Strategy, Trade, TreasuryManager, RuleEngineManager, BotManager."""
    assert s.db is not None
    assert s.eventbus is not None

    from ante.strategy import StrategyRegistry

    s.strategy_registry = StrategyRegistry(db=s.db)
    await s.strategy_registry.initialize()
    await s.strategy_registry.pin_legacy_records(
        s.config.resolve_path("db.path", "db/ante.db")
    )
    logger.info("StrategyRegistry 초기화 완료")

    from ante.trade import (
        PerformanceTracker,
        PositionHistory,
        TradeRecorder,
        TradeService,
    )

    s.position_history = PositionHistory(db=s.db)
    await s.position_history.initialize()

    s.trade_recorder = TradeRecorder(
        db=s.db,
        position_history=s.position_history,
        instrument_service=s.instrument_service,
    )
    await s.trade_recorder.initialize()
    s.trade_recorder.subscribe(s.eventbus)

    from ante.trade import (
        FillApplier,
        FillOutbox,
        FillOutboxPublisher,
        OrderTracker,
    )

    s.fill_outbox = FillOutbox(db=s.db)
    s.order_tracker = OrderTracker(db=s.db, outbox=s.fill_outbox)
    await s.order_tracker.initialize()
    await s.fill_outbox.initialize()
    s.fill_outbox_publisher = FillOutboxPublisher(
        outbox=s.fill_outbox,
        eventbus=s.eventbus,
    )
    s.fill_applier = FillApplier(
        db=s.db,
        order_tracker=s.order_tracker,
        position_history=s.position_history,
        eventbus=s.eventbus,
        outbox=s.fill_outbox,
        publisher=s.fill_outbox_publisher,
    )
    _subscribe_order_tracker(s.eventbus, s.order_tracker)
    logger.info("OrderTracker / FillApplier / FillOutbox 초기화 완료")

    s.performance_tracker = PerformanceTracker(db=s.db)

    s.trade_service = TradeService(
        recorder=s.trade_recorder,
        position_history=s.position_history,
        performance=s.performance_tracker,
    )
    logger.info("Trade 모듈 초기화 완료")

    from ante.treasury import TreasuryManager

    s.treasury_manager = TreasuryManager(
        db=s.db,
        eventbus=s.eventbus,
        order_tracker=s.order_tracker,
        runtime_readiness=s.runtime_readiness,
    )
    accounts = await s.account_service.list()
    await s.treasury_manager.initialize_all(accounts)
    logger.info("TreasuryManager 초기화 완료: %d개 계좌", len(accounts))

    from ante.rule import RuleEngineManager

    s.rule_engine_manager = RuleEngineManager(
        eventbus=s.eventbus,
        account_service=s.account_service,
        treasury_manager=s.treasury_manager,
        trade_service=s.trade_service,
        order_tracker=s.order_tracker,
        instrument_service=s.instrument_service,
        runtime_readiness=s.runtime_readiness,
    )
    await s.rule_engine_manager.initialize_all(
        accounts, config=s.config, dynamic_config=s.dynamic_config
    )
    await s.rule_engine_manager.load_stored_strategy_rules(s.dynamic_config)
    logger.info("RuleEngineManager 초기화 완료: %d개 계좌", len(accounts))

    from ante.bot import BotManager
    from ante.bot.providers.virtual import VirtualExecutor
    from ante.bot.signal_key import SignalKeyManager
    from ante.strategy.snapshot import StrategySnapshot

    s.virtual_executor = VirtualExecutor(
        eventbus=s.eventbus,
        gateway=None,
        runtime_readiness=s.runtime_readiness,
        account_service=s.account_service,
        fill_applier=s.fill_applier,
    )
    s.virtual_executor.subscribe()

    strategies_dir = s.config.strategy_dir()
    s.strategy_snapshot = StrategySnapshot(strategies_dir)

    signal_key_manager = SignalKeyManager(db=s.db)
    await signal_key_manager.initialize()

    from ante.bot.signal_channel_registry import SignalChannelRegistry

    s.signal_channel_registry = SignalChannelRegistry()

    s.bot_manager = BotManager(
        eventbus=s.eventbus,
        db=s.db,
        context_factory=None,
        snapshot=s.strategy_snapshot,
        account_service=s.account_service,
        treasury_manager=s.treasury_manager,
        signal_key_manager=signal_key_manager,
        signal_channel_registry=s.signal_channel_registry,
        order_tracker=s.order_tracker,
    )
    await s.bot_manager.initialize()

    _wire_bot_status_checkers(s.treasury_manager, s.bot_manager)

    logger.info("BotManager 초기화 완료")


def _wire_bot_status_checkers(treasury_manager: Any, bot_manager: Any) -> None:
    """Treasury 마다 그 계좌로 묶은 상태 확인 콜백을 잇는다."""
    for treasury in treasury_manager.list_all():
        treasury.set_bot_status_checker(
            partial(_treasury_bot_status, bot_manager, treasury.account_id)
        )


def _treasury_bot_status(bot_manager: Any, account_id: str, bot_id: str) -> str:
    """Treasury의 상태 확인 콜백: 없거나 다른 계좌의 봇은 예외, 삭제 중은 그 표지."""
    if require_budget_target(
        bot_manager, bot_id, account_id, context="treasury.bot_status_checker"
    ):
        return BOT_DELETING_STATUS
    return str(bot_manager.get_bot(bot_id).status)


def _connect_failure_reason(exc: BaseException, default: str) -> str:
    """connect 실패 예외에서 readiness reason 을 구조적으로 도출 (T6)."""
    code = getattr(exc, "error_code", None)
    if code:
        return str(code)
    return default


async def _get_broker_with_auth_retry(account_service: Any, account_id: str) -> Any:
    """get_broker(account_id) 를 EGW00133 흡수용 bounded retry 로 감싼다 (T4 c)."""
    from datetime import UTC

    from ante.broker.exceptions import TokenRateLimitError
    from ante.broker.kis import (
        DEFAULT_MAX_RETRIES_AUTH,
        TOKEN_AUTH_BACKOFF_SECONDS,
    )

    attempt = 0
    while True:
        try:
            return await account_service.get_broker(account_id)
        except TokenRateLimitError as e:
            if attempt >= DEFAULT_MAX_RETRIES_AUTH:
                raise
            attempt += 1
            cooldown_until = getattr(e, "cooldown_until", None)
            if cooldown_until is not None:
                remaining = (cooldown_until - clock.now(UTC)).total_seconds()
                sleep_seconds = max(0.0, remaining)
            else:
                sleep_seconds = TOKEN_AUTH_BACKOFF_SECONDS
            logger.warning(
                "Broker connect EGW00133(토큰 발급 빈도 제한) — %.0f초(잔여 cooldown) "
                "후 재시도 %d/%d",
                sleep_seconds,
                attempt,
                DEFAULT_MAX_RETRIES_AUTH,
            )
            await asyncio.sleep(sleep_seconds)


async def _init_gateway(s: Services) -> None:
    """APIGateway(account_service 주입), StreamIntegration, 종목 동기화."""
    assert s.eventbus is not None

    from ante.gateway import APIGateway
    from ante.gateway.stop_order import StopOrderManager

    stop_order_manager = StopOrderManager(eventbus=s.eventbus)
    stop_order_manager.start()

    s.stop_order_manager = stop_order_manager
    if s.bot_manager is not None:
        s.bot_manager.set_stop_order_manager(stop_order_manager)
    s.stop_session_expiry_task = asyncio.create_task(
        _stop_session_expiry_loop(stop_order_manager),
        name="stop-session-expiry",
    )
    logger.info("스탑 주문 세션 만료 스케줄러 시작 (주기: 60초)")

    s.api_gateway = APIGateway(
        account_service=s.account_service,
        eventbus=s.eventbus,
        stop_order_manager=stop_order_manager,
        order_tracker=s.order_tracker,
        runtime_readiness=s.runtime_readiness,
        bot_gate=s.bot_manager,
    )
    if s.bot_manager is not None:
        s.bot_manager.set_pending_submits(s.api_gateway.pending_submits)
    s.api_gateway.start()
    logger.info("APIGateway 시작 완료")

    accounts = await s.account_service.list()
    connected_count = 0
    for account in accounts:
        if _broker_ready_exempt(account):
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.BROKER)
            continue
        try:
            await _get_broker_with_auth_retry(s.account_service, account.account_id)
            connected_count += 1
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.BROKER)
            logger.info(
                "Broker 연결: account=%s, type=%s",
                account.account_id,
                account.broker_type,
            )
        except Exception as e:
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.BROKER,
                _connect_failure_reason(e, "connect_failed"),
            )
            logger.warning(
                "Broker 연결 실패: account=%s — 건너뜀",
                account.account_id,
                exc_info=True,
            )
            from ante.eventbus.events import NotificationEvent

            if s.eventbus is not None:
                _remember_readiness_problem(s, account.account_id, _BROKER_PROBLEM)
                await s.eventbus.publish(
                    NotificationEvent(
                        level="error",
                        title=_BROKER_PROBLEM,
                        message=(
                            f"계좌 {account.account_id} 브로커 연결에 실패했습니다."
                            " 주문 실행이 불가능할 수 있습니다."
                        ),
                        category="system",
                    )
                )
    if connected_count:
        logger.info("Broker 연결 완료: %d/%d개 계좌", connected_count, len(accounts))

    for account in accounts:
        if _broker_ready_exempt(account):
            continue
        if _broker_not_ready_live(s, account):
            logger.info(
                "StreamIntegration 초기화 skip: account=%s — broker not_ready"
                "(증권사 회복 뒤 시세 연동 재시도 태스크가 세운다)",
                account.account_id,
            )
            await _publish_stream_failure(s, account.account_id, broker_down=True)
            continue
        if not await _start_account_stream(s, account, stop_order_manager):
            await _publish_stream_failure(s, account.account_id, broker_down=False)

    if connected_count:
        await _sync_instruments(s, accounts)
    else:
        logger.info(
            "종목 동기화 skip: 연결된 증권사 계좌 없음 — "
            "이번 기동에서는 종목 마스터를 받지 않는다"
        )

    _init_context_factory(s)

    if s.api_gateway is not None:
        gateway = s.api_gateway
        for account in accounts:

            def _make_resolver(account_id: str) -> Callable[[str], Awaitable[float]]:
                async def _resolver(symbol: str) -> float:
                    return cast(
                        "float",
                        await gateway.get_current_price(symbol, account_id=account_id),
                    )

                return _resolver

            if s.treasury_manager is not None:
                try:
                    s.treasury_manager.set_order_reserve_price_resolver(
                        account.account_id, _make_resolver(account.account_id)
                    )
                except KeyError:
                    logger.debug(
                        "Treasury 미등록 계좌 — order_reserve_price_resolver "
                        "주입 생략: %s",
                        account.account_id,
                    )
            if s.rule_engine_manager is not None:
                try:
                    s.rule_engine_manager.set_market_price_resolver(
                        account.account_id, _make_resolver(account.account_id)
                    )
                except KeyError:
                    logger.debug(
                        "RuleEngine 미등록 계좌 — 시장가 시세 조회 주입 생략: %s",
                        account.account_id,
                    )

    broker_init_accounts = _broker_ready_init_accounts(s, accounts)

    await _init_treasury_sync(s, broker_init_accounts)

    if connected_count and s.fill_applier and s.order_tracker:
        await _init_fill_recovery_schedulers(s, broker_init_accounts)
    else:
        _mark_fill_reconcile_global_skip(s, accounts)

    if s.fill_outbox_publisher:
        await _init_fill_outbox_publisher(s)

    if connected_count and s.trade_service:
        await _init_reconcile_scheduler(s)
    else:
        _mark_reconcile_global_skip(s, accounts)

    _start_readiness_self_healing(s, accounts)
    _start_stream_retry(s, accounts)

    if s.performance_tracker and s.trade_recorder and s.position_history:
        await _init_daily_report_scheduler(s)


async def _init_fill_recovery_schedulers(s: Services, accounts: list[Any]) -> None:
    """FillReconcileScheduler 생성 + 기동 카치업(barrier) + 주기 폴 시작."""
    s.fill_catch_up_failed_accounts.clear()
    for account in accounts:
        if _flag_exempt_for_account(ReadinessFlag.FILL_RECONCILE, account):
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.FILL_RECONCILE)
            continue
        await _register_fill_scheduler_for_account(s, account)

    if s.fill_schedulers:
        logger.info(
            "FillReconcileScheduler 시작 완료: 계좌 %d개 (%s)",
            len(s.fill_schedulers),
            ", ".join(s.fill_schedulers),
        )


async def _register_fill_scheduler_for_account(s: Services, account: Any) -> bool:
    """계좌 하나의 FillReconcileScheduler (재)등록. ``catch_up_once`` 성공 여부 반환."""
    from ante.broker.fill_scheduler import FillReconcileScheduler

    account_id = account.account_id

    fallback_enabled = (
        bool(s.config.get("system.fill_position_fallback_enabled", True))
        if s.config is not None
        else True
    )

    try:
        broker = await s.account_service.get_broker(account_id)
    except Exception:
        _mark_runtime_not_ready(
            s, account_id, ReadinessFlag.FILL_RECONCILE, "get_broker_failed"
        )
        return False

    existing = s.fill_schedulers.pop(account_id, None)
    if existing is not None:
        try:
            await existing.stop()
        except Exception:
            logger.warning(
                "기존 FillReconcileScheduler 정리 실패(재등록): account=%s",
                account_id,
                exc_info=True,
            )

    scheduler = FillReconcileScheduler(
        broker=broker,
        order_tracker=s.order_tracker,
        fill_applier=s.fill_applier,
        account_id=account_id,
        trade_service=s.trade_service,
        eventbus=s.eventbus,
        fallback_enabled=fallback_enabled,
        instrument_service=s.instrument_service,
    )
    result = await scheduler.catch_up_once()
    if not result.succeeded:
        s.fill_catch_up_failed_accounts.add(account_id)
        logger.warning(
            "기동 체결 카치업 미성공: account=%s — reconcile external-buy "
            "분류를 연기한다(barrier 유지)",
            account_id,
        )
    else:
        s.fill_catch_up_failed_accounts.discard(account_id)
        if result.applied:
            logger.info(
                "기동 체결 카치업: account=%s, %d건 반영",
                account_id,
                result.applied,
            )
    await scheduler.start()
    s.fill_schedulers[account_id] = scheduler

    if result.succeeded:
        _mark_runtime_ready(s, account_id, ReadinessFlag.FILL_RECONCILE)
    else:
        _mark_runtime_not_ready(
            s, account_id, ReadinessFlag.FILL_RECONCILE, "catch_up_poll_failed"
        )
    return result.succeeded


async def _init_fill_outbox_publisher(s: Services) -> None:
    """FillOutboxPublisher 기동 재전달(catch_up) + 주기 드레인 루프 시작."""
    publisher = s.fill_outbox_publisher
    if publisher is None:
        return
    redelivered = await publisher.catch_up_once()
    if redelivered:
        logger.info("기동 outbox 재전달: %d건", redelivered)
    await publisher.start()
    logger.info("FillOutboxPublisher 시작 완료")


async def _init_reconcile_scheduler(s: Services) -> None:
    """ReconcileScheduler 생성 및 시작."""
    assert s.eventbus is not None

    from ante.trade.reconciler import PositionReconciler

    reconcile_config = s.config.get("reconcile", {})
    if not isinstance(reconcile_config, dict):
        reconcile_config = {}

    accounts = await s.account_service.list()

    enabled = reconcile_config.get("enabled", True)
    if not enabled:
        logger.info("ReconcileScheduler 비활성화 (reconcile.enabled=false)")
        for account in accounts:
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.RECONCILE)
        return

    interval = reconcile_config.get("interval_seconds", 1800)

    reconciler = PositionReconciler(
        trade_service=s.trade_service,
        eventbus=s.eventbus,
        order_tracker=s.order_tracker,
        instrument_service=s.instrument_service,
    )

    started: list[str] = []
    for account in accounts:
        if _flag_exempt_for_account(ReadinessFlag.RECONCILE, account):
            _mark_runtime_ready(s, account.account_id, ReadinessFlag.RECONCILE)
            continue
        if _broker_not_ready_live(s, account):
            continue
        if await _register_reconcile_scheduler_for_account(
            s, account, reconciler, interval
        ):
            started.append(account.account_id)

    if not started:
        logger.info("ReconcileScheduler 건너뜀 — 연결된 Broker 없음")
        return

    logger.info(
        "ReconcileScheduler 시작 완료: 계좌 %d개 (%s, 주기: %d초)",
        len(started),
        ", ".join(started),
        interval,
    )


def _build_reconciler(s: Services) -> Any:
    """PositionReconciler 1개 생성 (startup + self-healing 공용)."""
    assert s.eventbus is not None
    from ante.trade.reconciler import PositionReconciler

    return PositionReconciler(
        trade_service=s.trade_service,
        eventbus=s.eventbus,
        order_tracker=s.order_tracker,
        instrument_service=s.instrument_service,
    )


async def _register_reconcile_scheduler_for_account(
    s: Services, account: Any, reconciler: Any, interval: int
) -> bool:
    """단일 LIVE 계좌의 ReconcileScheduler 등록 (startup + self-healing 공용)."""
    assert s.eventbus is not None
    from ante.bot.reconcile_scheduler import ReconcileScheduler

    account_id = account.account_id
    try:
        broker = await s.account_service.get_broker(account_id)
    except Exception:
        _mark_runtime_not_ready(
            s, account_id, ReadinessFlag.RECONCILE, "get_broker_failed"
        )
        return False

    skip_initial_external_buy = account_id in s.fill_catch_up_failed_accounts

    existing = s.reconcile_schedulers.pop(account_id, None)
    if existing is not None:
        try:
            await existing.stop()
        except Exception:
            logger.warning(
                "기존 ReconcileScheduler 정리 실패(재등록): account=%s",
                account_id,
                exc_info=True,
            )

    scheduler = ReconcileScheduler(
        reconciler=reconciler,
        broker=broker,
        bot_manager=s.bot_manager,
        eventbus=s.eventbus,
        broker_account_id=account_id,
        interval_seconds=interval,
        skip_initial_external_buy=skip_initial_external_buy,
    )
    try:
        await scheduler.start()
    except Exception:
        logger.warning(
            "ReconcileScheduler 시작 실패: account=%s",
            account_id,
            exc_info=True,
        )
        _mark_runtime_not_ready(
            s, account_id, ReadinessFlag.RECONCILE, "scheduler_start_failed"
        )
        return False
    s.reconcile_schedulers[account_id] = scheduler
    _mark_runtime_ready(s, account_id, ReadinessFlag.RECONCILE)
    return True


def _self_healing_targets(accounts: list[Any]) -> list[Any]:
    """self-healing 대상 — **전 계좌**."""
    return list(accounts)


def _start_readiness_self_healing(s: Services, accounts: list[Any]) -> None:
    """self-healing background retry loop 시작 (startup init 완료 후)."""
    if s.readiness_self_healing_task is not None:
        return
    targets = _self_healing_targets(accounts)
    if not targets:
        return
    s.readiness_self_healing_task = asyncio.create_task(
        _readiness_self_healing_loop(s, targets),
        name="readiness-self-healing",
    )
    logger.info("Readiness self-healing loop 시작: 대상 계좌 %d개", len(targets))


async def _self_healing_recover_account(s: Services, account: Any) -> bool:
    """단일 계좌의 1회 회복 시도. 반환은 active_trading_ready(registry 없으면 True)."""
    account_id = account.account_id

    if s.runtime_readiness is None:
        return True

    broker_exempt = is_flag_exempt(
        ReadinessFlag.BROKER,
        broker_type=account.broker_type,
        trading_mode=account.trading_mode,
    )
    broker_just_recovered = False
    if not broker_exempt and not s.runtime_readiness.is_ready(
        account_id, ReadinessFlag.BROKER
    ):
        try:
            broker = await s.account_service.get_broker(account_id)
            await broker.connect()
        except Exception as e:
            _mark_runtime_not_ready(
                s,
                account_id,
                ReadinessFlag.BROKER,
                _connect_failure_reason(e, "reconnect_failed"),
            )
            from ante.broker.exceptions import TokenRateLimitError

            if isinstance(e, TokenRateLimitError):
                raise
            return False
        broker_just_recovered = True

    fill_exempt = is_flag_exempt(
        ReadinessFlag.FILL_RECONCILE,
        broker_type=account.broker_type,
        trading_mode=account.trading_mode,
    )
    fill_needs_register = broker_just_recovered or not s.runtime_readiness.is_ready(
        account_id, ReadinessFlag.FILL_RECONCILE
    )
    if (
        not fill_exempt
        and fill_needs_register
        and s.fill_applier is not None
        and s.order_tracker is not None
    ):
        await _register_fill_scheduler_for_account(s, account)
    reconcile_exempt = is_flag_exempt(
        ReadinessFlag.RECONCILE,
        broker_type=account.broker_type,
        trading_mode=account.trading_mode,
    )
    reconcile_needs_register = (
        broker_just_recovered
        or not s.runtime_readiness.is_ready(account_id, ReadinessFlag.RECONCILE)
    )
    if (
        not reconcile_exempt
        and reconcile_needs_register
        and s.trade_service is not None
    ):
        reconcile_enabled = True
        interval = 1800
        if s.config is not None:
            reconcile_config = s.config.get("reconcile", {})
            if isinstance(reconcile_config, dict):
                reconcile_enabled = reconcile_config.get("enabled", True)
                interval = reconcile_config.get("interval_seconds", 1800)
        if reconcile_enabled:
            reconciler = _build_reconciler(s)
            await _register_reconcile_scheduler_for_account(
                s, account, reconciler, interval
            )
        else:
            _mark_runtime_ready(s, account_id, ReadinessFlag.RECONCILE)
    if broker_just_recovered or not s.runtime_readiness.is_ready(
        account_id, ReadinessFlag.TREASURY_SYNC
    ):
        await _init_treasury_sync(s, [account])
    if broker_just_recovered:
        _mark_runtime_ready(s, account_id, ReadinessFlag.BROKER)
        logger.info("Readiness self-healing: broker 회복 — account=%s", account_id)
    ready = s.runtime_readiness.active_trading_ready(
        account_id,
        broker_type=account.broker_type,
        trading_mode=account.trading_mode,
    )
    if ready:
        await _notify_readiness_recovered(s, account_id)
    return ready


async def _readiness_self_healing_loop(s: Services, targets: list[Any]) -> None:
    """active_trading_ready 가 아닌 대상 계좌를 무기한 재시도하는 background loop."""
    interval = 60
    max_per_burst = 5
    backoff_base = 5
    backoff_max = 60
    if s.config is not None:
        interval = s.config.get("readiness.self_healing_interval_seconds", 60)
        max_per_burst = int(
            s.config.get("readiness.self_healing_max_attempts_per_burst", 5)
        )
        backoff_base = s.config.get("readiness.self_healing_backoff_base_seconds", 5)
        backoff_max = s.config.get("readiness.self_healing_backoff_max_seconds", 60)

    try:
        while True:
            pending = [
                a
                for a in targets
                if s.runtime_readiness is not None
                and not s.runtime_readiness.active_trading_ready(
                    a.account_id,
                    broker_type=a.broker_type,
                    trading_mode=a.trading_mode,
                )
            ]
            from ante.broker.exceptions import TokenRateLimitError

            for account in pending:
                for attempt in range(max_per_burst):
                    try:
                        recovered = await _self_healing_recover_account(s, account)
                    except asyncio.CancelledError:
                        raise
                    except TokenRateLimitError:
                        logger.info(
                            "Readiness self-healing EGW00133 — account=%s, "
                            "다음 interval(%ds)에 위임(burst break)",
                            account.account_id,
                            interval,
                        )
                        break
                    except Exception:
                        logger.exception(
                            "Readiness self-healing 회복 예외 — account=%s (루프 유지)",
                            account.account_id,
                        )
                        recovered = False
                    if recovered:
                        break
                    if attempt < max_per_burst - 1:
                        await asyncio.sleep(
                            min(backoff_base * (2**attempt), backoff_max)
                        )
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("Readiness self-healing loop 취소(shutdown)")
        raise


async def _init_daily_report_scheduler(s: Services) -> None:
    """삭제되지 않은 계좌마다 DailyReportScheduler를 만들어 시작한다."""
    from ante.trade.daily_report import (
        DailyReportScheduler,
        compute_report_time,
    )

    assert s.eventbus is not None
    accounts = await s.account_service.list() if s.account_service else []
    for account in accounts:
        account_id = account.account_id
        treasury = None
        if s.treasury_manager:
            try:
                treasury = s.treasury_manager.get(account_id)
            except KeyError:
                logger.warning("Treasury not found for account_id=%s", account_id)
        try:
            scheduler = DailyReportScheduler(
                performance_tracker=s.performance_tracker,
                trade_recorder=s.trade_recorder,
                position_history=s.position_history,
                eventbus=s.eventbus,
                account_id=account_id,
                report_time=compute_report_time(account.trading_hours_end),
                currency=account.currency,
                treasury=treasury,
            )
            await scheduler.start()
        except Exception:
            logger.exception(
                "DailyReportScheduler 시작 실패 — 이 계좌의 일일 보고를 건너뛴다: "
                "account=%s",
                account_id,
            )
            continue
        s.daily_report_schedulers[account_id] = scheduler
        logger.info(
            "DailyReportScheduler 시작 완료 (account=%s, currency=%s)",
            account_id,
            account.currency,
        )


async def _init_stream_integration(
    s: Services,
    broker_config: dict[str, Any],
    stop_order_manager: Any,
    *,
    account_id: str,
    websocket_url: str,
    gateway: Any = None,
) -> None:
    """StreamIntegration 시작. 성공하면 stream_integrations[account_id] 에 등록한다."""
    assert s.eventbus is not None
    from ante.account.scoping import require_account_id

    require_account_id(account_id, context="main._init_stream_integration")

    from ante.broker.kis_stream import KISStreamClient
    from ante.gateway.stream_integration import StreamIntegration

    stream_client = KISStreamClient(
        websocket_url=websocket_url,
        app_key=broker_config.get("app_key", ""),
        app_secret=broker_config.get("app_secret", ""),
        eventbus=s.eventbus,
        account_id=account_id,
    )

    integration = StreamIntegration(
        stream_client=stream_client,
        cache=s.api_gateway._cache,
        eventbus=s.eventbus,
        account_id=account_id,
        stop_order_manager=stop_order_manager,
        gateway=gateway,
        fill_applier=s.fill_applier,
        down_since=s.stream_down_since.get(account_id),
    )

    await integration.start()
    s.stream_integrations[account_id] = integration
    logger.info(
        "StreamIntegration 시작 완료 (account=%s, url=%s)",
        account_id,
        websocket_url,
    )


async def _start_account_stream(
    s: Services, account: Any, stop_order_manager: Any
) -> bool:
    """캐시된 어댑터로 계좌의 시세 연동을 세운다(등록돼 있으면 그대로); 실패면 거짓."""
    account_id = account.account_id
    if account_id in s.stream_integrations:
        return True
    try:
        broker = await s.account_service.get_cached_broker(account_id)
        if broker is None or broker.websocket_url is None:
            logger.debug("StreamIntegration 대상 아님: account=%s", account_id)
            return True
        broker_config = {**account.credentials, **account.broker_config}
        await _init_stream_integration(
            s,
            broker_config,
            stop_order_manager,
            account_id=account_id,
            websocket_url=broker.websocket_url,
            gateway=(
                s.api_gateway if getattr(broker, "is_paper", True) is False else None
            ),
        )
    except Exception:
        logger.warning(
            "StreamIntegration 초기화 실패: account=%s", account_id, exc_info=True
        )
        return False
    return True


async def _publish_stream_failure(
    s: Services, account_id: str, *, broker_down: bool
) -> None:
    """기동 때 시세 연동이 서지 못한 계좌의 「실시간 시세 연결 실패」 알림."""
    from ante.eventbus.events import NotificationEvent

    if s.eventbus is None:
        return
    if broker_down:
        cause = "증권사 연결 실패로 실시간 시세 연동을 시작하지 못했습니다."
        retry = "증권사 연결이 회복된 뒤 1분마다 다시 시도합니다."
    else:
        cause = "실시간 시세 연동을 시작하지 못했습니다."
        retry = "1분마다 다시 시도합니다."
    s.stream_down_since[account_id] = clock.now(UTC)
    await s.eventbus.publish(
        NotificationEvent(
            level="error",
            title="실시간 시세 연결 실패",
            message=(
                f"계좌 {account_id} {cause}"
                f" 회복 전까지 이 계좌의 스탑 주문은 발동하지 않습니다. {retry}"
            ),
            category="system",
        )
    )


def _start_stream_retry(s: Services, accounts: list[Any]) -> None:
    """비면제 계좌의 시세 연동 재시도 태스크를 띄운다(이미 떠 있으면 그대로)."""
    if s.stream_retry_task is not None:
        return
    targets = [a for a in accounts if not _broker_ready_exempt(a)]
    if not targets:
        return
    s.stream_retry_task = asyncio.create_task(
        _stream_retry_loop(s, targets), name="stream-integration-retry"
    )
    logger.info(
        "시세 연동 재시도 태스크 시작: 대상 계좌 %d개 (주기: %.0f초)",
        len(targets),
        STREAM_RETRY_INTERVAL_SECONDS,
    )


async def _stream_retry_loop(s: Services, accounts: list[Any]) -> None:
    """``STREAM_RETRY_INTERVAL_SECONDS`` 마다 서지 못한 시세 연동을 다시 세운다."""
    while True:
        await asyncio.sleep(STREAM_RETRY_INTERVAL_SECONDS)
        await _retry_stream_integrations(s, accounts)


async def _retry_stream_integrations(s: Services, accounts: list[Any]) -> None:
    """증권사가 준비된 계좌마다 시세 연동을 한 번 세워 본다."""
    for account in accounts:
        if _broker_not_ready_live(s, account):
            continue
        was_registered = account.account_id in s.stream_integrations
        await _start_account_stream(s, account, s.stop_order_manager)
        if not was_registered and account.account_id in s.stream_integrations:
            logger.info("시세 연동 회복: account=%s", account.account_id)


async def _sync_instruments(s: Services, accounts: list[Any]) -> None:
    """종목 마스터 동기화(면제·not_ready LIVE 계좌와 동기화한 exchange 는 건너뜀)."""
    synced_exchanges: set[str] = set()
    for account in accounts:
        if _broker_ready_exempt(account):
            continue
        if _broker_not_ready_live(s, account):
            logger.info(
                "종목 동기화 skip: account=%s — broker not_ready"
                "(자가 회복은 종목 마스터를 받지 않는다 — 서버는 기동 때만 받는다)",
                account.account_id,
            )
            continue
        if account.exchange in synced_exchanges:
            continue
        try:
            broker = await s.account_service.get_broker(account.account_id)
            raw_instruments = await broker.get_instruments()
            if not raw_instruments:
                continue
            from ante.instrument.models import Instrument

            instruments_to_upsert = [
                Instrument(
                    symbol=item["symbol"],
                    exchange=account.exchange,
                    name=item.get("name", ""),
                    name_en=item.get("name_en", ""),
                    instrument_type=item.get("instrument_type", ""),
                    listed=item.get("listed", True),
                )
                for item in raw_instruments
            ]
            count = await s.instrument_service.bulk_upsert(instruments_to_upsert)
            synced_exchanges.add(account.exchange)
            logger.info(
                "종목 동기화 완료: account=%s, exchange=%s, %d건 갱신",
                account.account_id,
                account.exchange,
                count,
            )
        except Exception:
            logger.warning(
                "종목 동기화 실패: account=%s — 다음 계좌 시도",
                account.account_id,
                exc_info=True,
            )
    if not synced_exchanges:
        logger.warning("종목 동기화 실패 — 기존 캐시 데이터로 운영")


def _init_context_factory(s: Services) -> None:
    """StrategyContextFactory 완성 (Gateway 연결 이후)."""
    from ante.bot import StrategyContextFactory

    if s.api_gateway:
        s.virtual_executor._gateway = s.api_gateway

    if not s.data_provider:
        s.data_provider = _NullDataProvider()

    context_factory = StrategyContextFactory(
        data_provider=s.data_provider,
        account_service=s.account_service,
        live_portfolio=s.live_portfolio,
        virtual_executor=s.virtual_executor,
        treasury_manager=s.treasury_manager,
        position_history=s.position_history,
        api_gateway=s.api_gateway,
        parquet_store=s.parquet_store,
        order_tracker=s.order_tracker,
        trade_recorder=s.trade_recorder,
    )
    s.bot_manager._context_factory = context_factory
    logger.info("StrategyContextFactory 설정 완료")


class _NullDataProvider:
    """API gateway 가 없는 환경에서 사용되는 no-op
    DataProvider. strategy 인터페이스 호환을 위해 빈 결과를 반환한다."""

    async def get_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1d",
        limit: int = 100,
    ) -> Any:
        import polars as pl

        return pl.DataFrame(
            schema={
                "timestamp": pl.Float64,
                "open": pl.Float64,
                "high": pl.Float64,
                "low": pl.Float64,
                "close": pl.Float64,
                "volume": pl.Float64,
            }
        )

    async def get_current_price(self, symbol: str) -> float:
        return 0.0

    async def get_indicator(
        self,
        symbol: str,
        indicator: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {}


async def _init_treasury_sync(s: Services, accounts: list[Any]) -> None:
    """각 계좌의 Treasury 잔고 동기화 시작 (Broker 연결 이후)."""
    sync_interval = s.config.get("treasury.sync_interval_seconds", 300)

    for account in accounts:
        try:
            treasury = s.treasury_manager.get(account.account_id)
            await treasury.stop_sync()
            trading_mode = getattr(account, "trading_mode", TradingMode.VIRTUAL)
            is_virtual = trading_mode == TradingMode.VIRTUAL

            if is_virtual:
                price_resolver = None
                if s.api_gateway:
                    gateway = s.api_gateway
                    bound_account_id = account.account_id

                    async def _resolve_price(
                        symbol: str, _account_id: str = bound_account_id
                    ) -> float:
                        return cast(
                            "float",
                            await gateway.get_current_price(
                                symbol, account_id=_account_id
                            ),
                        )

                    price_resolver = _resolve_price

                treasury.start_sync(
                    broker=None,
                    position_history=s.position_history,
                    interval_seconds=sync_interval,
                    trading_mode="virtual",
                    price_resolver=price_resolver,
                )
                _mark_runtime_ready(s, account.account_id, ReadinessFlag.TREASURY_SYNC)
                logger.info(
                    "Treasury Virtual 동기화 시작: account=%s (주기: %d초)",
                    account.account_id,
                    sync_interval,
                )
            else:
                broker = await s.account_service.get_broker(account.account_id)

                account_no = getattr(broker, "account_no", "")
                is_paper = getattr(broker, "is_paper", False)
                formatted_account = (
                    f"{account_no[:8]}-{account_no[8:]}"
                    if len(account_no) >= 10
                    else account_no
                )
                treasury.set_account_info(
                    account_number=formatted_account,
                    is_demo_trading=is_paper,
                )

                treasury.start_sync(
                    broker=broker,
                    position_history=s.position_history,
                    interval_seconds=sync_interval,
                    trading_mode="live",
                )
                _mark_runtime_ready(s, account.account_id, ReadinessFlag.TREASURY_SYNC)
                logger.info(
                    "Treasury Live 동기화 시작: account=%s (주기: %d초)",
                    account.account_id,
                    sync_interval,
                )
        except Exception:
            _mark_runtime_not_ready(
                s,
                account.account_id,
                ReadinessFlag.TREASURY_SYNC,
                "treasury_sync_failed",
            )
            logger.warning(
                "Treasury 동기화 시작 실패: account=%s — 건너뜀",
                account.account_id,
                exc_info=True,
            )
            from ante.eventbus.events import NotificationEvent

            if s.eventbus is not None:
                _remember_readiness_problem(s, account.account_id, _TREASURY_PROBLEM)
                await s.eventbus.publish(
                    NotificationEvent(
                        level="error",
                        title=_TREASURY_PROBLEM,
                        message=(
                            f"계좌 {account.account_id} Treasury 잔고 동기화에"
                            " 실패했습니다. 봇 운영 시 잔고 불일치가"
                            " 발생할 수 있습니다."
                        ),
                        category="system",
                    )
                )


async def _restore_bots(s: Services) -> None:
    """DB의 봇을 시작하지 않은 채 메모리로 복원한다(봇 관리자가 없으면 건너뜀)."""
    if s.bot_manager is None:
        return
    await s.bot_manager.restore_bots()


async def _init_feed(s: Services) -> None:
    """Data Pipeline, BacktestService, ReportStore 초기화."""
    assert s.db is not None
    assert s.eventbus is not None
    assert s.parquet_store is not None

    from ante.data import DataCollector

    data_path = str(s.config.data_root())
    Path(data_path).mkdir(parents=True, exist_ok=True)

    if s.api_gateway:
        s.data_collector = DataCollector(store=s.parquet_store, eventbus=s.eventbus)
    logger.info("Data Pipeline 초기화 완료: %s", data_path)

    from ante.backtest import BacktestService

    s.backtest_service = BacktestService(data_path=data_path, eventbus=s.eventbus)
    logger.info("BacktestService 초기화 완료")

    from ante.backtest.run_store import BacktestRunStore

    backtest_run_store = BacktestRunStore(db=s.db)
    await backtest_run_store.initialize()
    logger.info("BacktestRunStore 초기화 완료")

    from ante.report import ReportStore

    s.report_store = ReportStore(db=s.db)
    await s.report_store.initialize()
    logger.info("ReportStore 초기화 완료")

    from ante.report import ReportDraftGenerator

    draft_generator = ReportDraftGenerator(
        report_store=s.report_store,
        eventbus=s.eventbus,
    )
    draft_generator.initialize()
    logger.info("ReportDraftGenerator 초기화 완료")


async def _init_approval(s: Services) -> None:
    """ApprovalService 초기화: Executor, Validator, 전결 설정, 만료 스케줄러."""
    assert s.db is not None
    assert s.eventbus is not None

    from ante.approval import ApprovalService
    from ante.approval.auto_approve import AutoApproveConfig, AutoApproveEvaluator
    from ante.approval.handlers import build_executors, build_validators

    approval_executors = build_executors(s)
    approval_validators = build_validators(s)

    auto_approve_raw = s.config.get("approval.auto_approve", {})
    auto_approve_config = AutoApproveConfig.from_dict(
        auto_approve_raw if isinstance(auto_approve_raw, dict) else {}
    )

    async def _resolve_auto_approve_account(account_id: str) -> Any:
        """전결 판단용 Account 조회. 없으면 자동승인하지 않는다."""
        from ante.account.errors import AccountNotFoundError

        if s.account_service is None:
            return None
        try:
            return await s.account_service.get(account_id)
        except AccountNotFoundError:
            return None

    async def _resolve_auto_approve_allocation(
        account_id: str, bot_id: str
    ) -> float | None:
        """전결 판단용 봇 할당 조회. 그 계좌의 Treasury가 없으면 None."""
        if s.treasury_manager is None:
            return None
        try:
            treasury = s.treasury_manager.get(account_id)
        except KeyError:
            return None
        budget = treasury.get_budget(bot_id)
        return float(budget.allocated) if budget is not None else 0.0

    auto_approve_evaluator = AutoApproveEvaluator(
        config=auto_approve_config,
        account_resolver=_resolve_auto_approve_account,
        allocation_resolver=_resolve_auto_approve_allocation,
    )
    if auto_approve_config.enabled:
        logger.info("전결 기능 활성화")

    s.approval_service = ApprovalService(
        db=s.db,
        eventbus=s.eventbus,
        executors=approval_executors,
        validators=approval_validators,
        auto_approve_evaluator=auto_approve_evaluator,
    )
    await s.approval_service.initialize()
    logger.info("ApprovalService 초기화 완료")

    s.approval_expire_task = asyncio.create_task(
        _approval_expire_loop(s.approval_service),
        name="approval-expire",
    )
    logger.info("결재 만료 스케줄러 시작 (주기: 300초)")


def _start_retention_cleanup(
    label: str, store: Any, retention_days: int
) -> asyncio.Task[None] | None:
    """보존 일수를 로그로 내고 정리 태스크를 띄운다. 0 이하면 띄우지 않는다."""
    if retention_days <= 0:
        logger.info("%s 자동 정리 비활성화 (retention_days=%d)", label, retention_days)
        return None
    task = asyncio.create_task(
        _retention_cleanup_loop(label, store, retention_days),
        name=f"retention-cleanup:{label}",
    )
    logger.info(
        "%s 정리 스케줄러 시작 (보존: %d일, 주기: 24시간)", label, retention_days
    )
    return task


async def _retention_cleanup_loop(
    label: str,
    store: Any,
    retention_days: int,
    interval: float = 86400.0,
) -> None:
    """보존 기간이 지난 기록을 먼저 한 번, 그 뒤 주기마다 삭제."""
    while True:
        try:
            deleted = await store.cleanup(retention_days)
            if deleted:
                logger.info("%s 정리 완료: %d건 삭제", label, deleted)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s 정리 스케줄러 오류", label)
        await asyncio.sleep(interval)


async def _approval_expire_loop(
    approval_service: Any,
    interval: float = 300.0,
) -> None:
    """만료 기한이 지난 결재 요청을 주기적으로 expired 처리."""
    while True:
        await asyncio.sleep(interval)
        try:
            expired = await approval_service.expire_stale()
            if expired:
                logger.info("결재 만료 처리: %d건", expired)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("결재 만료 스케줄러 오류")


async def _stop_session_expiry_loop(
    stop_order_manager: Any,
    interval: float = 60.0,
) -> None:
    """거래 세션 종료 시 미트리거 스탑 주문을 주기적으로 만료 처리."""
    while True:
        await asyncio.sleep(interval)
        try:
            await stop_order_manager.check_session_expiry()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("스탑 주문 세션 만료 스케줄러 오류")


async def _init_notification_service(s: Services) -> None:
    """NotificationService를 만들어 쌓기 모드로 구독한다(시크릿 누락·공란이면 skip)."""
    assert s.eventbus is not None
    assert s.dynamic_config is not None

    from ante.config import ConfigError
    from ante.notification import (
        NotificationLevel,
        NotificationService,
        TelegramAdapter,
    )

    try:
        telegram_token = s.config.secret("TELEGRAM_BOT_TOKEN")
        telegram_chat_id = s.config.secret("TELEGRAM_CHAT_ID")
    except ConfigError as err:
        logger.info("NotificationService 건너뜀 — Telegram 시크릿 없음: %s", err)
        return

    if not (telegram_token and telegram_chat_id):
        logger.info("NotificationService 건너뜀 — Telegram 시크릿이 공란")
        return

    adapter = TelegramAdapter(bot_token=telegram_token, chat_id=telegram_chat_id)
    min_level_raw = await s.dynamic_config.get(
        "notification.min_level",
        default=s.config.get("notification.min_level", "info"),
    )
    min_level_str = str(min_level_raw)
    try:
        min_level = NotificationLevel(min_level_str)
    except ValueError:
        logger.warning(
            "notification.min_level 무시: 유효하지 않은 값 %r",
            min_level_raw,
        )
        min_level = NotificationLevel.INFO

    quiet_start = None
    quiet_end = None
    if s.dynamic_config:
        from ante.notification.service import parse_quiet_hours

        raw = await s.dynamic_config.get("notification.quiet_hours", default=None)
        if raw:
            parsed = parse_quiet_hours(str(raw))
            if parsed:
                quiet_start, quiet_end = parsed

    telegram_enabled = await s.dynamic_config.get(
        "notification.telegram_enabled", default="true"
    )
    telegram_enabled_bool = str(telegram_enabled) == "true"

    s.notification_service = NotificationService(
        adapter=adapter,
        eventbus=s.eventbus,
        min_level=min_level,
        quiet_start=quiet_start,
        quiet_end=quiet_end,
        telegram_enabled=telegram_enabled_bool,
    )
    s.notification_service.subscribe(defer=True)
    s.notification_chat_id = telegram_chat_id
    s.notification_telegram_enabled = telegram_enabled_bool
    logger.info(
        "NotificationService 초기화 완료 (Telegram, enabled=%s)", telegram_enabled_bool
    )


async def _init_telegram_receiver(s: Services) -> None:
    """TelegramCommandReceiver를 알림 서비스와 같은 어댑터로 시작한다."""
    if s.notification_service is None:
        return

    from ante.notification import TelegramCommandReceiver

    telegram_enabled_bool = s.notification_telegram_enabled
    chat_id_str = s.notification_chat_id
    chat_id: int | None = None
    if chat_id_str:
        try:
            chat_id = int(chat_id_str)
        except ValueError:
            logger.warning(
                "TELEGRAM_CHAT_ID 값이 올바른 정수가 아닙니다: %r — 무시합니다",
                chat_id_str,
            )
    if telegram_enabled_bool and chat_id is not None and chat_id < 0:
        logger.warning(
            "TelegramCommandReceiver 건너뜀 — TELEGRAM_CHAT_ID(%s)가 그룹 ID입니다: "
            "그룹 ID는 사용자 ID가 아니어서 명령 수신을 끕니다(알림은 그대로 보냅니다)",
            chat_id,
        )
        return
    if telegram_enabled_bool and chat_id is not None:
        s.telegram_receiver = TelegramCommandReceiver(
            adapter=s.notification_service.adapter,
            allowed_user_ids=[chat_id],
            polling_interval=3.0,
            confirm_timeout=30.0,
            bot_manager=s.bot_manager,
            treasury_manager=s.treasury_manager,
            account_service=s.account_service,
            approval_service=s.approval_service,
            instrument_service=s.instrument_service,
        )
        s.telegram_receiver.start()
        logger.info("TelegramCommandReceiver 시작 (chat_id=%s)", chat_id)
    elif not telegram_enabled_bool:
        logger.info("TelegramCommandReceiver 건너뜀 — telegram_enabled=false")
    else:
        logger.info("TelegramCommandReceiver 건너뜀 — TELEGRAM_CHAT_ID 미설정")


_RULES_UNAVAILABLE_HISTORY_HINT = (
    " ante config history accounts.{id}.rules 로 이전 값을 확인하고 필요한 규칙을 "
    "모두 다시 저장하세요 — 깨지기 전의 다른 규칙은 복원되지 않습니다."
)

_RULES_UNAVAILABLE_MESSAGES = {
    "not_list": (
        "계좌 {id} 의 거래 규칙 저장값이 규칙 목록 형식이 아니어서 이 계좌의 주문을 "
        "막았습니다. ante rule update <rule_type> --account {id} 로 규칙을 다시 "
        "저장하면 재기동 없이 풀립니다." + _RULES_UNAVAILABLE_HISTORY_HINT
    ),
    "read_error": (
        "계좌 {id} 의 거래 규칙 저장값을 읽는 중 오류가 나 이 계좌의 주문을 "
        "막았습니다. 저장값은 멀쩡할 수 있으며 재기동으로 풀릴 수 있습니다. 풀리지 "
        "않으면 ante rule update <rule_type> --account {id} 로 규칙을 다시 저장하세요."
        + _RULES_UNAVAILABLE_HISTORY_HINT
    ),
    "invalid_item": (
        "계좌 {id} 의 거래 규칙 저장값에 규칙으로 만들 수 없는 항목이 있어 이 계좌의 "
        "주문을 막았습니다. 오류 로그에서 문제의 항목을 확인하세요. 다른 항목은 "
        "저장값에 그대로 남아 있습니다. 규칙이 읽지 않는 키·범위 밖 값·priority 값·"
        "문자열이 아닌 id가 원인이면 그 항목의 규칙 유형으로 "
        "ante rule update <rule_type> --account {id} 를 한 번 하면(그런 유형이 "
        "여럿이면 유형마다 한 번) 재기동 없이 풀립니다. "
        "규칙 객체가 아닌 항목·해시할 수 없는 type의 항목·등록되지 않았거나 없는 "
        "type의 항목·같은 유형의 둘째 이후 깨진 항목은 어느 유형으로든 rule update를 "
        "한 번 하면 저장값에서 버려져 풀립니다."
    ),
}


async def _notify_rules_unavailable(s: Services) -> None:
    """저장된 계좌 룰을 읽지 못해 막힌 계좌마다 운영자 알림을 한 번 낸다."""
    if s.rule_engine_manager is None or s.eventbus is None:
        return
    for account_id, cause in s.rule_engine_manager.rules_unavailable_accounts().items():
        message = _RULES_UNAVAILABLE_MESSAGES[cause]
        await s.eventbus.publish(
            NotificationEvent(
                level="error",
                title="계좌 규칙을 읽지 못함 — 주문 차단",
                message=message.format(id=account_id),
                category="system",
            )
        )


_STRATEGY_RULES_UNAVAILABLE_HINT = (
    " 그 계좌의 봇에 대한 rule_change 결재를 한 번 승인하면 쓸 수 없는 항목이 "
    "저장값에서 버려지고 재기동 없이 풀립니다(봇이 없으면 봇을 만든 뒤). 계좌 규칙의 "
    "rule update로는 풀리지 않습니다. 원문은 ante config history "
    "accounts.{id}.strategy_rules 의 이전 값에서 확인하세요."
)

_STRATEGY_RULES_UNAVAILABLE_MESSAGES = {
    "not_dict": (
        "계좌 {id} 의 전략 규칙 저장값이 전략별 규칙 사전 형식이 아니어서 이 계좌의 "
        "주문을 막았습니다." + _STRATEGY_RULES_UNAVAILABLE_HINT
    ),
    "read_error": (
        "계좌 {id} 의 전략 규칙 저장값을 읽는 중 오류가 났거나 저장값을 해석할 수 "
        "없어 이 계좌의 주문을 막았습니다. 조회 오류였다면 저장값은 멀쩡할 수 있으며 "
        "재기동으로 풀릴 수 있습니다. 해석할 수 없는 값은 재기동으로 풀리지 않고 "
        "아래의 결재로 다시 저장해야 풀립니다. 어느 쪽인지는 오류 로그에서 확인하세요."
        + _STRATEGY_RULES_UNAVAILABLE_HINT
    ),
    "invalid_item": (
        "계좌 {id} 의 전략 규칙 저장값에 규칙으로 만들 수 없는 항목이 있어 이 계좌의 "
        "주문을 막았습니다. 오류 로그에서 원인을 확인하세요."
        + _STRATEGY_RULES_UNAVAILABLE_HINT
    ),
}


async def _notify_strategy_rules_unavailable(s: Services) -> None:
    """저장된 전략별 룰을 읽지 못해 막힌 계좌마다 운영자 알림을 한 번 낸다."""
    if s.rule_engine_manager is None or s.eventbus is None:
        return
    blocked = s.rule_engine_manager.strategy_rules_unavailable_accounts()
    for account_id, cause in blocked.items():
        message = _STRATEGY_RULES_UNAVAILABLE_MESSAGES[cause]
        await s.eventbus.publish(
            NotificationEvent(
                level="error",
                title="전략 규칙을 읽지 못함 — 주문 차단",
                message=message.format(id=account_id),
                category="system",
            )
        )


def _operator_notifier(eventbus: Any) -> Callable[[str, str], Awaitable[None]]:
    """제목과 문구를 error·system 운영자 알림으로 발행하는 함수를 만든다."""

    async def notify(title: str, message: str) -> None:
        await eventbus.publish(
            NotificationEvent(
                level="error", title=title, message=message, category="system"
            )
        )

    return notify


async def _init_ipc(s: Services) -> None:
    """IPC 서버 초기화 — Unix 도메인 소켓 기반 프로세스 간 통신."""
    assert s.eventbus is not None

    from ante.core.registry import ServiceRegistry
    from ante.ipc.registry import CommandRegistry, register_all_handlers
    from ante.ipc.server import IPCServer
    from ante.trade.reconciler import PositionReconciler

    reconciler = PositionReconciler(
        trade_service=s.trade_service,
        eventbus=s.eventbus,
        order_tracker=s.order_tracker,
        instrument_service=s.instrument_service,
    )

    service_registry = ServiceRegistry(
        account=s.account_service,
        bot_manager=s.bot_manager,
        treasury_manager=s.treasury_manager,
        dynamic_config=s.dynamic_config,
        approval=s.approval_service,
        reconciler=reconciler,
        eventbus=s.eventbus,
        strategy_registry=s.strategy_registry,
        audit_logger=s.audit_logger,
        member_service=s.member_service,
        trade_service=s.trade_service,
        signal_channel_registry=s.signal_channel_registry,
        config=s.config,
        notify_operator=_operator_notifier(s.eventbus),
    )

    command_registry = CommandRegistry()
    register_all_handlers(command_registry)

    socket_path = str(s.config.runtime_socket_path())
    Path(socket_path).parent.mkdir(parents=True, exist_ok=True)
    s.ipc_server = IPCServer(socket_path, service_registry, command_registry)
    await s.ipc_server.start()
    logger.info("IPC 서버 초기화 완료: %s", socket_path)


async def _run(s: Services) -> None:
    """시그널 대기 및 Graceful Shutdown."""
    shutdown_event = asyncio.Event()

    def _signal_handler() -> None:
        logger.info("종료 시그널 수신")
        shutdown_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _signal_handler)

    logger.info("Ante 준비 완료 — 종료 시그널 대기 중")

    from ante.eventbus.events import NotificationEvent, SystemStartedEvent

    if s.eventbus:
        await s.eventbus.publish(
            NotificationEvent(
                level="info",
                title="시스템 시작",
                message="Ante 시스템이 시작되었습니다.",
                category="system",
            )
        )
        await s.eventbus.publish(SystemStartedEvent())

    await shutdown_event.wait()

    try:
        await asyncio.wait_for(_shutdown(s), timeout=30.0)
    except TimeoutError:
        logger.error("Shutdown 30초 타임아웃 — 강제 종료")


async def _stop_retention_cleanups(s: Services) -> None:
    """감사 로그와 이벤트 로그의 정리 태스크를 취소하고 끝나기를 기다린다."""
    running = [
        (label, task)
        for label, task in (
            ("감사 로그", s.audit_cleanup_task),
            ("이벤트 로그", s.event_log_cleanup_task),
        )
        if task is not None and not task.done()
    ]
    for _, task in running:
        task.cancel()
    for label, task in running:
        try:
            await task
        except asyncio.CancelledError:
            pass
        logger.info("%s 정리 스케줄러 종료", label)


async def _shutdown(s: Services) -> None:
    """종료 정리 — cold-path race window 를 막는 순서로 서비스를 멈춘다."""
    logger.info("Ante 종료 시작")

    from ante.eventbus.events import NotificationEvent

    if s.eventbus:
        await s.eventbus.publish(
            NotificationEvent(
                level="info",
                title="시스템 종료",
                message="Ante 시스템이 종료됩니다.",
                category="system",
            )
        )

    if s.telegram_receiver:
        await s.telegram_receiver.stop()
        logger.info("TelegramCommandReceiver 종료")

    if s.notification_service is not None:
        await s.notification_service.stop()

    await _stop_retention_cleanups(s)

    if s.approval_expire_task and not s.approval_expire_task.done():
        s.approval_expire_task.cancel()
        try:
            await s.approval_expire_task
        except asyncio.CancelledError:
            pass
        logger.info("결재 만료 스케줄러 종료")

    if s.stop_session_expiry_task is not None and not s.stop_session_expiry_task.done():
        s.stop_session_expiry_task.cancel()
        try:
            await s.stop_session_expiry_task
        except asyncio.CancelledError:
            pass
        logger.info("스탑 주문 세션 만료 스케줄러 종료")

    if s.stream_retry_task is not None and not s.stream_retry_task.done():
        s.stream_retry_task.cancel()
        try:
            await s.stream_retry_task
        except asyncio.CancelledError:
            pass
        logger.info("시세 연동 재시도 태스크 종료")

    if s.ipc_server:
        await s.ipc_server.stop_accepting()
        logger.info("IPCServer 새 연결 수락 중지")

    if s.stop_order_manager is not None:
        await s.stop_order_manager.stop()
        logger.info("StopOrderManager 종료 — 활성 스탑 주문 manager_stopped 정리")

    if s.signal_channel_registry:
        s.signal_channel_registry.freeze()
        await s.signal_channel_registry.close_all("draining")
        logger.info("SignalChannelRegistry sweep 완료 — 모든 시그널 채널 종료")

    for report_account_id, report_scheduler in list(s.daily_report_schedulers.items()):
        try:
            await report_scheduler.stop()
            logger.info("DailyReportScheduler 종료: account=%s", report_account_id)
        except Exception:
            logger.warning(
                "DailyReportScheduler 종료 실패: account=%s",
                report_account_id,
                exc_info=True,
            )
    s.daily_report_schedulers.clear()

    if (
        s.readiness_self_healing_task is not None
        and not s.readiness_self_healing_task.done()
    ):
        s.readiness_self_healing_task.cancel()
        try:
            await s.readiness_self_healing_task
        except asyncio.CancelledError:
            pass
        logger.info("Readiness self-healing loop 종료")

    for sched_account_id, scheduler in list(s.reconcile_schedulers.items()):
        try:
            await scheduler.stop()
            logger.info("ReconcileScheduler 종료: account=%s", sched_account_id)
        except Exception:
            logger.warning(
                "ReconcileScheduler 종료 실패: account=%s",
                sched_account_id,
                exc_info=True,
            )
    s.reconcile_schedulers.clear()

    for fill_account_id, fill_scheduler in list(s.fill_schedulers.items()):
        try:
            await fill_scheduler.stop()
            logger.info("FillReconcileScheduler 종료: account=%s", fill_account_id)
        except Exception:
            logger.warning(
                "FillReconcileScheduler 종료 실패: account=%s",
                fill_account_id,
                exc_info=True,
            )
    s.fill_schedulers.clear()

    if s.fill_outbox_publisher:
        try:
            await s.fill_outbox_publisher.stop()
            logger.info("FillOutboxPublisher 종료")
        except Exception:
            logger.warning("FillOutboxPublisher 종료 실패", exc_info=True)

    if s.treasury_manager:
        for treasury in s.treasury_manager.list_all():
            try:
                await treasury.stop_sync()
            except Exception:
                logger.warning(
                    "Treasury sync 중지 실패: account=%s",
                    treasury.account_id,
                    exc_info=True,
                )
        logger.info("Treasury 잔고 동기화 종료")

    if s.bot_manager:
        await s.bot_manager.stop_all()
        logger.info("BotManager 종료 — 모든 봇 중지")

    for stream_account_id, integration in list(s.stream_integrations.items()):
        try:
            await integration.stop()
            logger.info("StreamIntegration 종료: account=%s", stream_account_id)
        except Exception:
            logger.warning(
                "StreamIntegration 종료 실패: account=%s",
                stream_account_id,
                exc_info=True,
            )
    s.stream_integrations.clear()

    if s.rule_engine_manager is not None:
        try:
            await s.rule_engine_manager.aclose()
            logger.info("RuleEngine 시세 조회 정리 완료")
        except Exception:
            logger.warning("RuleEngine 시세 조회 정리 실패", exc_info=True)

    if s.api_gateway:
        s.api_gateway.stop()
        logger.info("APIGateway 종료")

    if s.ipc_server:
        s.ipc_server.stop_dispatching()
        logger.info("IPCServer dispatch 거부 시작")

    if s.account_service:
        accounts = await s.account_service.list()
        for account in accounts:
            broker = await s.account_service.get_cached_broker(account.account_id)
            if broker is None:
                continue
            try:
                await broker.disconnect()
                logger.info("Broker 연결 해제: account=%s", account.account_id)
            except Exception:
                logger.warning(
                    "Broker 연결 해제 실패: account=%s",
                    account.account_id,
                    exc_info=True,
                )

    if s.db:
        await s.db.close()

    if s.ipc_server:
        await s.ipc_server.drain_connections(timeout=5.0)
        s.ipc_server.unlink_socket()

    logger.info("Ante 종료 완료")


async def _flush_notifications_on_startup_failure(s: Services) -> None:
    """기동 실패 시 수신기를 멈추고 쌓인 알림의 전송을 종료 유예 안에서 시도한다."""
    if s.notification_service is None:
        return
    try:
        if s.telegram_receiver:
            await s.telegram_receiver.stop()
        s.notification_service.release()
        await s.notification_service.stop()
    except Exception:
        logger.warning("기동 실패 정리 중 오류 — 원래 예외를 올린다", exc_info=True)


async def _close_db_on_exit(s: Services) -> None:
    """기동 함수의 출구에서 정리를 거둔 뒤 DB를 닫고 닫기의 예외는 로그로 남긴다."""
    if s.db is None:
        return
    await _stop_retention_cleanups(s)
    try:
        await s.db.close()
    except Exception:
        logger.warning("DB 연결 닫기 실패 — 원래 결과를 유지한다", exc_info=True)


async def main() -> None:
    """Main asyncio entrypoint."""
    s = Services()
    s.config = Config.load()
    s.config.validate()
    lock_fd = _acquire_runtime_lock(s.config)
    try:
        await _refuse_if_socket_answers(s.config)
        _write_starting_marker(s.config)
        try:
            _write_pid_file(s.config)

            await _init_core(s)

            from ante.update.checker import check_update_on_startup

            asyncio.create_task(check_update_on_startup())

            from ante.db.migrations import run_migrations

            assert s.db is not None
            data_path = s.config.data_root()
            applied = await run_migrations(s.db, data_path=data_path)
            if applied:
                logger.info("DB 마이그레이션 적용: %s", ", ".join(applied))

            try:
                await _init_notification_service(s)
                await _init_services(s)
                await _init_account(s)
                await _init_trading(s)
                await _init_gateway(s)
                await _restore_bots(s)
                await _init_feed(s)
                await _init_approval(s)
                await _init_telegram_receiver(s)
                await _notify_rules_unavailable(s)
                await _notify_strategy_rules_unavailable(s)
                await _init_ipc(s)
            except Exception:
                await _flush_notifications_on_startup_failure(s)
                raise
            if s.notification_service is not None:
                s.notification_service.release()
            _remove_starting_marker(s.config)
            await _run(s)
        finally:
            _remove_starting_marker(s.config)
            _remove_own_pid_file(s.config)
            await _close_db_on_exit(s)

    finally:
        _release_runtime_lock(lock_fd)


if __name__ == "__main__":
    asyncio.run(main())
