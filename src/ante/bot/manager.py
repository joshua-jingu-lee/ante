"""BotManager — 봇 생명주기 중앙 관리."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, assert_never

from ante.account.errors import AccountDeletedError, AccountSuspendedError
from ante.account.models import AccountStatus, TradingMode
from ante.account.presets import account_market
from ante.account.scoping import require_account_id
from ante.bot.bot import Bot
from ante.bot.cancel_lanes import in_lanes
from ante.bot.config import (
    BotConfig,
    BotStatus,
    validate_interval,
    validate_new_bot_id,
    validate_runtime_controls,
)
from ante.bot.desired_store import (
    DESIRED_SCHEMA,
    DesiredRow,
    DesiredStore,
    StopMark,
    last_order,
    saved_of,
    sent_orders,
    shown,
)
from ante.bot.exceptions import (
    BotAlreadyExistsError,
    BotError,
    BotImmutableFieldError,
    BotNotAcceptingSignals,
    BotNotFoundError,
    BotStateConflict,
    BotStrategyAlreadyRunningError,
    SignalKeyManagerNotConfigured,
)
from ante.bot.executor import BotEffects, BotPorts, steps_failed_lines
from ante.bot.leftover_orders import LeftoverOrders, Owed, left_at_shutdown
from ante.bot.lifecycle import (
    ACCOUNT_SUSPENDED,
    ALIVE_SHOWN,
    BOT_NOT_FOUND,
    BOT_STATE_CONFLICT,
    SERVICE_UNAVAILABLE,
    SHUTDOWN_RUN_DEADLINE_SECONDS,
    SHUTDOWN_TOTAL_DEADLINE_SECONDS,
    STEP_DEADLINE_SECONDS,
    AccountResumed,
    AccountSuspended,
    Desired,
    Event,
    Intent,
    IntentReason,
    Leftover,
    Lifecycle,
    Policy,
    Reason,
    Reply,
    SetTimer,
    Shutdown,
    Stage,
    StopStep,
    Tally,
    TimerKind,
    Transition,
    is_deleting,
    leftover_scope,
    step,
    step_deadline,
    stop_reason,
    unlisted,
)
from ante.bot.outbound import Departure, Standing, departs
from ante.bot.run import BotMoment
from ante.bot.supervisor import (
    EDIT_DEADLINE,
    SUPERSEDED,
    BotSupervisor,
    in_supervisor,
)
from ante.broker.order_types import cancels_past_breaker
from ante.core.account_id import AccountError, InvalidAccountIdError
from ante.core.uncancelled import cancel_requested
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    BotStopEvent,
    NotificationEvent,
    OrderCancelEvent,
)
from ante.strategy.base import Strategy
from ante.strategy.exceptions import StrategyError, StrategyNotAdoptedError
from ante.strategy.registry import StrategyRegistry, StrategyStatus

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ante.account.service import AccountService
    from ante.bot.context_factory import StrategyContextFactory
    from ante.bot.signal_channel_registry import SignalChannelRegistry
    from ante.bot.signal_key import SignalKeyManager
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.gateway.cancel_confirm import CancelConfirm
    from ante.strategy.context import StrategyContext
    from ante.strategy.registry import StrategyRecord
    from ante.strategy.snapshot import StrategySnapshot
    from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
    from ante.treasury.manager import TreasuryManager

logger = logging.getLogger(__name__)

BOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bots (
    bot_id       TEXT PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    strategy_id  TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    config_json  TEXT NOT NULL,
    auto_start   BOOLEAN DEFAULT 0,
    status       TEXT DEFAULT 'created',
    created_at   TEXT DEFAULT (datetime('now')),
    updated_at   TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bots_account_id ON bots(account_id);
"""

_UNREADABLE_FILLS = (
    " (정산을 기다리는 체결의 기록을 읽지 못해 삭제하지 못했습니다. "
    "되풀이되면 서버 로그의 오류를 확인하세요)"
)

_PERSISTED_BOT_CONFIG_FIELDS: tuple[str, ...] = (
    "interval_seconds",
    "auto_restart",
    "max_restart_attempts",
    "restart_cooldown_seconds",
    "step_timeout_seconds",
    "max_signals_per_step",
)


def _runtime_control_default(name: str) -> Any:
    """``BotConfig`` dataclass field default 를 조회한다."""

    for field in dataclasses.fields(BotConfig):
        if field.name != name:
            continue
        if field.default is not dataclasses.MISSING:
            return field.default
        if field.default_factory is not dataclasses.MISSING:
            return field.default_factory()
        raise KeyError(
            f"BotConfig field {name!r} has no default — manager 가 default 를 "
            "독립적으로 정의할 수 없다 (SSOT: BotConfig dataclass)"
        )
    raise KeyError(f"BotConfig has no field {name!r}")


def _pick_persisted_runtime_control(config_data: dict[str, Any], name: str) -> Any:
    """``config_json`` runtime control 값(key 없으면 default, null이면 ValueError)."""

    if name not in config_data:
        return _runtime_control_default(name)
    value = config_data[name]
    if value is None:
        raise ValueError(f"invalid persisted runtime control: {name} is null")
    return value


def _bot_config_from_row(row: Any, config_data: dict[str, Any]) -> BotConfig:
    """``bots`` 행과 해석한 ``config_json`` 으로 ``BotConfig`` 를 만든다."""
    config_data.pop("bot_type", None)
    config_data.pop("exchange", None)
    return BotConfig(
        bot_id=row["bot_id"],
        strategy_id=row["strategy_id"],
        name=row["name"] or config_data.get("name", row["bot_id"]),
        account_id=row.get("account_id") or "",
        **{
            name: _pick_persisted_runtime_control(config_data, name)
            for name in _PERSISTED_BOT_CONFIG_FIELDS
        },
    )


def _restored_config(row: Any) -> BotConfig:
    """기동이 읽는 ``bots`` 행의 설정. 읽지 못하면 ``ValueError`` 다."""
    config_data = json.loads(row["config_json"] or "{}")
    if not isinstance(config_data, dict):
        raise ValueError(f"config_json is not an object: {config_data!r}")
    try:
        return _bot_config_from_row(row, config_data)
    except TypeError as e:
        raise ValueError(f"invalid bot config: {e}") from e


_OPEN_ORDER_STATUSES: frozenset[str] = frozenset({"open", "partially_filled"})

_RESTORE_SKIP_ERRORS = (ValueError, AccountError, StrategyError, OSError)


class _NoStrategy(Strategy):
    """삭제가 저장된 채 복원된 봇의 전략의 자리: 만들면 실패한다."""

    def __init__(self, ctx: Any) -> None:
        raise BotError("삭제가 저장된 봇에는 전략이 없습니다")

    async def on_step(self, context: dict[str, Any]) -> list[Any]:
        """부르지 않는다."""
        raise BotError("삭제가 저장된 봇에는 전략이 없습니다")


async def _cooldown_sleep(seconds: float) -> None:
    """BotManager 재시작/리셋 cooldown 전용 sleep."""

    await asyncio.sleep(seconds)


@dataclasses.dataclass(frozen=True)
class StopCleanup:
    """정지의 정리 결과. ``failed``는 주문의 취소 실패와 단계의 실패의 합이다."""

    cancelled: int = 0
    failed: int = 0
    lookup_failed: bool = False
    skipped: int = 0
    incomplete: int = 0
    steps_failed: int = 0
    awaiting_confirmation: int = 0

    @property
    def order_failed(self) -> int:
        """취소에 실패한 주문의 수(``failed``에서 단계의 실패를 뺀 값)."""
        return self.failed - self.steps_failed

    def summary_lines(self) -> list[str]:
        """「봇 중지」·계좌 정지 정리 결과 알림과 텔레그램 응답에 쓰는 줄."""
        lines = [f"미체결 주문 취소: {self.cancelled}건 (실패 {self.order_failed}건)"]
        lines.extend(steps_failed_lines(self.steps_failed))
        if self.skipped:
            lines.append(
                f"취소하지 않고 남긴 열린 주문: {self.skipped}건 "
                "(다른 정리가 취소 중이거나 실행·삭제 중인 봇)"
            )
        if self.awaiting_confirmation:
            lines.append(f"취소를 보내고 확인을 기다림: {self.awaiting_confirmation}건")
        if self.lookup_failed:
            lines.append("열린 주문 조회 실패 — 직접 확인 필요")
        return lines

    def payload(self) -> dict[str, Any]:
        """IPC의 정리 결과. 확인을 기다리는 주문의 수는 있을 때만 싣는다."""
        waiting = self.awaiting_confirmation
        return {
            "cancelled": self.cancelled,
            "failed": self.failed,
            "lookup_failed": self.lookup_failed,
            "incomplete": self.incomplete,
            "steps_failed": self.steps_failed,
            **({"awaiting_confirmation": waiting} if waiting else {}),
        }


def _tally(cleanup: StopCleanup, outcome: str) -> StopCleanup:
    """취소 요청 하나의 결과(cancelled·failed·skipped·sent·closed)를 더한다."""
    if outcome == "cancelled":
        return dataclasses.replace(cleanup, cancelled=cleanup.cancelled + 1)
    if outcome == "failed":
        return dataclasses.replace(cleanup, failed=cleanup.failed + 1)
    if outcome == "skipped":
        return dataclasses.replace(cleanup, skipped=cleanup.skipped + 1)
    if outcome == "sent":
        waiting = cleanup.awaiting_confirmation + 1
        return dataclasses.replace(cleanup, awaiting_confirmation=waiting)
    return cleanup


def _cleanup_of(tally: Tally) -> StopCleanup:
    """감독자의 집계를 정지의 정리 결과로 옮긴다."""
    return StopCleanup(
        cancelled=tally.cancelled,
        failed=tally.failed + tally.steps_failed,
        lookup_failed=tally.lookup_failed > 0,
        skipped=tally.skipped,
        incomplete=tally.incomplete,
        steps_failed=tally.steps_failed,
        awaiting_confirmation=tally.awaiting_confirmation,
    )


def _stop_lines(tally: Tally) -> list[str]:
    """새 길의 정지 알림에 붙일 정리의 줄."""
    return _cleanup_of(tally).summary_lines()


type _Handed = tuple[
    OrderTrackerRecord, str, Callable[[OrderTrackerRecord], bool] | None
]
_SUSPENDED = "account_suspended"
LAST_WORD_SECONDS = SHUTDOWN_TOTAL_DEADLINE_SECONDS / 2
"종료의 정리가 이만큼 끝나지 않으면 먼저 알린다. 전송의 몫을 상한 안에 남긴다."


class BotManager:
    """봇들의 생명주기를 중앙 관리."""

    def __init__(
        self,
        eventbus: EventBus,
        db: Database,
        context_factory: StrategyContextFactory | None = None,
        signal_key_manager: SignalKeyManager | None = None,
        snapshot: StrategySnapshot | None = None,
        account_service: AccountService | None = None,
        treasury_manager: TreasuryManager | None = None,
        signal_channel_registry: SignalChannelRegistry | None = None,
        order_tracker: OrderTracker | None = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = _cooldown_sleep,
    ) -> None:
        self._eventbus = eventbus
        self._db = db
        self._context_factory = context_factory
        self._signal_key_manager = signal_key_manager
        self._snapshot = snapshot
        self._account_service = account_service
        self._treasury_manager = treasury_manager
        self._signal_channel_registry = signal_channel_registry
        self._bots: dict[str, Bot] = {}
        self._bot_signal_locks: dict[str, asyncio.Lock] = {}
        self._creating_bot_ids: set[str] = set()
        self._order_tracker = order_tracker
        self._pending_submits: Callable[[str], Sequence[str]] | None = None
        self._confirm: CancelConfirm | None = None
        self._shutting_down = False
        self._cancelling_order_ids: dict[str, asyncio.Event] = {}
        self._handed: dict[str, list[_Handed]] = {}
        self.met: dict[str, OrderTrackerRecord] = {}
        self._suspension_cleanups: dict[str, asyncio.Task[None]] = {}
        self._suspension_rerun: set[str] = set()
        self._sleep = sleep
        self._supervisors: dict[str, BotSupervisor] = {}
        self._executors: dict[str, BotEffects] = {}
        self._retired: list[BotEffects] = []
        self._closing: set[asyncio.Task[None]] = set()
        self._closes: dict[BotSupervisor | BotEffects, asyncio.Task[Any]] = {}
        self._settling: set[asyncio.Task[None]] = set()
        self._desired = DesiredStore(db)
        self._leftovers: LeftoverOrders | None = None

    def set_pending_submits(self, reader: Callable[[str], Sequence[str]]) -> None:
        """그 봇의 제출 중인 주문을 읽는 게이트웨이의 함수를 주입한다."""
        self._pending_submits = reader

    def set_cancel_confirm(self, confirm: CancelConfirm) -> None:
        """보낸 취소의 끝을 맡는 게이트웨이의 확인을 주입한다."""
        self._confirm = confirm

    def confirm_failed(self, order_id: str) -> bool:
        """그 주문의 취소의 확인이 확인하지 못함으로 끝난 적이 있는지."""
        return self._confirm is not None and order_id in self._confirm.ever_unconfirmed

    def _read_pending_submits(self, bot_id: str) -> Sequence[str]:
        """그 봇의 제출 중인 주문 ID(게이트웨이가 이어지지 않았으면 없음)."""
        return () if self._pending_submits is None else self._pending_submits(bot_id)

    def _get_signal_lock(self, bot_id: str) -> asyncio.Lock:
        """``on_step`` ↔ ``on_external_signal`` 직렬화용 per-bot lock(lazy)."""
        return self._bot_signal_locks.setdefault(bot_id, asyncio.Lock())

    async def initialize(self) -> None:
        """스키마 생성 + EventBus 구독 + 잔존 스냅샷 정리."""
        await self._db.execute_script(BOT_SCHEMA)
        await self._db.execute_script(DESIRED_SCHEMA)
        self._subscribe_events()
        if self._snapshot:
            cleaned = self._snapshot.cleanup_all()
            if cleaned:
                logger.info("잔존 전략 스냅샷 %d건 정리", cleaned)
        logger.info("BotManager 초기화 완료")

    async def restore_bots(self) -> int:
        """서버 부팅 때 삭제되지 않은 봇을 행마다 저장된 바라는 상태로 복원한다.

        전략은 ``create_bot`` 과 같은 길로 준비한다(삭제가 저장된 행은 준비하지 않고
        삭제를 이어 간다). 한 행의 준비가 실패하면 그 행만 경고 뒤 건너뛰고, 그 밖의
        예외는 올린다. 봇을 시작하지 않는다. 끝에 정지된 계좌마다 주문 정리를 한 번
        띄우고 기다리지 않는다. 반환값은 복원 수.
        """
        factory = self._context_factory
        if factory is None:
            raise BotError("봇 복원에는 context_factory가 필요합니다")
        rows = await self._db.fetch_all(
            "SELECT bot_id, name, strategy_id, account_id, config_json"
            " FROM bots WHERE status != 'deleted' ORDER BY bot_id"
        )
        restored = skipped = 0
        for row in rows:
            if row["bot_id"] in self._bots:
                continue
            try:
                await self._restore_bot(row, factory)
            except _RESTORE_SKIP_ERRORS as e:
                skipped += 1
                logger.warning(
                    "봇 복원 건너뜀: bot_id=%s strategy_id=%s — %s: %s",
                    row["bot_id"],
                    row["strategy_id"],
                    type(e).__name__,
                    e,
                )
                continue
            restored += 1
        logger.info("DB에서 봇 %d건 복원(건너뜀 %d건)", restored, skipped)
        if self._account_service is not None:
            for account in await self._account_service.list(AccountStatus.SUSPENDED):
                account_id = account.account_id
                self._settle_later(account_id, self._account_supervisors(account_id))
        return restored

    def start_leftover_orders(self) -> None:
        """멈춘 봇의 남은 주문을 다시 취소하는 작업을 띄운다(복원한 뒤 한 번)."""
        tracker, accounts = self._order_tracker, self._account_service
        if tracker is None or accounts is None or self._shutting_down:
            return
        if self._leftovers is None:
            self._leftovers = LeftoverOrders(
                self, tracker, self._eventbus, accounts, self._sleep
            )
        self._leftovers.start()

    async def _restore_bot(self, row: Any, factory: StrategyContextFactory) -> None:
        """``bots`` 행 하나를 저장된 바라는 상태로 등록한다(실패하면 흔적 없음)."""
        stored = await self._desired.load(row["bot_id"])
        saved = saved_of(stored)
        try:
            config = _restored_config(row)
        except ValueError:
            if saved.desired is not Desired.DELETE:
                raise
            config = _bot_config_from_row(row, {})
        account = None
        if self._account_service is not None:
            account = await self._account_service.get(config.account_id)
            if account.status == AccountStatus.DELETED:
                raise AccountDeletedError(f"삭제된 계좌: {config.account_id}")
        mark = await self._saved_mark(config.bot_id, config.account_id, stored)
        try:
            strategy_cls: type[Strategy] = _NoStrategy
            if saved.desired is not Desired.DELETE:
                strategy_cls = await self._prepare_strategy(
                    config.bot_id,
                    account_id=config.account_id,
                    strategy_id=config.strategy_id,
                    restoring=True,
                )
            ctx = factory.create(config)
        except _RESTORE_SKIP_ERRORS:
            if self._snapshot is not None:
                self._snapshot.cleanup(config.bot_id)
            raise
        self._register_new_bot(config, strategy_cls, ctx, account, stored, mark)
        logger.info(
            "봇 복원: %s (전략: %s, 바라는 상태: %s)",
            config.bot_id,
            config.strategy_id,
            saved.desired.value,
        )

    def _register_new_bot(
        self,
        config: BotConfig,
        strategy_cls: type[Strategy],
        ctx: StrategyContext,
        account: Any,
        row: DesiredRow | None = None,
        mark: StopMark = StopMark(),
    ) -> Bot:
        """``Bot`` 을 만들어 이벤트 구독과 봇 목록에 등록한다(저장이 없으면 생성됨)."""
        return self._register_supervised(config, strategy_cls, ctx, account, row, mark)

    def _subscribe_events(self) -> None:
        """시스템 이벤트 구독."""
        self._subscribe_supervised()

    async def is_bot_id_taken(self, bot_id: str) -> bool:
        """봇 생성이 이 id 를 거부하는가.

        메모리에 있거나 ``deleted`` 행으로 남은 id 면 참이다.
        """
        return bot_id in self._bots or await self._is_deleted_bot_id(bot_id)

    async def _is_deleted_bot_id(self, bot_id: str) -> bool:
        """``bots`` 에 이 id 의 ``deleted`` 행이 있는가."""
        row = await self._db.fetch_one(
            "SELECT 1 FROM bots WHERE bot_id = ? AND status = 'deleted'",
            (bot_id,),
        )
        return row is not None

    async def create_bot(
        self,
        config: BotConfig,
        strategy_cls: type[Strategy],
        ctx: StrategyContext | None = None,
        source_path: Path | None = None,
    ) -> Bot:
        """봇 생성.

        ctx가 주입되면 그대로 사용하고, None이면 context_factory로 자동 생성한다.
        source_path가 주어지면 전략 파일을 스냅샷으로 복사하여 보호한다.
        """
        validate_new_bot_id(config.bot_id, context="BotManager.create_bot")
        config.account_id = require_account_id(
            config.account_id, context="BotManager.create_bot"
        )
        validate_interval(config.interval_seconds)
        validate_runtime_controls(
            max_restart_attempts=config.max_restart_attempts,
            restart_cooldown_seconds=config.restart_cooldown_seconds,
            step_timeout_seconds=config.step_timeout_seconds,
            max_signals_per_step=config.max_signals_per_step,
        )

        if config.bot_id in self._bots or config.bot_id in self._creating_bot_ids:
            raise BotAlreadyExistsError(f"Bot already exists: {config.bot_id}")
        self._creating_bot_ids.add(config.bot_id)
        try:
            return await self._create_bot(config, strategy_cls, ctx, source_path)
        finally:
            self._creating_bot_ids.discard(config.bot_id)

    async def _create_bot(
        self,
        config: BotConfig,
        strategy_cls: type[Strategy],
        ctx: StrategyContext | None,
        source_path: Path | None,
    ) -> Bot:
        """중복 검사를 지난 생성. 저장까지 실패하면 이 호출이 만든 것을 치운다."""
        if await self._is_deleted_bot_id(config.bot_id):
            raise BotAlreadyExistsError(
                f"Bot already exists (deleted): {config.bot_id}"
            )

        for existing_bot in self._bots.values():
            if (
                existing_bot.config.strategy_id == config.strategy_id
                and existing_bot.status in ALIVE_SHOWN
            ):
                raise BotStrategyAlreadyRunningError(
                    f"전략 '{config.strategy_id}'은(는) 이미 봇 "
                    f"'{existing_bot.bot_id}'에서 사용 중입니다. "
                    f"파라미터가 다른 전략은 별도 파일로 작성하세요."
                )

        account = None
        if self._account_service:
            from ante.account.errors import (
                AccountDeletedException,
                AccountSuspendedError,
            )
            from ante.account.models import AccountStatus

            account = await self._account_service.get(config.account_id)

            if account.status == AccountStatus.DELETED:
                raise AccountDeletedException(
                    f"삭제된 계좌 '{config.account_id}'에는 봇을 생성할 수 없습니다."
                )
            if account.status == AccountStatus.SUSPENDED:
                raise AccountSuspendedError(
                    f"정지된 계좌 '{config.account_id}'에는 봇을 생성할 수 없습니다."
                )

        registry = StrategyRegistry(self._db)
        await registry.initialize()
        self._refuse_unassignable(
            config.strategy_id, await registry.get(config.strategy_id), account
        )

        if account and hasattr(strategy_cls, "meta"):
            strategy_exchange = getattr(strategy_cls.meta, "exchange", "KRX")
            strategy_name = getattr(strategy_cls.meta, "name", config.strategy_id)

            from ante.strategy.validator import validate_exchange

            validate_exchange(
                strategy_exchange=strategy_exchange,
                account_exchange=account.exchange,
                strategy_name=strategy_name,
                account_name=account.name,
            )

        made_snapshot = made_ctx = False
        try:
            if self._snapshot and source_path:
                from ante.strategy.loader import StrategyLoader

                made_snapshot = True
                snapshot_path = self._snapshot.create(config.bot_id, source_path)
                strategy_cls = StrategyLoader.load(snapshot_path)
                logger.info(
                    "스냅샷에서 전략 로드: %s → %s",
                    source_path,
                    snapshot_path,
                )

            if ctx is None:
                if self._context_factory is None:
                    msg = "ctx 또는 context_factory 중 하나는 필수입니다"
                    raise BotError(msg)
                made_ctx = True
                ctx = self._context_factory.create(config)

            await self._save_bot_config(config)
        except BaseException:
            self._undo_create(config.bot_id, made_snapshot, made_ctx)
            raise

        bot = self._register_new_bot(config, strategy_cls, ctx, account)

        if (
            self._signal_key_manager
            and hasattr(strategy_cls, "meta")
            and getattr(strategy_cls.meta, "accepts_external_signals", False)
        ):
            signal_key = await self._signal_key_manager.generate(config.bot_id)
            logger.info(
                "시그널 키 자동 발급: bot=%s key=%s...",
                config.bot_id,
                signal_key[:8],
            )

        logger.info("봇 생성: %s (전략: %s)", config.bot_id, config.strategy_id)
        return bot

    def _undo_create(self, bot_id: str, snapshot: bool, virtual: bool) -> None:
        """실패한 생성이 만든 스냅샷과 가상 실행기 등록을 치운다."""
        if snapshot and self._snapshot is not None:
            self._snapshot.cleanup(bot_id)
        executor = getattr(self._context_factory, "_virtual_executor", None)
        if virtual and executor:
            executor.unregister_bot(bot_id)

    async def update_bot(self, bot_id: str, **kwargs: Any) -> Bot:
        """봇 설정 수정. 감독자의 편집 구간에서 돈다(쉼이 아니면 ``BotStateConflict``).

        kwargs의 None은 무시하고 나머지를 기존 config에 병합해 새 ``BotConfig``로
        저장한다. 현재와 다른 ``account_id``는 ``BotImmutableFieldError``(같은 값은
        통과). ``strategy_id``가 바뀌면 레지스트리·거래소 호환 검증 뒤 실행 코드도
        교체한다. ``budget``은 그 계좌 Treasury의 ``update_budget``으로 바꾼다.
        저장이나 예산이 실패하면 설정을 되돌린다(그 사이 다른 수정이 끼었거나, 전략을
        바꿨는데 그 사이 봇이 시작됐으면 되돌리지 않는다).
        """
        return await self._update_supervised(bot_id, kwargs)

    async def _update_in_edit(self, bot_id: str, kwargs: dict[str, Any]) -> None:
        """편집 구간 안의 설정 수정의 몸."""
        bot = self._get_bot(bot_id)
        new_budget = kwargs.pop("budget", None)

        updates = {k: v for k, v in kwargs.items() if v is not None}

        if not updates and new_budget is None:
            return

        new_account_id = updates.get("account_id")
        if new_account_id is not None and new_account_id != bot.config.account_id:
            raise BotImmutableFieldError(
                "account_id 는 생성 후 변경할 수 없습니다 (treasury 예산·"
                "broker credential·포지션이 account-bound). 변경하려면 봇을 "
                f"삭제한 뒤 새 bot_id로 다시 만드세요: {bot_id} "
                f"(현재: {bot.config.account_id}, 요청: {new_account_id})"
            )

        old_config = bot.config
        effective_account_id = updates.get("account_id", old_config.account_id)
        new_strategy_id = updates.get("strategy_id")
        new_strategy_cls = None
        if new_strategy_id is not None and new_strategy_id != old_config.strategy_id:
            new_strategy_cls = await self._prepare_strategy(
                bot_id,
                account_id=effective_account_id,
                strategy_id=new_strategy_id,
            )
            await self._revoke_stale_key_before_receiving(bot, new_strategy_cls)

        config_fields = {
            "bot_id": old_config.bot_id,
            "strategy_id": old_config.strategy_id,
            "name": old_config.name,
            "account_id": old_config.account_id,
            "interval_seconds": old_config.interval_seconds,
            "auto_restart": old_config.auto_restart,
            "max_restart_attempts": old_config.max_restart_attempts,
            "restart_cooldown_seconds": old_config.restart_cooldown_seconds,
            "step_timeout_seconds": old_config.step_timeout_seconds,
            "max_signals_per_step": old_config.max_signals_per_step,
        }
        config_fields.update(updates)
        new_config = BotConfig(**config_fields)  # type: ignore[arg-type]
        old_strategy_cls = bot._strategy_cls
        if new_strategy_cls is not None:
            bot.rebind_strategy(new_config.strategy_id, new_strategy_cls)
        bot.config = new_config

        committed_snapshot = dataclasses.replace(new_config)

        try:
            await self._save_bot_config(new_config)
        except (Exception, asyncio.CancelledError):
            if bot.config is new_config and (
                new_strategy_cls is None
                or self._restore_strategy(bot, old_config.strategy_id, old_strategy_cls)
            ):
                bot.config = old_config
            raise

        if new_budget is not None:
            try:
                from ante.treasury.exceptions import TreasuryNotConfiguredError

                if self._treasury_manager is None:
                    raise TreasuryNotConfiguredError("treasury manager not configured")
                try:
                    treasury = self._treasury_manager.get(new_config.account_id)
                except KeyError as ke:
                    raise TreasuryNotConfiguredError(
                        f"treasury not configured for account {new_config.account_id}"
                    ) from ke
                await treasury.update_budget(bot_id, new_budget)
            except (Exception, asyncio.CancelledError):
                if bot.config is new_config and bot.config == committed_snapshot:
                    if new_strategy_cls is None or self._restore_strategy(
                        bot, old_config.strategy_id, old_strategy_cls
                    ):
                        await self._rollback_update(bot, old_config)
                elif bot.config is not new_config:
                    logger.warning(
                        "update_bot rollback skipped for bot_id=%s: "
                        "concurrent update detected (bot.config is not "
                        "this request's new_config).",
                        bot_id,
                    )
                else:
                    logger.warning(
                        "rollback skipped: bot.config mutated in-place "
                        "after commit (bot_id=%s).",
                        bot_id,
                    )
                raise

        if new_strategy_cls is not None:
            await self._revoke_key_unless_receiving(bot, new_strategy_cls)
        logger.info("봇 설정 수정: %s (변경: %s)", bot_id, list(updates.keys()))

    async def assign_strategy(self, bot_id: str, strategy_id: str) -> None:
        """봇에 전략 배정.

        실행 중이면 정지하고, 감독자의 편집 구간에서 전략 교체와 저장을 한 뒤, 그 사이
        다른 의도가 없었으면 다시 시작한다. 실행 중이 아니면 교체와 저장만 한다(쉼이
        아니면 ``BotStateConflict``). 재시작 앞에서 계좌가 정지면
        ``AccountSuspendedError``이고, 저장은 끝났으므로 봇은 새 전략에 묶인 채(DB 포함)
        정지 상태로 남는다. 저장은 ``_save_bot_config``로 ``bots.strategy_id``와
        ``config_json``을 함께 갱신한다.
        """
        await self._assign_supervised(bot_id, strategy_id)

    async def change_strategy(self, bot_id: str, strategy_id: str) -> None:
        """중지 상태 봇의 전략 교체.

        감독자의 편집 구간에서 전략 ID와 실행 코드를 교체하고 저장한다. 쉼이 아니면
        ``BotStateConflict``.
        """
        await self._edit_supervised(bot_id, self._change_in_edit, strategy_id)

    async def _change_in_edit(self, bot_id: str, strategy_id: str) -> None:
        """편집 구간 안의 전략 교체의 몸."""
        bot = self._get_bot(bot_id)
        strategy_cls = await self._prepare_strategy(
            bot_id, account_id=bot.config.account_id, strategy_id=strategy_id
        )
        await self._revoke_stale_key_before_receiving(bot, strategy_cls)
        await self._rebind_and_save(bot, strategy_id, strategy_cls)
        await self._revoke_key_unless_receiving(bot, strategy_cls)

        logger.info("전략 교체: bot=%s strategy=%s", bot_id, strategy_id)

    async def resume_bot(self, bot_id: str) -> None:
        """중지/에러 상태 봇 재시작: 재개의 사유로 실행의 의도를 넣는다.

        계좌가 정지면 ``AccountSuspendedError``. 감독자의 거부는 관리자의 예외로
        바꿔 올린다.
        """
        await self._run_supervised(bot_id, IntentReason.APPROVAL)

    async def start_bot(self, bot_id: str) -> None:
        """봇 시작: 명령의 사유로 실행의 의도를 넣는다.

        목록에 없으면 ``BotNotFoundError``, 계좌가 정지면 ``AccountSuspendedError``.
        감독자의 거부는 관리자의 예외로 바꿔 올린다.
        """
        await self._run_supervised(bot_id, IntentReason.COMMAND)

    async def _refuse_suspended_account(self, bot: Bot) -> None:
        """계좌 서비스가 있고 봇의 계좌가 정지면 ``AccountSuspendedError``."""
        if self._account_service is None:
            return
        account = await self._account_service.get(bot.config.account_id)
        if account.status == AccountStatus.SUSPENDED:
            raise AccountSuspendedError(
                f"정지된 계좌 '{bot.config.account_id}'의 봇은 시작할 수 없습니다: "
                f"{bot.bot_id}"
            )

    async def stop_bot(
        self,
        bot_id: str,
        *,
        suppress_notification: bool = False,
        reason: IntentReason = IntentReason.COMMAND,
    ) -> StopCleanup | None:
        """봇 중지. 주문 정리 결과를 돌려준다.

        suppress_notification이 True이면 명령의 사유를 텔레그램으로 바꿔 이 정지의
        「봇 중지」 알림을 내지 않는다(주문 정리는 그대로 한다). 감독자의 거부는
        관리자의 예외로 바꿔 올린다. 정리를 건너뛰었으면 ``None``.
        """
        return await self._stop_supervised(bot_id, reason, suppress_notification)

    def request_stop(self, bot_id: str) -> None:
        """텔레그램의 정지의 의도를 그 봇의 감독자에 넣기만 한다(답을 기다리지 않는다).

        감독자가 없으면 아무것도 하지 않는다.
        """
        supervisor = self._supervisors.get(bot_id)
        if supervisor is not None:
            supervisor.put(Intent(Desired.STOP, IntentReason.TELEGRAM, None))

    async def delete_bot(self, bot_id: str) -> StopCleanup | None:
        """봇 삭제. 실행 중이면 먼저 중지한다. 포지션을 두는 soft 삭제다."""
        return await self._delete_supervised(bot_id)

    async def remove_bot(self, bot_id: str) -> StopCleanup | None:
        """봇 삭제. delete_bot()의 별칭 (하위 호환)."""
        return await self._delete_supervised(bot_id)

    async def stop_all(self) -> None:
        """모든 봇 중지. 서버 종료이므로 미체결 주문을 새로 취소하지 않는다.

        진행 중인 계좌 정지의 주문 정리는 취소하고, 봇들이 가라앉기와 남은 정리를
        한 상한 안에서 기다린다.
        """
        await self._stop_all_supervised()

    def end_hooks(self, *, every: bool = False) -> set[asyncio.Task[None]]:
        """모든 봇의 훅의 줄을 닫고 끊는다. ``every`` 가 아니면 제출 중인 것은 둔다."""
        bots = [e._bot for e in (*self._executors.values(), *self._retired)]
        kept = {b: () if every else self._read_pending_submits(b.bot_id) for b in bots}
        return {task for bot in bots for task in bot.cut_hooks(kept[bot])}

    async def close_hooks(self) -> None:
        """남은 훅을 제출 중이어도 끊고 잠시만 기다린다. 두 번 불러도 같다."""
        tasks = self.end_hooks(every=True)
        if tasks and (left := (await asyncio.wait(tasks, timeout=1.0))[1]):
            logger.warning("출구 — 끊어도 끝나지 않은 훅 %d개", len(left))

    def list_bots(self) -> list[dict[str, Any]]:
        """봇 목록 조회."""
        return [bot.get_info() for bot in self._bots.values()]

    def get_bot(self, bot_id: str) -> Bot | None:
        """봇 조회. 없으면 None."""
        return self._bots.get(bot_id)

    def is_bot_deleting(self, bot_id: str) -> bool:
        """목록에 있는 봇이 삭제 중이거나 삭제가 멈춘 상태인지 돌려준다."""
        return self._standing(bot_id) is Standing.DELETING

    def refuses(self, bot_id: str, departure: str, run: object = None) -> bool:
        """관문: 그 봇의 것을 내지 않아야 하면 참. ``run`` 이 멈췄는지도 본다."""
        return not departs(Departure(departure), self._standing(bot_id, run))

    async def may_revive(self, bot_id: str, order_id: str) -> bool:
        """추적을 되살려도 되는 주문인지. 삭제와 정지의 표지를 저장된 것과 함께 본다."""
        saved = await self._desired.may_revive(bot_id, order_id)
        executor = self._executors.get(bot_id)
        if executor is not None and executor.unmarked(order_id):
            return False
        return saved and self._standing(bot_id) is not Standing.DELETING

    def running(self, bot_id: str) -> object:
        """그 봇의 멈추지 않은 실행. 없으면 ``None`` 이다."""
        run = getattr(self._bots.get(bot_id), "_run", None)
        return None if run is None or run.stopped else run

    def moment(self, bot_id: str) -> BotMoment | None:
        """그 봇의 지금의 때(메모리만 읽는다). ``refuses`` 에 주면 지금과 견준다."""
        supervisor = self._supervisors.get(bot_id)
        if supervisor is None:
            return None
        stopping = supervisor.blocking or supervisor.state.stage is Stage.STOPPING
        return BotMoment(self.running(bot_id), supervisor.stops, stopping)

    def _standing(self, bot_id: str, run: object = None) -> Standing:
        """목록에서 본 그 봇의 처지."""
        bot = self._bots.get(bot_id)
        if bot is None:
            return Standing.ABSENT
        if bot.deleting:
            return Standing.DELETING
        stopped = getattr(run, "stopped", False)
        if isinstance(run, BotMoment):
            stopped = run.stopping or run != self.moment(bot_id)
        return Standing.STOPPED if stopped else Standing.LISTED

    def _get_bot(self, bot_id: str) -> Bot:
        """봇 조회. 없으면 예외."""
        bot = self._bots.get(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        return bot

    def _require_registered(self, bot: Bot) -> None:
        """삭제 중이거나 삭제된 봇이면 ``BotNotFoundError``를 올린다."""
        if bot.deleting:
            raise BotNotFoundError(bot.bot_id)

    async def _prepare_strategy(
        self,
        bot_id: str,
        *,
        account_id: str,
        strategy_id: str,
        restoring: bool = False,
    ) -> type[Strategy]:
        """전략을 조회·로드·검사한 뒤 스냅샷에서 로드한 클래스를 돌려준다."""
        registry = StrategyRegistry(self._db)
        await registry.initialize()
        record = await registry.get(strategy_id)
        if record is None:
            from ante.strategy.exceptions import StrategyNotFoundError

            raise StrategyNotFoundError(f"전략 미발견: {strategy_id}")

        from ante.strategy.loader import StrategyLoader
        from ante.strategy.validator import validate_exchange

        source_path = Path(record.filepath)
        strategy_cls = StrategyLoader.load(source_path)

        account = None
        if self._account_service is not None:
            account = await self._account_service.get(account_id)
            strategy_exchange = getattr(
                getattr(strategy_cls, "meta", None), "exchange", "KRX"
            )
            strategy_name = getattr(
                getattr(strategy_cls, "meta", None), "name", strategy_id
            )
            validate_exchange(
                strategy_exchange=strategy_exchange,
                account_exchange=account.exchange,
                strategy_name=strategy_name,
                account_name=account.name,
            )
        if not restoring:
            self._refuse_unassignable(strategy_id, record, account)

        if self._snapshot is None:
            return strategy_cls
        return StrategyLoader.load(self._snapshot.create(bot_id, source_path))

    def _refuse_unassignable(
        self, strategy_id: str, record: StrategyRecord | None, account: Any
    ) -> None:
        """새로 묶을 전략을 거른다 — 폐기는 언제나, 실전 계좌는 채택만 받는다."""
        if record is not None and record.status == StrategyStatus.ARCHIVED:
            raise StrategyNotAdoptedError(
                f"폐기된 전략은 봇에 배정할 수 없습니다: {strategy_id}"
            )
        if self._account_service is None:
            return
        if getattr(account, "trading_mode", None) == TradingMode.VIRTUAL:
            return
        if record is None:
            raise StrategyNotAdoptedError(
                f"전략이 adopted 상태가 아닙니다: {strategy_id} (미등록)"
            )
        if record.status != StrategyStatus.ADOPTED:
            raise StrategyNotAdoptedError(
                f"전략이 adopted 상태가 아닙니다: {strategy_id} ({record.status.value})"
            )

    async def _rebind_and_save(
        self, bot: Bot, strategy_id: str, strategy_cls: type[Strategy]
    ) -> None:
        """봇에 전략을 묶고 저장한다. 저장이 실패하면 옛 전략으로 되돌린다."""
        old_strategy_id = bot.config.strategy_id
        old_strategy_cls = bot._strategy_cls
        bot.rebind_strategy(strategy_id, strategy_cls)
        bot.config.strategy_id = strategy_id
        try:
            await self._save_bot_config(bot.config)
        except (Exception, asyncio.CancelledError):
            if self._restore_strategy(bot, old_strategy_id, old_strategy_cls):
                bot.config.strategy_id = old_strategy_id
            raise

    async def _revoke_key_unless_receiving(
        self, bot: Bot, strategy_cls: type[Strategy]
    ) -> None:
        """교체로 묶은 전략이 외부 시그널을 받지 않으면 봇의 시그널 키를 폐기한다."""
        if self._signal_key_manager is None:
            return
        meta = getattr(strategy_cls, "meta", None)
        if getattr(meta, "accepts_external_signals", False):
            return
        await self._signal_key_manager.revoke(bot.bot_id)

    async def _revoke_stale_key_before_receiving(
        self, bot: Bot, strategy_cls: type[Strategy]
    ) -> None:
        """새 전략이 받고 지금 묶인 전략이 받지 않으면 봇에 남은 낡은 키를 폐기한다."""
        if self._signal_key_manager is None:
            return
        new_meta = getattr(strategy_cls, "meta", None)
        if not getattr(new_meta, "accepts_external_signals", False):
            return
        old_meta = getattr(bot._strategy_cls, "meta", None)
        if getattr(old_meta, "accepts_external_signals", False):
            return
        if await self._signal_key_manager.revoke(bot.bot_id):
            logger.info("받는 전략으로 교체 전 낡은 시그널 키 폐기: bot=%s", bot.bot_id)

    async def _rollback_update(self, bot: Bot, old_config: BotConfig) -> None:
        """``update_bot``의 메모리 설정을 되돌리고 DB에도 옛 설정을 저장한다."""
        bot.config = old_config
        try:
            await self._save_bot_config(old_config)
        except Exception:
            logger.exception(
                "update_bot rollback DB save failed for "
                "bot_id=%s; memory was rolled back but DB "
                "may diverge.",
                bot.bot_id,
            )

    def _restore_strategy(
        self, bot: Bot, strategy_id: str, strategy_cls: type[Strategy]
    ) -> bool:
        """옛 전략으로 되돌린다. 그 사이 봇이 시작됐으면 되돌리지 않고 False."""
        try:
            bot.rebind_strategy(strategy_id, strategy_cls)
        except BotStateConflict:
            logger.warning(
                "전략 되돌림 생략: 봇 %s가 그 사이 시작됨 (설정·실행 코드는 %s)",
                bot.bot_id,
                bot.config.strategy_id,
            )
            return False
        return True

    def _schedule_suspension_cleanup(self, account_id: str) -> None:
        """계좌의 정리 태스크를 띄운다(살아 있으면 끝난 뒤 한 번 더 돌게 한다)."""
        if self._shutting_down:
            return
        task = self._suspension_cleanups.get(account_id)
        if task is not None and not task.done():
            self._suspension_rerun.add(account_id)
            return
        self._suspension_cleanups[account_id] = asyncio.create_task(
            self._run_suspension_cleanup(account_id),
            name=f"suspension-cleanup-{account_id}",
        )

    async def _run_suspension_cleanup(self, account_id: str) -> None:
        """정리 태스크 본문: 회차마다 돌고, 그 사이 정지가 예약한 재실행만 더 돈다."""
        task = asyncio.current_task()
        try:
            while True:
                await self._sweep_round(account_id)
                if self._shutting_down or account_id not in self._suspension_rerun:
                    return
                self._suspension_rerun.discard(account_id)
        finally:
            if self._suspension_cleanups.get(account_id) is task:
                del self._suspension_cleanups[account_id]
            self._suspension_rerun.discard(account_id)

    async def _sweep_round(self, account_id: str) -> None:
        """정리 한 회차와 결과 알림. 예외는 로그와 critical 알림(취소는 다시 올린다)."""
        try:
            cleanup = await self._sweep_account(account_id)
            await self._notify_sweep(account_id, cleanup)
        except asyncio.CancelledError:
            logger.warning("계좌 정지 — 주문 정리 취소: account=%s", account_id)
            raise
        except Exception:
            logger.exception("계좌 정지 — 주문 정리 실패: account=%s", account_id)
            await self._notify_cleanup_failure(account_id)

    async def _sweep_account(self, account_id: str) -> StopCleanup:
        """계좌의 열린 주문마다 취소를 요청한다(실행 중인 봇의 주문은 건너뛴다)."""
        cleanup = StopCleanup()
        tracker = self._order_tracker
        if tracker is None:
            return cleanup
        try:
            records = await tracker.get_open_orders(account_id)
        except Exception:
            logger.exception("계좌 정지 — 열린 주문 조회 실패: account=%s", account_id)
            return dataclasses.replace(cleanup, lookup_failed=True)

        async def lane(orders: list[OrderTrackerRecord]) -> None:
            nonlocal cleanup
            for record in orders:
                outcome = "skipped"
                if not self._sweep_skips(record):
                    outcome = await self._request_cancel(
                        record, "account_suspended", skip=self._sweep_skips
                    )
                cleanup = _tally(cleanup, outcome)

        ordered = sorted(records, key=lambda r: r.number_unknown)
        await in_lanes(ordered, lambda r: cancels_past_breaker(r.order_type), lane)
        logger.info(
            "계좌 정지 주문 정리: account=%s 취소 %d건, 실패 %d건, 건너뜀 %d건",
            account_id,
            cleanup.cancelled,
            cleanup.failed,
            cleanup.skipped,
        )
        return cleanup

    def _sweep_skips(self, record: OrderTrackerRecord) -> bool:
        """계좌 정지 정리가 건너뛰는 주문(봇이 실행 중)인지."""
        bot = self._bots.get(record.bot_id)
        return bot is not None and bot.status == BotStatus.RUNNING

    async def _notify_sweep(self, account_id: str, cleanup: StopCleanup) -> None:
        """계좌 정지 정리 결과 알림 한 건(정리할 것이 없었으면 내지 않는다)."""
        if cleanup == StopCleanup():
            return
        warn = cleanup.failed or cleanup.skipped or cleanup.lookup_failed
        await self._eventbus.publish(
            NotificationEvent(
                level="warning" if warn else "info",
                title="계좌 정지 — 주문 정리 결과",
                message="\n".join([f"계좌 `{account_id}`", *cleanup.summary_lines()]),
                category="system",
            )
        )

    async def _notify_cleanup_failure(self, account_id: str) -> None:
        """정리 실패의 critical 알림(발행이 실패하면 로그만 남긴다)."""
        try:
            await self._eventbus.publish(
                NotificationEvent(
                    level="critical",
                    title="계좌 정지 — 주문 정리 실패, 직접 확인 필요",
                    message=(
                        f"계좌 `{account_id}`\n"
                        "열린 주문 정리가 예외로 끝났습니다. "
                        "남은 미체결 주문을 직접 확인하세요."
                    ),
                    category="system",
                )
            )
        except Exception:
            logger.exception("계좌 정지 — 정리 실패 알림 발행 실패: %s", account_id)

    async def _request_cancel(
        self,
        record: OrderTrackerRecord,
        reason: str,
        skip: Callable[[OrderTrackerRecord], bool] | None = None,
        *,
        wait: bool = False,
        retry: bool = False,
    ) -> str:
        """취소의 유일한 출구: 진행 중(wait면 기다림)·skip은 skipped, 맡긴 것은 sent."""
        order_id = record.order_id
        in_flight = self._cancelling_order_ids.get(order_id)
        waits = (1 + (order_id in self._handed)) if wait else 0
        while in_flight is not None and waits:
            waits -= 1
            await in_flight.wait()
            in_flight = self._cancelling_order_ids.get(order_id)
        if in_flight is not None:
            if (handed := self._handed.get(order_id)) is not None:
                handed.append((record, reason, skip))
            return "skipped"
        done = asyncio.Event()
        self._cancelling_order_ids[order_id] = done
        try:
            if not await self._still_open(order_id):
                return "closed"
            if skip is not None and skip(record):
                return "skipped"
            if self.waits(record, note=not retry and not wait):
                return "sent"
            self.met.pop(order_id, None)
            event = OrderCancelEvent(
                account_id=record.account_id,
                bot_id=record.bot_id,
                strategy_id=record.strategy_id,
                order_id=order_id,
                reason=reason,
                retry=retry,
            )
            try:
                await self._eventbus.publish(event)
            except (KeyboardInterrupt, SystemExit, GeneratorExit):
                raise
            except BaseException as end:
                if isinstance(end, Exception) or cancel_requested():
                    raise
                logger.warning(
                    "취소 요청의 구독자가 끝남[%s] — 추적기의 상태로 센다: %s",
                    type(end).__name__,
                    order_id,
                    exc_info=True,
                )
            return await self._cancel_outcome(order_id)
        finally:
            self._cancelling_order_ids.pop(order_id, None)
            done.set()

    def waits(self, record: OrderTrackerRecord, note: bool = False) -> bool:
        """확인이 맡고 있는지. ``note`` 면 끝난 뒤의 회차가 보낼 것으로 적는다."""
        held = self._confirm is not None and self._confirm.holds(record.order_id)
        if held and note:
            self.met[record.order_id] = record
        return held

    def confirming(self, account_id: str, mine: set[str]) -> bool:
        """``mine`` 이 아닌 취소가 그 계좌에 나가 있거나 확인을 기다리는지."""
        return self._confirm is not None and self._confirm.busy(account_id, mine)

    async def recancel(
        self,
        record: OrderTrackerRecord,
        reason: str,
        skip: Callable[[OrderTrackerRecord], bool],
    ) -> str:
        """남은 주문을 한 번 다시 취소하고, 끝나지 않았으면 맡은 취소를 곧바로 낸다."""
        order_id = record.order_id
        if order_id in self._cancelling_order_ids:
            return "skipped"
        handed = self._handed[order_id] = []
        try:
            outcome = await self._request_cancel(record, reason, skip, retry=True)
        except Exception:
            logger.exception("남은 주문의 다시 취소 실패: %s", order_id)
            outcome = "failed"
        finally:
            del self._handed[order_id]
        valid = [(why, no) for _, why, no in handed if no is None or not no(record)]
        if outcome in ("cancelled", "closed") or not valid:
            return outcome
        return await self._request_cancel(
            record,
            valid[0][0],
            lambda r: all(no is not None and no(r) for _, no in valid),
        )

    def may_hand(self, account_id: str) -> bool:
        """그 계좌의 정리가 취소를 맡겼거나 맡길 수 있다."""
        lists = self._handed.values()
        waiting = any(r.account_id == account_id for rows in lists for r, _, _ in rows)
        return waiting or self._cleaning(account_id)

    def is_cleaning(self, account_id: str) -> bool:
        """이 계좌의 남은 주문의 회차가 비킬 때다: 다른 정리가 돌거나 종료 중이다."""
        return self._shutting_down or self._cleaning(account_id)

    def _cleaning(self, account_id: str) -> bool:
        """그 계좌에 정지·삭제 중인 봇이 있거나 계좌의 정리가 돌고 있다."""
        task = self._suspension_cleanups.get(account_id)
        if task is not None and not task.done():
            return True
        return any(
            not supervisor.closed
            and supervisor.state.stage in (Stage.STOPPING, Stage.DELETING)
            for supervisor in self._account_supervisors(account_id)
        )

    def _owed_now(self, bot_id: str) -> Owed | None:
        """목록에 있는 봇의 상태와 계좌의 지금 상태에서 다시 취소할 것."""
        supervisor = self._supervisors[bot_id]
        state = supervisor.state
        if state.account_suspended and self._account_service is not None:
            halted = self._is_suspended(self._bots[bot_id].config.account_id)
            state = dataclasses.replace(state, account_suspended=halted)
        mark = self._executors[bot_id].mark
        return _owed(state, mark, closed=supervisor.closed)

    def still_owed(self, bot_id: str, account_id: str, owed: Owed) -> bool:
        """``owed_of`` 의 답이 지금도 그대로인지(보내기 직전에 기다림 없이 본다)."""
        if bot_id in self._bots:
            return owed.listed and self._owed_now(bot_id) == owed
        halted = owed.reason == _SUSPENDED
        return not owed.listed and self._is_suspended(account_id) is halted

    def _is_suspended(self, account_id: str) -> bool:
        """계좌가 정지돼 있는지. 계좌를 모르면 거짓이다."""
        if self._account_service is None:
            return False
        account = self._account_service.get_sync(account_id)
        return account is not None and account.status == AccountStatus.SUSPENDED

    async def _saved_mark(
        self, bot_id: str, account_id: str, row: DesiredRow | None
    ) -> StopMark:
        """저장된 행의 정지가 취소하기로 한 주문. 가를 수 없으면 주문이 없다."""
        tracker, last, sent = self._order_tracker, last_order(row), sent_orders(row)
        if row is None or tracker is None or not (last or sent):
            return StopMark()
        orders = await tracker.open_through(account_id, bot_id, last, sent)
        return StopMark(row.updated_at, orders, last, sent)

    async def owed_of(self, bot_id: str, account_id: str) -> Owed | None:
        """그 봇의 열린 주문 가운데 다시 취소할 것. 목록에 없으면 저장된 행을 읽는다."""
        if bot_id in self._bots:
            return self._owed_now(bot_id)
        row = await self._desired.load(bot_id)
        mark = await self._saved_mark(bot_id, account_id, row)
        suspended = self._is_suspended(account_id)
        state = unlisted(saved_of(row), account_suspended=suspended)
        return _owed(state, mark, listed=False)

    async def _still_open(self, order_id: str) -> bool:
        """추적기의 열린 주문 정의로 다시 확인한다(조회가 실패하면 열린 것으로 본다)."""
        tracker = self._order_tracker
        assert tracker is not None
        try:
            current = await tracker.get(order_id)
        except Exception:
            logger.exception("취소 전 주문 조회 실패: %s", order_id)
            return True
        return current is not None and current.status in _OPEN_ORDER_STATUSES

    async def _cancel_outcome(self, order_id: str) -> str:
        """추적기에서 취소됐으면 cancelled, 열렸고 맡긴 것이면 sent, 아니면 failed."""
        tracker = self._order_tracker
        assert tracker is not None
        try:
            after = await tracker.get(order_id)
        except Exception:
            logger.exception("봇 정지 — 취소 결과 조회 실패: %s", order_id)
            return "failed"
        if after is not None and after.status == "cancelled":
            return "cancelled"
        held = self._confirm is not None and self._confirm.holds(order_id)
        return "sent" if held and after is not None and after.is_open else "failed"

    async def _confirmed(self, order_ids: list[str], seconds: float) -> list[str]:
        """보낸 취소의 확인을 그 시간까지만 기다린 뒤의 결과들."""
        if self._confirm is not None and seconds > 0:
            waits = asyncio.ensure_future(self._confirm.ended(order_ids))
            deadline = asyncio.ensure_future(self._sleep(seconds))
            try:
                await _within(deadline, [waits])
            finally:
                deadline.cancel()
                waits.cancel()
        return [await self._cancel_outcome(order_id) for order_id in order_ids]

    async def get_signal_key(self, bot_id: str) -> str | None:
        """봇의 시그널 키 조회. 현재 전략이 외부 시그널을 받지 않으면 ``None``."""
        if not self._signal_key_manager:
            return None
        bot = self._get_bot(bot_id)
        meta = await self._strategy_meta(bot)
        if not getattr(meta, "accepts_external_signals", False):
            return None
        return await self._signal_key_manager.get_key(bot_id)

    async def validate_signal_key(self, key: str) -> str | None:
        """``signal.connect`` 핸드셰이크 게이트① — signal key → bot_id 검증.

        * manager 구성 + key hit → ``bot_id``.
        * manager 구성 + key miss → ``None`` (핸들러가 ``InvalidSignalKey``
          로 변환; 본 메서드는 raise 하지 않음).
        * manager 미구성(``_signal_key_manager is None``) →
          ``SignalKeyManagerNotConfigured`` (generic ``BotError`` /
          EXECUTION_ERROR fold 회피). 키는 로깅/메시지에 노출하지 않는다.
        """
        if self._signal_key_manager is None:
            raise SignalKeyManagerNotConfigured()
        return await self._signal_key_manager.validate_key(key)

    async def rotate_signal_key(self, bot_id: str) -> str:
        """시그널 키 재발급. 새 키를 돌려준다.

        키 관리자가 없으면 ``BotError``. 전략이 외부 시그널을 받지 않으면
        ``create_bot``의 자동 발급과 같은 판정으로 ``BotNotAcceptingSignals``(고아
        키를 만들지 않는다). 같은 봇의 삭제가 진행 중이면 다른 거부보다 먼저
        ``BotNotFoundError`` — 판정은 키를 쓰기 직전에 한 번이고 그 사이에 기다림이
        없다. 키를 쓴 뒤 그 봇의 채널 세대를 올리고 채널을 닫는다.
        """
        if not self._signal_key_manager:
            raise BotError("SignalKeyManager가 설정되지 않았습니다")
        bot = self._get_bot(bot_id)
        cancelled = False
        try:
            meta = await self._strategy_meta(bot)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled:
                self._require_registered(bot)
        if not getattr(meta, "accepts_external_signals", False):
            raise BotNotAcceptingSignals(
                f"이 봇의 전략은 외부 시그널을 받지 않습니다: "
                f"bot_id={bot_id}, strategy_id={bot.config.strategy_id}"
            )

        new_key = await self._signal_key_manager.rotate(bot_id)
        reg = self._signal_channel_registry
        if reg is not None:
            reg.bump_generation(bot_id)
            reg.close_bot(bot_id, "rotated")
        return new_key

    async def _strategy_meta(self, bot: Bot) -> Any:
        """봇에 지금 묶인 전략의 meta(인스턴스 → 클래스 → 레지스트리 로드 순)."""
        strategy = getattr(bot, "strategy", None)
        if strategy is not None:
            meta = getattr(strategy, "meta", None)
            if meta is not None:
                return meta
        strategy_cls = getattr(bot, "_strategy_cls", None)
        if strategy_cls is not None:
            meta = getattr(strategy_cls, "meta", None)
            if meta is not None:
                return meta
        from ante.strategy.loader import StrategyLoader
        from ante.strategy.registry import StrategyRegistry

        registry = StrategyRegistry(self._db)
        await registry.initialize()
        record = await registry.get(bot.config.strategy_id)
        if record is None:
            raise BotError(f"전략 미발견: {bot.config.strategy_id}")
        loaded_cls = StrategyLoader.load(Path(record.filepath))
        return getattr(loaded_cls, "meta", None)

    def get_restart_count(self, bot_id: str) -> int:
        """봇의 현재 재시작 시도 횟수."""
        return self._restart_count_supervised(bot_id)

    def _register_bot_events(self, bot: Bot) -> None:
        """봇의 이벤트 핸들러 등록."""
        from ante.eventbus.events import (
            ExternalSignalEvent,
            OrderCancelFailedEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderFilledEvent,
            OrderModifyExecutedEvent,
            OrderModifyRejectedEvent,
            OrderRejectedEvent,
            OrderSubmittedEvent,
        )

        self._eventbus.subscribe(OrderFilledEvent, bot.on_order_filled)
        self._eventbus.subscribe(ExternalSignalEvent, bot.on_external_signal)
        for event_type in (
            OrderSubmittedEvent,
            OrderRejectedEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderCancelFailedEvent,
            OrderModifyExecutedEvent,
            OrderModifyRejectedEvent,
        ):
            self._eventbus.subscribe(event_type, bot.on_order_update)

    def _unregister_bot_events(self, bot: Bot) -> None:
        """봇의 이벤트 핸들러 해제. 훅의 줄을 닫고 도는 전략의 코드를 끊는다."""
        from ante.eventbus.events import (
            ExternalSignalEvent,
            OrderCancelFailedEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderFilledEvent,
            OrderModifyExecutedEvent,
            OrderModifyRejectedEvent,
            OrderRejectedEvent,
            OrderSubmittedEvent,
        )

        self._eventbus.unsubscribe(OrderFilledEvent, bot.on_order_filled)
        self._eventbus.unsubscribe(ExternalSignalEvent, bot.on_external_signal)
        for event_type in (
            OrderSubmittedEvent,
            OrderRejectedEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderCancelFailedEvent,
            OrderModifyExecutedEvent,
            OrderModifyRejectedEvent,
        ):
            self._eventbus.unsubscribe(event_type, bot.on_order_update)
        bot.cut_hooks()

    async def _save_bot_config(self, config: BotConfig) -> None:
        """봇 설정 DB 저장. 삭제가 끝난 봇의 행은 고치지 않는다."""
        config_dict = {
            "bot_id": config.bot_id,
            "name": config.name,
            "strategy_id": config.strategy_id,
            "account_id": config.account_id,
            "interval_seconds": config.interval_seconds,
            "auto_restart": config.auto_restart,
            "max_restart_attempts": config.max_restart_attempts,
            "restart_cooldown_seconds": config.restart_cooldown_seconds,
            "step_timeout_seconds": config.step_timeout_seconds,
            "max_signals_per_step": config.max_signals_per_step,
        }
        await self._db.execute(
            """INSERT INTO bots
               (bot_id, name, strategy_id, account_id, config_json)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(bot_id) DO UPDATE SET
                 name = excluded.name,
                 strategy_id = excluded.strategy_id,
                 account_id = excluded.account_id,
                 config_json = excluded.config_json,
                 updated_at = datetime('now')
               WHERE bots.status IS NOT 'deleted'""",
            (
                config.bot_id,
                config.name,
                config.strategy_id,
                config.account_id,
                json.dumps(config_dict),
            ),
        )

    def _register_supervised(
        self,
        config: BotConfig,
        strategy_cls: type[Strategy],
        ctx: StrategyContext,
        account: Any,
        row: DesiredRow | None,
        mark: StopMark = StopMark(),
    ) -> Bot:
        """새 길의 등록: 봇과 실행기와 감독자를 만들어 잇고 감독자를 띄운다."""
        bot_id = config.bot_id
        bot = Bot(
            config=config,
            strategy_cls=strategy_cls,
            ctx=ctx,
            eventbus=self._eventbus,
            exchange=account.exchange if account else "",
            trading_mode=account.trading_mode.value if account else "",
            currency=account_market(account).currency if account else "",
            signal_lock=self._get_signal_lock(bot_id),
            blocked=lambda: self._blocking(bot_id),
            stop_reason=lambda: self._stop_reason_of(bot_id),
            deleting=lambda: is_deleting(supervisor.state),
            status=shown(row)[0],
        )
        self._register_bot_events(bot)
        self._bots[bot_id] = bot
        executor = BotEffects(bot, self._ports(bot), sleep=self._sleep, mark=mark)
        supervisor = BotSupervisor(
            bot_id,
            saved_of(row),
            _policy(bot),
            executor,
            sleep=self._sleep,
            delay=lambda effect: self._delay(bot, effect),
            transition=lambda state, event, _: _live_step(bot, state, event),
            deleted=lambda: self._retire(bot_id, supervisor),
        )
        executor.attach(supervisor)
        self._executors[bot_id] = executor
        self._supervisors[bot_id] = supervisor
        supervisor.start()
        if account is not None and account.status == AccountStatus.SUSPENDED:
            supervisor.put(AccountSuspended())
        return bot

    def _ports(self, bot: Bot) -> BotPorts:
        """새 길의 실행기가 부를 관리자의 구성요소."""
        return BotPorts(
            eventbus=self._eventbus,
            db=self._db,
            tracker=self._order_tracker,
            cancel_order=lambda record, wait, stale: self._request_cancel(
                record, "bot_stopped", lambda _: stale(), wait=wait
            ),
            confirmed=self._confirmed,
            treasury=self._treasury_manager,
            signal_keys=self._signal_key_manager,
            snapshot=self._snapshot,
            virtual=getattr(self._context_factory, "_virtual_executor", None),
            channels=self._signal_channel_registry,
            unsubscribe=lambda: self._unregister_bot_events(bot),
            forget=lambda: self._forget(bot),
            stop_lines=_stop_lines,
            desired=self._desired,
            pending_submits=lambda: self._read_pending_submits(bot.bot_id),
        )

    def _forget(self, bot: Bot) -> None:
        """삭제를 저장한 봇을 목록에서 뺀다."""
        if self._bots.get(bot.bot_id) is bot:
            del self._bots[bot.bot_id]

    def _stop_reason_of(self, bot_id: str) -> Reason | None:
        """그 봇의 감독자의 상태에서 읽은 멈춘 사유(감독자가 없으면 ``None``)."""
        supervisor = self._supervisors.get(bot_id)
        return None if supervisor is None else stop_reason(supervisor.state)

    def _blocking(self, bot_id: str) -> bool:
        """그 봇의 감독자에 처리되지 않은 막는 사건이 있거나 감독자가 닫혔다."""
        supervisor = self._supervisors.get(bot_id)
        return supervisor is not None and supervisor.blocking

    def _delay(self, bot: Bot, effect: SetTimer) -> float:
        """감독자의 타이머의 초: 재시작, 리셋, 단계의 기한(종료의 실행 끝냄은 짧다)."""
        config = bot.config
        match effect.kind:
            case TimerKind.RESTART:
                return float(config.restart_cooldown_seconds)
            case TimerKind.RESET:
                return float(
                    config.restart_cooldown_seconds * config.max_restart_attempts
                )
            case TimerKind.DEADLINE:
                if effect.step is None:
                    raise ValueError(f"단계가 없는 기한: {effect}")
                supervisor = self._supervisors.get(bot.bot_id)
                shutting = supervisor is not None and supervisor.state.shutting_down
                if effect.step is StopStep.END_RUN and shutting:
                    return SHUTDOWN_RUN_DEADLINE_SECONDS
                return step_deadline(effect.step, config.step_timeout_seconds)
            case _:
                assert_never(effect.kind)

    def _supervisor(self, bot_id: str) -> tuple[Bot, BotSupervisor]:
        """목록의 봇과 그 감독자. 없으면 ``BotNotFoundError``."""
        bot = self._get_bot(bot_id)
        return bot, self._supervisors[bot_id]

    def _refused(self, bot: Bot, code: str | None) -> Exception:
        """감독자의 거부 코드를 관리자의 예외로 바꾼다."""
        bot_id = bot.bot_id
        if code == BOT_NOT_FOUND:
            return BotNotFoundError(bot_id)
        if code == ACCOUNT_SUSPENDED:
            return AccountSuspendedError(
                f"정지된 계좌 '{bot.config.account_id}'의 봇은 시작할 수 없습니다: "
                f"{bot_id}"
            )
        if code == SERVICE_UNAVAILABLE:
            return BotError(f"서비스가 종료 중입니다: {bot_id}")
        if code == EDIT_DEADLINE:
            return BotStateConflict(
                f"편집이 기한 {STEP_DEADLINE_SECONDS:g}초를 넘김 — "
                f"반영 여부 확인 필요: {bot_id}"
            )
        if code is None:
            executor = self._executors.get(bot_id)
            cause = _UNREADABLE_FILLS if executor and executor.unreadable_fills else ""
            return BotStateConflict(
                f"삭제가 끝나지 않은 봇입니다 — 다시 삭제하세요: {bot_id}{cause}"
            )
        return BotStateConflict(f"지금 상태에서 받을 수 없는 요청입니다: {bot_id}")

    def _answered(self, bot: Bot, reply: Reply | None) -> Reply | None:
        """성공한 답은 그대로, 거부는 관리자의 예외로. 기다리지 않은 요청은 ``None``."""
        if reply is not None and not reply.ok:
            raise self._refused(bot, reply.code)
        return reply

    async def _run_supervised(self, bot_id: str, reason: IntentReason) -> None:
        """새 길의 시작과 재개: 실행의 의도."""
        bot, supervisor = self._supervisor(bot_id)
        await self._refuse_suspended_account(bot)
        self._answered(bot, await supervisor.ask(Desired.RUN, reason))

    async def _stop_supervised(
        self, bot_id: str, reason: IntentReason, quiet: bool
    ) -> StopCleanup | None:
        """새 길의 정지: 정지의 의도와 그 정리의 결과(텔레그램의 억제는 사유로)."""
        bot, supervisor = self._supervisor(bot_id)
        if quiet and reason is IntentReason.COMMAND:
            reason = IntentReason.TELEGRAM
        reply = self._answered(bot, await supervisor.ask(Desired.STOP, reason))
        if reply is None or reply.tally is None:
            return None
        return _cleanup_of(reply.tally)

    async def _delete_supervised(self, bot_id: str) -> StopCleanup | None:
        """새 길의 삭제: 포지션을 둔 soft 삭제의 의도와 그 정리의 결과."""
        bot, supervisor = self._supervisor(bot_id)
        reply = self._answered(
            bot, await supervisor.ask(Desired.DELETE, IntentReason.COMMAND)
        )
        if reply is None or reply.tally is None:
            return None
        return _cleanup_of(reply.tally)

    def _retire(self, bot_id: str, supervisor: BotSupervisor) -> None:
        """삭제가 끝난 감독자를 목록에서 빼고 닫기를 띄운다(실행기는 종료가 닫는다)."""
        if self._supervisors.get(bot_id) is not supervisor:
            return
        del self._supervisors[bot_id]
        self._retired.append(self._executors.pop(bot_id))
        self._close_once(supervisor, lambda: supervisor.close(BOT_NOT_FOUND))

    async def _edit_supervised(
        self, bot_id: str, fn: Callable[[str, Any], Awaitable[Any]], arg: Any
    ) -> None:
        """새 길의 편집 구간: 쉼에서만 감독자의 걸음 안에서 몸을 돌린다."""
        bot, supervisor = self._supervisor(bot_id)
        await self._edit_in(bot, supervisor, lambda: fn(bot_id, arg))

    async def _edit_in(
        self,
        bot: Bot,
        supervisor: BotSupervisor,
        fn: Callable[[], Awaitable[None]],
    ) -> None:
        """감독자의 편집: 거부는 예외로, 호출자가 아닌 쪽의 취소는 상태 충돌로."""
        try:
            code = await supervisor.edit(fn)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            raise BotStateConflict(
                f"편집이 중단됨 — 반영 여부 확인 필요: {bot.bot_id}"
            ) from None
        if code is not None:
            raise self._refused(bot, code)

    async def _update_supervised(self, bot_id: str, kwargs: dict[str, Any]) -> Bot:
        """새 길의 설정 수정: 편집 구간 안의 수정."""
        await self._edit_supervised(bot_id, self._update_in_edit, kwargs)
        return self._get_bot(bot_id)

    async def _assign_supervised(self, bot_id: str, strategy_id: str) -> None:
        """새 길의 전략 배정: 정지, 편집, 사이의 의도를 감독자가 가르는 실행의 의도."""
        bot, supervisor = self._supervisor(bot_id)
        if in_supervisor():
            raise self._refused(bot, BOT_STATE_CONFLICT)
        strategy_cls = await self._prepare_strategy(
            bot_id, account_id=bot.config.account_id, strategy_id=strategy_id
        )
        await self._revoke_stale_key_before_receiving(bot, strategy_cls)
        was_running = supervisor.state.stage is Stage.RUNNING
        mark = supervisor.handled
        if was_running:
            self._answered(
                bot, await supervisor.ask(Desired.STOP, IntentReason.COMMAND)
            )
        await self._edit_in(
            bot,
            supervisor,
            lambda: self._rebind_and_save(bot, strategy_id, strategy_cls),
        )
        restart = was_running and supervisor.handled == mark + 1
        try:
            if restart:
                await self._refuse_suspended_account(bot)
                reply = self._answered(
                    bot,
                    await supervisor.ask(
                        Desired.RUN, IntentReason.COMMAND, expect=mark + 1
                    ),
                )
                restart = reply is None or reply.code != SUPERSEDED
        except BaseException:
            try:
                await self._revoke_key_unless_receiving(bot, strategy_cls)
            except Exception:
                logger.warning(
                    "전략 배정 뒤 시그널 키 폐기 실패: bot=%s", bot_id, exc_info=True
                )
            raise
        await self._revoke_key_unless_receiving(bot, strategy_cls)
        logger.info(
            "전략 배정: bot=%s strategy=%s (재시작=%s)", bot_id, strategy_id, restart
        )

    def _subscribe_supervised(self) -> None:
        """새 길의 구독: 봇 정지 요청과 계좌의 정지와 재개(봇의 이벤트는 받지 않음)."""
        self._eventbus.subscribe(BotStopEvent, self._on_stop_request_supervised)
        self._eventbus.subscribe(
            AccountSuspendedEvent, self._on_account_suspended_supervised
        )
        self._eventbus.subscribe(
            AccountActivatedEvent, self._on_account_activated_supervised
        )

    async def _on_stop_request_supervised(self, event: object) -> None:
        """봇 정지 요청을 규칙 엔진의 정지 의도로 넣는다(문맥 안이면 넣기만)."""
        if not isinstance(event, BotStopEvent) or event.bot_id not in self._bots:
            return
        await self._supervisors[event.bot_id].ask(
            Desired.STOP, IntentReason.RULE_ENGINE
        )

    def _account_supervisors(self, account_id: str) -> list[BotSupervisor]:
        """그 계좌의 목록의 봇들의 감독자."""
        return [
            supervisor
            for bot_id, supervisor in self._supervisors.items()
            if (bot := self._bots.get(bot_id)) is not None
            and bot.config.account_id == account_id
        ]

    async def _on_account_suspended_supervised(self, event: object) -> None:
        """감독자마다 계좌 정지를 넣고 뒤의 태스크를 띄운 뒤 기다리지 않고 돌아온다."""
        if not isinstance(event, AccountSuspendedEvent):
            return
        account_id = event.account_id
        supervisors = self._account_supervisors(account_id)
        for supervisor in supervisors:
            supervisor.put(AccountSuspended())
        if self._leftovers is not None:
            self._leftovers.renew(account_id)
        self._settle_later(account_id, supervisors)

    def _settle_later(self, account_id: str, supervisors: list[BotSupervisor]) -> None:
        """가라앉기를 기다려 계좌의 정리를 띄우는 뒤의 태스크(종료 중이면 없음)."""
        if self._shutting_down:
            return
        task = asyncio.create_task(
            self._settle_account(account_id, supervisors),
            name=f"account-settle-{account_id}",
        )
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)

    async def _settle_account(
        self, account_id: str, supervisors: list[BotSupervisor]
    ) -> None:
        """봇들이 가라앉기를 함께 기다린 뒤 계좌의 정리를 한 번 띄운다."""
        try:
            waits = (s.settled() for s in supervisors)
            done = await asyncio.gather(*waits, return_exceptions=True)
            failures = [e for e in done if isinstance(e, BaseException)]
            if failures:
                logger.error(
                    "계좌 정지 — 봇의 가라앉기 대기 실패: account=%s",
                    account_id,
                    exc_info=failures[0],
                )
        finally:
            self._schedule_suspension_cleanup(account_id)

    async def _on_account_activated_supervised(self, event: object) -> None:
        """감독자마다 계좌 재개를 넣는다(시작하지 않는다)."""
        if not isinstance(event, AccountActivatedEvent):
            return
        logger.info("계좌 활성화: account=%s", event.account_id)
        for supervisor in self._account_supervisors(event.account_id):
            supervisor.put(AccountResumed())

    def _restart_count_supervised(self, bot_id: str) -> int:
        """새 길의 재시작 시도 횟수: 감독자의 상태의 셈."""
        supervisor = self._supervisors.get(bot_id)
        if supervisor is None or bot_id not in self._bots:
            return 0
        return supervisor.state.attempts

    async def _stop_all_supervised(self) -> None:
        """새 길의 종료: 가라앉기와 남은 것의 정리를 한 상한 안에서 기다린다."""
        self._shutting_down = True
        self.end_hooks()
        settles = list(self._settling)
        cleanups = list(self._suspension_cleanups.values())
        for task in (*settles, *cleanups):
            task.cancel()
        leftovers = [] if self._leftovers is None else self._leftovers.cancel()
        ended = asyncio.Event()
        last_word = asyncio.ensure_future(self._tell_unconfirmed(ended))
        pairs = [(s, self._executors[b]) for b, s in self._supervisors.items()]
        supervisors = [s for s, _ in pairs]
        for supervisor in supervisors:
            supervisor.put(Shutdown())
        deadline = asyncio.ensure_future(self._sleep(SHUTDOWN_TOTAL_DEADLINE_SECONDS))
        try:
            if not await _within(deadline, [s.settled() for s in supervisors]):
                logger.warning("봇 종료 — 상한 안에 가라앉지 않은 봇이 있다")
            closing = [
                *(self._close_bot(s, e) for s, e in pairs),
                *(self._close_bot(None, e) for e in self._retired),
                *self._closes.values(),
            ]
            ending = [*closing, *settles, *cleanups, *leftovers, *self.end_hooks()]
            if not await _within(deadline, ending, keep=True):
                logger.warning("봇 종료 — 상한 안에 끝나지 않은 정리를 두고 돌아간다")
            await self.close_hooks()
            ended.set()
            await _within(deadline, [last_word])
        finally:
            deadline.cancel()
            for task in (last_word, *leftovers):
                task.cancel()
        logger.info("전체 봇 중지 완료")

    def _unconfirmed(self) -> list[str]:
        """종료를 시작할 때 정지가 취소하기로 한 열린 주문. 도는 봇의 것은 없다."""
        tracker, works = self._order_tracker, self._leftovers
        if tracker is None or works is None:
            return []
        found = works.unlisted_orders()
        for bot_id, bot in self._bots.items():
            state, owed = self._supervisors[bot_id].state, self._owed_now(bot_id)
            if owed is None and state.stage in (Stage.STOPPING, Stage.DELETING):
                every = state.account_suspended or is_deleting(state)
                owed = Owed(self._executors[bot_id].mark, every, "")
            account_id = bot.config.account_id
            for r in tracker.get_open_orders_for_bot_sync(account_id, bot_id):
                if owed and owed.covers(r) and not tracker.is_past_day(r):
                    found.append(r.order_id)
        return found

    async def _tell_unconfirmed(self, ended: asyncio.Event) -> None:
        """정리가 끝나거나 잠시 뒤에, 그때도 열린 주문이 있으면 한 번 알린다."""
        try:
            asked = self._unconfirmed()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ended.wait(), LAST_WORD_SECONDS)
            if left := [o for o in asked if await self._still_open(o)]:
                await self._eventbus.publish(left_at_shutdown(left))
        except Exception:
            logger.exception("봇 종료 — 남은 주문을 알리지 못함")

    def _close_bot(
        self, supervisor: BotSupervisor | None, executor: BotEffects
    ) -> asyncio.Task[None]:
        """감독자를 닫은 뒤 실행기를 닫는 태스크를 띄우고 끝날 때까지 쥔다."""
        closes = (
            []
            if supervisor is None
            else [self._close_once(supervisor, supervisor.close)]
        )
        seconds = SHUTDOWN_TOTAL_DEADLINE_SECONDS
        closes.append(self._close_once(executor, lambda: executor.close(seconds)))
        task = asyncio.ensure_future(_together(closes))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        return task

    def _close_once(
        self, target: BotSupervisor | BotEffects, close: Callable[[], Awaitable[Any]]
    ) -> asyncio.Task[Any]:
        """그 감독자나 실행기를 닫는 태스크. 이미 띄웠으면 그 태스크를 낸다."""
        task = self._closes.get(target)
        if task is None:
            task = asyncio.ensure_future(close())
            self._closes[target] = task
        return task


def require_budget_target(
    manager: BotManager, bot_id: str, account_id: str, *, context: str
) -> bool:
    """예산을 바꿀 봇을 확인하고, 삭제 중이거나 삭제가 멈춘 봇인지 돌려준다.

    관리자의 목록에 없으면 ``BotNotFoundError``, 봇의 계좌가 있고 요청의 계좌와
    다르면 ``InvalidAccountIdError``(문구의 앞에 ``context``)를 올린다.
    """
    bot = manager.get_bot(bot_id)
    if bot is None:
        raise BotNotFoundError(bot_id)
    bot_account_id = getattr(bot.config, "account_id", None)
    if bot_account_id and bot_account_id != account_id:
        raise InvalidAccountIdError(
            f"({context}) bot_id={bot_id!r} 의 account_id는 "
            f"{bot_account_id!r} 인데 요청은 {account_id!r} 입니다. "
            "다른 계좌의 예산을 변경할 수 없습니다."
        )
    return manager.is_bot_deleting(bot_id)


def _owed(
    state: Lifecycle, mark: StopMark, *, closed: bool = False, listed: bool = True
) -> Owed | None:
    """그 상태에서 다시 취소할 것(없으면 ``None``)과 취소에 적을 사유."""
    scope = leftover_scope(state, closed=closed)
    if scope is Leftover.NONE:
        return None
    reason = _SUSPENDED if state.account_suspended else "bot_stopped"
    return Owed(mark, scope is Leftover.ALL, reason, listed)


def _policy(bot: Bot) -> Policy:
    """봇의 지금 설정의 재시작 정책."""
    return Policy(bot.config.max_restart_attempts, bot.config.auto_restart)


def _live_step(bot: Bot, state: Lifecycle, event: Event) -> Transition:
    """봇의 지금 설정의 정책으로 전이 함수를 부른다."""
    return step(state, event, _policy(bot))


async def _within(
    deadline: asyncio.Future[None], aws: list[Any], *, keep: bool = False
) -> bool:
    """상한 전에 모두 끝나면 참. 상한에 닿으면 남은 것을 취소한다(``keep`` 은 둔다)."""
    pending = {asyncio.ensure_future(a) for a in aws}
    while pending and not deadline.done():
        await asyncio.wait({*pending, deadline}, return_when=asyncio.FIRST_COMPLETED)
        pending = {t for t in pending if not t.done()}
    if not keep:
        for task in pending:
            task.cancel()
    return not pending


async def _together(closes: list[asyncio.Task[Any]]) -> None:
    """감독자를 닫아 그 단계를 실행기에 넘기며 실행기를 함께 닫는다."""
    await asyncio.gather(*closes)
