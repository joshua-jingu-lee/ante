"""Treasury -- 계좌별 중앙 자금(예산) 관리."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sys
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Sequence,
)
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, TypeGuard

from ante.account.scoping import InvalidAccountIdError, require_account_id
from ante.broker.exceptions import IncompleteListError
from ante.broker.models import without_repeats
from ante.core import clock
from ante.core.amounts import movable, slack
from ante.core.database import DatabaseError
from ante.core.fill_report import HeldFillError, sent_symbol
from ante.core.money import money, plain_money
from ante.core.notice_interval import NoticeInterval
from ante.core.price import SYNCED_PRICE_MISSING, SYNCED_PRICE_STALE, is_valid_price
from ante.core.uncancelled import run_to_end
from ante.eventbus.events import NotificationEvent, OrderValidatedEvent
from ante.treasury.exceptions import (
    BotNotStoppedError,
    DuplicateReservationError,
    UnreadableFillsError,
)
from ante.treasury.models import BotBudget

if TYPE_CHECKING:
    from ante.account.models import TradingMode
    from ante.account.readiness import RuntimeReadinessRegistry
    from ante.broker.base import BrokerAdapter
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.eventbus.events import OrderFilledEvent
    from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
    from ante.trade.position import PositionHistory

logger = logging.getLogger(__name__)

TransactionType = Literal[
    "allocate",
    "deallocate",
    "release",
    "fill",
    "bot_stopped_release",
]

TRANSACTION_TYPE_VOCABULARY: frozenset[str] = frozenset(
    {"allocate", "deallocate", "release", "fill", "bot_stopped_release"}
)

TREASURY_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_budgets (
    bot_id       TEXT PRIMARY KEY,
    account_id   TEXT NOT NULL,
    allocated    REAL NOT NULL DEFAULT 0.0,
    available    REAL NOT NULL DEFAULT 0.0,
    reserved     REAL NOT NULL DEFAULT 0.0,
    spent        REAL NOT NULL DEFAULT 0.0,
    returned     REAL NOT NULL DEFAULT 0.0,
    last_updated TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS treasury_transactions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id           TEXT,
    account_id       TEXT NOT NULL,
    transaction_type TEXT NOT NULL,
    amount           REAL NOT NULL,
    description      TEXT DEFAULT '',
    created_at       TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS treasury_fill_dedup (
    fill_dedup_key TEXT PRIMARY KEY,
    bot_id         TEXT,
    account_id     TEXT,
    processed_at   TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS treasury_state (
    account_id         TEXT PRIMARY KEY,
    account_balance    REAL NOT NULL DEFAULT 0,
    purchasable_amount REAL NOT NULL DEFAULT 0,
    total_evaluation   REAL NOT NULL DEFAULT 0,
    currency           TEXT NOT NULL DEFAULT 'KRW',
    last_synced_at     TEXT
);

CREATE TABLE IF NOT EXISTS treasury_daily_snapshots (
    account_id           TEXT    NOT NULL,
    snapshot_date        TEXT    NOT NULL,
    total_asset          REAL    NOT NULL DEFAULT 0,
    ante_eval_amount     REAL    NOT NULL DEFAULT 0,
    ante_purchase_amount REAL    NOT NULL DEFAULT 0,
    unallocated          REAL    NOT NULL DEFAULT 0,
    account_balance      REAL    NOT NULL DEFAULT 0,
    total_allocated      REAL    NOT NULL DEFAULT 0,
    bot_count            INTEGER NOT NULL DEFAULT 0,
    daily_pnl            REAL    DEFAULT 0.0,
    daily_return         REAL    DEFAULT 0.0,
    net_trade_amount     REAL    DEFAULT 0.0,
    unrealized_pnl       REAL    DEFAULT 0.0,
    created_at           TEXT    DEFAULT (datetime('now')),
    PRIMARY KEY (account_id, snapshot_date)
);
CREATE TABLE IF NOT EXISTS treasury_reservations (
    order_id     TEXT PRIMARY KEY,
    bot_id       TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    remaining    REAL NOT NULL,
    updated_at   TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bot_budgets_account
    ON bot_budgets(account_id);
CREATE INDEX IF NOT EXISTS idx_treasury_reservations_account
    ON treasury_reservations(account_id);
CREATE INDEX IF NOT EXISTS idx_treasury_transactions_account
    ON treasury_transactions(account_id);
"""

TREASURY_MIGRATION_V2 = """
ALTER TABLE bot_budgets ADD COLUMN account_id TEXT;
"""

TREASURY_TRANSACTIONS_MIGRATION = """
ALTER TABLE treasury_transactions ADD COLUMN account_id TEXT;
"""

_STATE_MIGRATION_COLUMNS = [
    ("purchase_amount", "REAL NOT NULL DEFAULT 0"),
    ("eval_amount", "REAL NOT NULL DEFAULT 0"),
    ("total_profit_loss", "REAL NOT NULL DEFAULT 0"),
    ("external_purchase_amount", "REAL NOT NULL DEFAULT 0"),
    ("external_eval_amount", "REAL NOT NULL DEFAULT 0"),
]

_SNAPSHOT_MIGRATION_COLUMNS = [
    ("total_asset", "REAL NOT NULL DEFAULT 0"),
    ("unallocated", "REAL NOT NULL DEFAULT 0"),
    ("account_balance", "REAL NOT NULL DEFAULT 0"),
    ("total_allocated", "REAL NOT NULL DEFAULT 0"),
    ("bot_count", "INTEGER NOT NULL DEFAULT 0"),
    ("daily_pnl", "REAL DEFAULT 0.0"),
    ("daily_return", "REAL DEFAULT 0.0"),
    ("net_trade_amount", "REAL DEFAULT 0.0"),
    ("unrealized_pnl", "REAL DEFAULT 0.0"),
]

_SNAPSHOT_RETENTION_DAYS = 365 * 5


def _safe_repr(value: object) -> str:
    """거부 사유에 싣는 ``repr`` — 문자열 변환 상한을 넘는 정수는 고정 문구로."""
    try:
        return repr(value)
    except ValueError:
        return f"<unrenderable {type(value).__name__}>"


def _is_positive_finite(value: object) -> TypeGuard[int | float]:
    """bool이 아닌 int·float이고 유한한 양수인지 예외 없이 판정한다."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0 < value <= sys.float_info.max
    return math.isfinite(value) and value > 0


def _is_finite_number(value: object) -> TypeGuard[int | float]:
    """bool이 아닌 int·float이고 유한한지 예외 없이 판정한다."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError, TypeError):
        return False


def _fill_cost(event: OrderFilledEvent) -> float:
    """매수 체결 하나의 실비용(체결 금액과 수수료)."""
    return event.quantity * event.price + event.commission


def _sums(budget: BotBudget) -> tuple[float, float, float]:
    """봇의 가용을 셈하는 누적(할당, 지출, 회수)."""
    return budget.allocated, budget.spent, budget.returned


class ExposureInputs(NamedTuple):
    """매수의 총 노출의 입력. ``unavailable`` 이 비지 않으면 판정할 수 없는 까닭이다."""

    total_exposure: float
    total_asset: float
    unavailable: str = ""


_WholeSync = tuple[float, datetime, float, float, float, tuple[float, float] | None]
"""외부 평가액과 같은 동기화의 짝: 진입의 단조 시각과 벽시계 시각, 총 자산, 보유
평가액, 매입액, 끝까지 오지 않은 보유이면 Ante의 포지션만의 (평가액, 매입액)."""


_OPEN_ORDER_STATUSES: frozenset[str] = frozenset({"open", "partially_filled"})
_RECLAIMED_ORDER_STATUSES: frozenset[str] = frozenset({"expired", "cancelled"})
BOT_DELETING_STATUS: Final = "deleting"
_UNREADABLE = (DatabaseError, InvalidAccountIdError, TypeError, ValueError)


class Treasury:
    """계좌별 중앙 자금(예산) 관리자.

    각 계좌(Account)에 대해 하나의 인스턴스가 생성되며,
    해당 계좌의 잔고를 소유하고, 봇별로 예산을 배분한다.
    """

    def __init__(
        self,
        db: Database,
        eventbus: EventBus,
        *,
        account_id: str,
        currency: str = "KRW",
        buy_commission_rate: float = 0.00015,
        sell_commission_rate: float = 0.00195,
        market_order_reserve_buffer_rate: Decimal = Decimal("0"),
        order_reserve_price_resolver: Callable[[str], Awaitable[float]] | None = None,
        bot_status_checker: Callable[[str], str] | None = None,
        order_tracker: OrderTracker | None = None,
        runtime_readiness: RuntimeReadinessRegistry | None = None,
        broker_type: str = "test",
        trading_mode: TradingMode | None = None,
    ) -> None:
        self._db = db
        self._eventbus = eventbus
        self._account_id = require_account_id(account_id, context="treasury.__init__")
        self._currency = currency
        self._buy_commission_rate = buy_commission_rate
        self._sell_commission_rate = sell_commission_rate
        self._market_order_reserve_buffer_rate = market_order_reserve_buffer_rate
        self._order_reserve_price_resolver = order_reserve_price_resolver
        self._bot_status_checker = bot_status_checker
        self._order_tracker = order_tracker
        self._runtime_readiness = runtime_readiness
        self._gate_broker_type = broker_type
        if trading_mode is None:
            from ante.account.models import TradingMode as _TradingMode

            trading_mode = _TradingMode.VIRTUAL
        self._gate_trading_mode = trading_mode

        self._account_balance: float = 0.0
        self._purchasable_amount: float = 0.0
        self._total_evaluation: float = 0.0
        self._purchase_amount: float = 0.0
        self._eval_amount: float = 0.0
        self._total_profit_loss: float = 0.0
        self._external_purchase_amount: float = 0.0
        self._external_eval_amount: float = 0.0
        self._budgets: dict[str, BotBudget] = {}
        self._bot_lines: dict[str, asyncio.Lock] = {}
        self._unallocated: float = 0.0
        self._reservations: dict[str, tuple[str, float]] = {}
        self._released: set[str] = set()
        self._drifted: set[tuple[str, str]] = set()
        self._in_submission: list[str] = []
        self._unsure: set[str] = set()
        self._sync_task: asyncio.Task[None] | None = None
        self._sync_interval_seconds: object = None
        self._synced_prices: dict[str, tuple[float, float]] = {}
        self._own_prices: dict[str, float] = {}
        self._sync_coverage: tuple[float, datetime, frozenset[str]] | None = None
        self._outside: tuple[PositionHistory, list[tuple[str, float]]] | None = None
        self._whole_sync: _WholeSync | None = None
        self._overdue_told = NoticeInterval()
        self._overdue_notified = False

        self._account_number: str = ""
        self._is_demo_trading: bool = False
        self._last_synced_at: datetime | None = None

    @property
    def account_id(self) -> str:
        """이 Treasury가 관리하는 계좌 ID."""
        return self._account_id

    async def initialize(self) -> None:
        """스키마 생성 + DB 복원 + EventBus 구독."""
        await self._ensure_schema()
        await self._load_from_db()
        if (t := self._order_tracker) and (
            left := t.submissions.left(self._account_id)
        ):
            rows = await self._db.fetch_all(
                "SELECT order_id FROM trades, json_each(?) "
                "WHERE order_id = value AND status = 'failed'",
                (json.dumps([order.order_id for order in left]),),
            )
            self._unsure = {row["order_id"] for row in rows}
        self._subscribe_events()
        await self._release_expired_reservations()
        logger.info(
            "Treasury 초기화 완료: account_id=%s, currency=%s",
            self._account_id,
            self._currency,
        )

    async def _ensure_schema(self) -> None:
        """DB 스키마 생성 및 마이그레이션."""
        await self._db.execute_script(TREASURY_SCHEMA)

        try:
            await self._db.execute_script(TREASURY_MIGRATION_V2)
        except Exception:
            pass

        try:
            await self._db.execute_script(TREASURY_TRANSACTIONS_MIGRATION)
        except Exception:
            pass

        for col_name, col_def in _STATE_MIGRATION_COLUMNS:
            try:
                await self._db.execute_script(
                    f"ALTER TABLE treasury_state ADD COLUMN {col_name} {col_def};"
                )
            except Exception:
                pass

        for col_name, col_def in _SNAPSHOT_MIGRATION_COLUMNS:
            try:
                await self._db.execute_script(
                    f"ALTER TABLE treasury_daily_snapshots "
                    f"ADD COLUMN {col_name} {col_def};"
                )
            except Exception:
                pass

    def _subscribe_events(self) -> None:
        """EventBus 이벤트 구독."""
        from ante.eventbus.events import (
            DailyReportEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderFilledEvent,
            OrderValidatedEvent,
        )

        self._eventbus.subscribe(
            OrderValidatedEvent, self._on_order_validated, priority=80
        )
        self._eventbus.subscribe(OrderFilledEvent, self._on_order_filled, priority=80)
        self._eventbus.subscribe(
            OrderCancelledEvent, self._on_order_cancelled, priority=80
        )
        self._eventbus.subscribe(OrderFailedEvent, self._on_order_failed, priority=80)
        self._eventbus.subscribe(DailyReportEvent, self._on_daily_report, priority=80)

    async def set_account_balance(self, balance: float) -> None:
        """계좌 잔고 설정. 미할당 자금을 자동 재계산.

        Raises:
            ValueError: balance가 finite가 아니거나 음수인 경우.
        """
        if not (math.isfinite(balance) and balance >= 0):
            raise ValueError(
                f"account balance must be finite and >= 0, got {balance!r}"
            )
        self._account_balance = balance
        self._recalculate_unallocated()
        await self._save_state()
        logger.info("계좌 잔고 설정: %s (account=%s)", balance, self._account_id)

    def _is_live(self) -> bool:
        """실전 계좌인지(거래 모드를 받지 않았으면 가상)."""
        return self._gate_trading_mode == "live"

    def _held_by_bots(self) -> float:
        """모든 봇의 가용과 예약의 합."""
        return sum(b.available + b.reserved for b in self._budgets.values())

    def _recalculate_unallocated(self) -> None:
        """미할당을 계좌 잔고와 거래 모드의 산식으로 다시 계산한다."""
        if self._is_live():
            self._unallocated = self._account_balance - self._held_by_bots()
        else:
            total_allocated = math.fsum(b.allocated for b in self._budgets.values())
            self._unallocated = self._account_balance - total_allocated

    def _recount_unallocated(self) -> None:
        """가상의 미할당을 더하고 뺀 뒤에 산식으로 다시 센다(실전은 그대로)."""
        if not self._is_live():
            self._recalculate_unallocated()

    def _counted(self, budget: BotBudget) -> tuple[float, float] | None:
        """할당과 지출과 회수와 남은 예약에서 센 가용과 예약(셀 수 없으면 None)."""
        items = self.get_reservations(budget.bot_id).values()
        try:
            reserved = math.fsum(items)
            available = math.fsum(
                (budget.allocated, -budget.spent, budget.returned, *(-i for i in items))
            )
        except (OverflowError, ValueError):
            return None
        if not (math.isfinite(available) and math.isfinite(reserved)):
            return None
        if abs(available) <= slack(available, reserved, *_sums(budget)):
            available = 0.0
        return available, reserved

    def _recount(self, budget: BotBudget) -> None:
        """맞는 봇의 가용과 예약을 센 값으로 바꾼다. 어긋난 채 적재된 값은 둔다."""
        counted = self._counted(budget)
        if counted is None:
            return
        if (budget.bot_id, "available") not in self._drifted:
            budget.available = counted[0]
        if (budget.bot_id, "reserved") not in self._drifted:
            budget.reserved = counted[1]

    def _mark_drifted(self, budget: BotBudget) -> None:
        """적재한 가용과 예약이 센 값과 허용 오차보다 다르면 어긋난 값으로 적는다."""
        counted = self._counted(budget) or (math.nan, math.nan)
        for name, value in zip(("available", "reserved"), counted, strict=True):
            stored = getattr(budget, name)
            if not abs(stored - value) <= slack(stored, value, *_sums(budget)):
                self._drifted.add((budget.bot_id, name))

    @property
    def account_balance(self) -> float:
        return self._account_balance

    @property
    def unallocated(self) -> float:
        return self._unallocated

    @property
    def buy_commission_rate(self) -> float:
        return self._buy_commission_rate

    @property
    def sell_commission_rate(self) -> float:
        return self._sell_commission_rate

    @property
    def currency(self) -> str:
        return self._currency

    @property
    def last_synced_at(self) -> datetime | None:
        return self._last_synced_at

    @property
    def account_number(self) -> str:
        return self._account_number

    @property
    def is_demo_trading(self) -> bool:
        return self._is_demo_trading

    @property
    def last_sync_time(self) -> str | None:
        """마지막 동기화 시각 (ISO 8601 문자열)."""
        if self._last_synced_at is None:
            return None
        return self._last_synced_at.isoformat()

    def set_account_info(self, account_number: str, is_demo_trading: bool) -> None:
        """KIS 계좌 메타 정보 설정 (broker 연결 후 호출)."""
        self._account_number = account_number
        self._is_demo_trading = is_demo_trading
        logger.info(
            "계좌 정보 설정: %s (모의투자: %s)", account_number, is_demo_trading
        )

    def set_bot_status_checker(self, checker: Callable[[str], str]) -> None:
        """봇 상태 확인 콜백 설정 (초기화 후 BotManager 연결 시 호출).

        콜백이 올린 예외(없는 봇, 다른 계좌의 봇)는 바꾸지 않고 그대로 전한다.
        """
        self._bot_status_checker = checker

    def set_order_tracker(self, order_tracker: OrderTracker) -> None:
        """부분체결 비례 정산용 OrderTracker 참조 주입.

        생성자 주입 대신 부팅 순서상 OrderTracker 가 Treasury 보다 먼저
        준비될 수 없는 partial wiring 경로(테스트 등)를 위한 후속 주입 경로다.
        미주입(``None``) 시 buy 정산은 full-fill pop-once semantics 로 fallback
        한다 (R1-2 — VirtualProvider 직접 full-fill 보존).
        """
        self._order_tracker = order_tracker

    def set_order_reserve_price_resolver(
        self, resolver: Callable[[str], Awaitable[float]]
    ) -> None:
        """시장가 매수 reserve estimate 용 현재가 resolver 주입.

        ``_init_gateway()`` 끝에서 account-scoped wrapper로 주입한다. 기존
        ``start_sync(price_resolver=...)``의 자산 평가 sync resolver와는
        별도다. resolver는 ``await resolver(symbol) -> float`` 시그니처를
        만족해야 하며, 실패 시 예외를 raise하면 Treasury가 terminal
        ``OrderRejectedEvent(reason="market_buy_quote_unavailable: ...")``로
        변환한다.
        """
        self._order_reserve_price_resolver = resolver

    def update_commission_rates(
        self, buy_commission_rate: float, sell_commission_rate: float
    ) -> None:
        """수수료율 재주입.

        1.0 런타임 DynamicConfig 경로가 아니라, Account cold-path 재초기화나
        테스트 보조 경로에서만 사용한다.
        """
        self._buy_commission_rate = buy_commission_rate
        self._sell_commission_rate = sell_commission_rate
        logger.info(
            "수수료율 갱신: buy=%s, sell=%s",
            buy_commission_rate,
            sell_commission_rate,
        )

    def get_available(self, bot_id: str) -> float:
        """봇의 가용 예산 조회."""
        budget = self._budgets.get(bot_id)
        return budget.available if budget else 0.0

    def get_budget(self, bot_id: str) -> BotBudget | None:
        """봇의 예산 상태 조회."""
        return self._budgets.get(bot_id)

    def get_budget_sync(self, bot_id: str) -> BotBudget | None:
        """봇의 예산 상태 동기 조회 (인메모리). PortfolioView용."""
        return self._budgets.get(bot_id)

    def _refuse_deleting(self, bot_id: str) -> str:
        """삭제 중인 봇이면 BotNotStoppedError, 아니면 상태 확인 콜백의 답."""
        if not self._bot_status_checker:
            return ""
        status = self._bot_status_checker(bot_id)
        if status == BOT_DELETING_STATUS:
            raise BotNotStoppedError(
                f"봇 '{bot_id}'은(는) 삭제 중인 봇입니다 — 예산을 바꿀 수 없습니다. "
                f"다시 삭제하세요."
            )
        return status

    def _check_bot_stopped(self, bot_id: str) -> None:
        """봇이 중지 상태인지 확인. 운용 중이거나 삭제 중이면 BotNotStoppedError."""
        status = self._refuse_deleting(bot_id)
        if status and status not in ("stopped", "created", "error"):
            raise BotNotStoppedError(
                f"봇 '{bot_id}'이(가) {status} 상태입니다. "
                f"예산 변경은 봇 중지 후 가능합니다."
            )

    def _bot_line(self, bot_id: str) -> asyncio.Lock:
        """같은 봇의 환수·할당·회수를 차례로 세우는 봇마다의 잠금."""
        line = self._bot_lines.get(bot_id)
        if line is None:
            line = self._bot_lines[bot_id] = asyncio.Lock()
        return line

    @asynccontextmanager
    async def _saving(self, undo: Callable[[], None]) -> AsyncIterator[None]:
        """저장을 한 트랜잭션으로 묶고, 실패나 취소면 메모리를 ``undo`` 로 되돌린다."""
        try:
            async with self._db.transaction():
                yield
        except BaseException:
            undo()
            raise

    async def allocate(self, bot_id: str, amount: float) -> None:
        """봇에 예산 할당. 미할당 자금에서 차감.

        같은 봇의 환수·회수와 차례로 처리되고, 상태는 차례의 앞과 뒤에서 확인한다.

        Raises:
            TreasuryInvalidAmountError: ``amount`` 가 NaN/±Inf/<=0.
            TreasuryInsufficientUnallocatedError: 미할당 잔액 부족.
            BotNotStoppedError: 봇이 운용 중이거나 삭제 중.
        """
        self._check_bot_stopped(bot_id)
        async with self._bot_line(bot_id):
            self._check_bot_stopped(bot_id)
            await self._allocate(bot_id, amount)

    async def _allocate(self, bot_id: str, amount: float) -> None:
        """봇의 줄 안의 할당."""
        from ante.treasury.exceptions import (
            TreasuryInsufficientUnallocatedError,
            TreasuryInvalidAmountError,
        )

        if not math.isfinite(amount) or amount <= 0:
            raise TreasuryInvalidAmountError(amount, operation="allocate")
        async with self._db.transaction():
            moved = movable(amount, self._unallocated, self._account_balance)
            if moved is None:
                raise TreasuryInsufficientUnallocatedError(
                    bot_id, amount, self._unallocated, currency=self._currency
                )
            budget = self._budgets.get(bot_id) or BotBudget(
                bot_id=bot_id, account_id=self._account_id
            )
            now = clock.now(UTC)
            saved = replace(
                budget,
                allocated=budget.allocated + moved,
                available=budget.available + moved,
                last_updated=now,
            )
            self._recount(saved)
            await self._save_budget(saved)
            await self._log_transaction(bot_id, "allocate", moved)
        budget.allocated += moved
        budget.available += moved
        budget.last_updated = now
        self._budgets[bot_id] = budget
        self._recount(budget)
        self._unallocated -= moved
        self._recount_unallocated()
        logger.info("예산 할당: %s -> %s (account=%s)", bot_id, moved, self._account_id)

    async def deallocate(self, bot_id: str, amount: float) -> None:
        """봇에서 예산 회수. 가용 예산 범위 내에서만 가능.

        같은 봇의 환수·할당과 차례로 처리되고, 상태는 차례의 앞과 뒤에서 확인한다.

        Raises:
            TreasuryInvalidAmountError: ``amount`` 가 NaN/±Inf/<=0.
            TreasuryBudgetNotFoundError: ``bot_id`` budget record 부재.
            TreasuryDeallocateExceedsAvailableError: 가용 예산 초과.
            BotNotStoppedError: 봇이 운용 중이거나 삭제 중.
        """
        self._check_bot_stopped(bot_id)
        async with self._bot_line(bot_id):
            self._check_bot_stopped(bot_id)
            await self._deallocate(bot_id, amount)

    async def _deallocate(self, bot_id: str, amount: float) -> None:
        """봇의 줄 안의 회수."""
        from ante.treasury.exceptions import (
            TreasuryBudgetNotFoundError,
            TreasuryDeallocateExceedsAvailableError,
            TreasuryInvalidAmountError,
        )

        if not math.isfinite(amount) or amount <= 0:
            raise TreasuryInvalidAmountError(amount, operation="deallocate")
        budget = self._budgets.get(bot_id)
        if budget is None:
            raise TreasuryBudgetNotFoundError(bot_id)
        changes: tuple[BotBudget, BotBudget] | None = None
        idle = (0.0, 0.0, 0.0)

        def undo() -> None:
            if changes is not None:
                self._revert_budget(budget, *changes)
                self._recount(budget)
                old, new, taken = idle
                current = self._unallocated
                self._unallocated = old if current == new else current - taken
                self._recount_unallocated()

        async with self._saving(undo):
            moved = movable(amount, budget.available, *_sums(budget))
            if moved is None:
                raise TreasuryDeallocateExceedsAvailableError(
                    bot_id, amount, budget.available, currency=self._currency
                )
            before = replace(budget)
            budget.allocated -= moved
            budget.available -= moved
            budget.last_updated = clock.now(UTC)
            self._recount(budget)
            old = self._unallocated
            self._unallocated += moved
            self._recount_unallocated()
            idle = (old, self._unallocated, moved)
            changes = (before, replace(budget))
            await self._save_budget(budget)
            await self._log_transaction(bot_id, "deallocate", moved)
        logger.info("예산 회수: %s <- %s (account=%s)", bot_id, moved, self._account_id)

    async def release_budget(self, bot_id: str) -> float:
        """봇 예산을 환수하고 budget 레코드를 삭제한다.

        커밋 뒤에 가상은 미할당을 산식으로 다시 세고, 실전은 가용과 예약의 합에서
        정산을 기다리는 매수의 금액을 뺀 값을 미할당에 더한다. 봇을 멈춘 뒤의 삭제가
        부르므로 상태를 확인하지 않고, 같은 봇의 환수·할당·회수와 차례로 처리된다.

        Returns:
            그 봇의 할당액(``allocated``). budget이 없으면 0.0.
        """
        async with self._bot_line(bot_id):
            return await self._release_budget(bot_id)

    async def _release_budget(self, bot_id: str) -> float:
        """봇의 줄 안의 환수. 메모리는 커밋 뒤에 기다림 없이 바꾼다."""
        budget = self._budgets.get(bot_id)
        if budget is None:
            row = await self._db.fetch_one(
                "SELECT * FROM bot_budgets WHERE bot_id = ? AND account_id = ?",
                (bot_id, self._account_id),
            )
            if row:
                budget = BotBudget(
                    bot_id=row["bot_id"],
                    account_id=row["account_id"],
                    allocated=float(row["allocated"]),
                    available=float(row["available"]),
                    reserved=float(row["reserved"]),
                    spent=float(row["spent"]),
                    returned=float(row["returned"]),
                    last_updated=datetime.fromisoformat(row["last_updated"]),
                )
            else:
                return 0.0

        live = self._is_live()
        async with self._db.transaction():
            awaiting = await self._bot_awaiting_cost(bot_id) if live else 0.0
            await self._db.execute(
                "DELETE FROM bot_budgets WHERE bot_id = ?",
                (bot_id,),
            )
            await self._db.execute(
                "DELETE FROM treasury_reservations WHERE bot_id = ? AND account_id = ?",
                (bot_id, self._account_id),
            )

        released = budget.allocated
        held = budget.available + budget.reserved
        self._unallocated += held - awaiting if live else released
        self._budgets.pop(bot_id, None)
        pending_orders = [
            oid for oid, (bid, _) in self._reservations.items() if bid == bot_id
        ]
        for oid in pending_orders:
            self._reservations.pop(oid, None)
            self._released.discard(oid)
        self._drifted -= {(bot_id, "available"), (bot_id, "reserved")}
        self._recount_unallocated()

        await self._save_state()
        await self._log_transaction(
            bot_id, "release", released, "봇 삭제에 의한 예산 전액 환수"
        )

        logger.info(
            "예산 전액 환수: %s -- %s (account=%s)",
            bot_id,
            f"{released:,.0f}",
            self._account_id,
        )
        return released

    async def update_budget(self, bot_id: str, target_amount: float) -> None:
        """봇의 예산을 목표 금액으로 변경. 허용 오차 안에서 같으면 변경이 0이다.

        같은 봇의 환수·할당·회수와 차례로 처리되고, 할당액은 차례 안에서 읽는다.

        Raises:
            TreasuryInvalidAmountError: 목표 금액이 NaN/±Inf.
            ValueError: 목표 금액이 음수인 경우.
            InsufficientFundsError: 증액 시 미할당 잔액 부족, 감액 시 가용 예산 초과.
            BotNotStoppedError: 봇이 운용 중이거나 삭제 중(삭제 중은 변경이 0이어도).
        """
        from ante.treasury.exceptions import TreasuryInvalidAmountError

        self._refuse_deleting(bot_id)
        if not math.isfinite(target_amount):
            raise TreasuryInvalidAmountError(target_amount, operation="update_budget")
        if target_amount < 0:
            raise ValueError(f"목표 금액은 0 이상이어야 합니다: {target_amount}")
        if self._budget_gap(bot_id, target_amount) != 0:
            self._check_bot_stopped(bot_id)
        async with self._bot_line(bot_id):
            self._refuse_deleting(bot_id)
            current = self._allocated_of(bot_id)
            diff = self._budget_gap(bot_id, target_amount)
            if diff == 0:
                return
            self._check_bot_stopped(bot_id)
            await self._apply_budget_diff(bot_id, diff)

        logger.info(
            "예산 변경: %s -- %s -> %s (차이: %s%s)",
            bot_id,
            f"{current:,.0f}",
            f"{target_amount:,.0f}",
            "+" if diff > 0 else "",
            f"{diff:,.0f}",
        )

    def _allocated_of(self, bot_id: str) -> float:
        """봇의 지금의 할당액(예산이 없으면 0)."""
        budget = self._budgets.get(bot_id)
        return budget.allocated if budget else 0.0

    def _budget_gap(self, bot_id: str, target: float) -> float:
        """목표와 지금의 할당액의 차이(허용 오차 안에서 같으면 0)."""
        current = self._allocated_of(bot_id)
        gap = target - current
        return 0.0 if abs(gap) <= slack(target, current) else gap

    async def _apply_budget_diff(self, bot_id: str, diff: float) -> None:
        """봇의 줄 안에서 차이만큼 할당하거나 회수한다(부족은 InsufficientFunds)."""
        from ante.treasury.exceptions import (
            InsufficientFundsError,
            TreasuryDeallocateExceedsAvailableError,
            TreasuryInsufficientUnallocatedError,
        )

        if diff > 0:
            if movable(diff, self._unallocated, self._account_balance) is None:
                raise InsufficientFundsError(
                    f"미할당 잔액 부족: 필요 {plain_money(diff, self._currency)}, "
                    f"가용 {plain_money(self._unallocated, self._currency)}"
                )
            try:
                await self._allocate(bot_id, diff)
            except TreasuryInsufficientUnallocatedError as exc:
                won = self._currency == "KRW"
                amount = diff if won else money(diff, self._currency)
                raise InsufficientFundsError(
                    f"예산 할당 실패: bot_id={bot_id}, amount={amount} ({exc})"
                ) from exc
            return
        decrease = abs(diff)
        try:
            await self._deallocate(bot_id, decrease)
        except TreasuryDeallocateExceedsAvailableError as exc:
            raise InsufficientFundsError(
                f"예산 회수 실패: 회수 요청 {plain_money(decrease, self._currency)}, "
                f"가용 예산 {plain_money(exc.available, self._currency)} ({exc})"
            ) from exc

    async def reserve_for_order(
        self, bot_id: str, order_id: str, amount: float
    ) -> bool:
        """주문 제출 시 자금 예약. 시작하면 취소는 저장이 끝난 뒤에 든다."""
        return await run_to_end(self._reserve(bot_id, order_id, amount))

    async def _reserve(self, bot_id: str, order_id: str, amount: float) -> bool:
        """예약의 확인과 메모리의 차감과 저장. 실패하면 메모리를 되돌린다."""
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("amount must be positive")
        if order_id in self._reservations:
            raise DuplicateReservationError(order_id)

        budget = self._budgets.get(bot_id)
        if not budget:
            return False
        moved = movable(amount, budget.available, *_sums(budget))
        if moved is None:
            return False

        before = replace(budget)
        previous = self._reservations.get(order_id)
        budget.available -= moved
        budget.reserved += moved
        budget.last_updated = clock.now(UTC)
        self._reservations[order_id] = (bot_id, moved)
        self._recount(budget)
        after = replace(budget)

        try:
            async with self._db.transaction():
                if self._budgets.get(bot_id) is not budget:
                    return False
                await self._save_budget(budget)
                await self._persist_reservation(order_id)
        except BaseException:
            if self._entry_kept(order_id, previous, (bot_id, moved)):
                self._revert_budget(budget, before, after)
                self._restore_reservation(order_id, previous, False)
                self._recount(budget)
            raise
        return True

    async def release_reservation(self, bot_id: str, order_id: str) -> float:
        """주문 취소/실패/만료 시 미체결분의 예약만 해제하고 푼 금액을 돌려준다.

        이미 정산된 체결분은 ``spent`` 로 옮겨져 잔여 예약에 없다. 기록됐지만 정산을
        기다리는 체결분은 예약에 남기고, 그 정산이 지출로 옮긴다.
        시작하면 취소는 저장이 끝난 뒤에 든다.
        """
        return await run_to_end(self._release(bot_id, order_id))

    async def _release(self, bot_id: str, order_id: str) -> float:
        """정산을 기다리는 몫을 남긴 예약의 해제. 실패하면 메모리를 되돌린다."""
        undo: Callable[[], None] | None = None
        try:
            async with self._db.transaction():
                awaiting = await self._awaiting_cost(order_id)
                budget = self._budgets.get(bot_id)
                entry = self._reservations.pop(order_id, None)
                marked = order_id in self._released
                self._released.discard(order_id)
                remaining = entry[1] if entry else 0.0
                kept = min(remaining, awaiting) if budget is not None else 0.0
                freed = remaining - kept
                if entry is not None and kept > 0:
                    self._reservations[order_id] = (entry[0], kept)
                    self._released.add(order_id)
                left = self._reservations.get(order_id)
                before = replace(budget) if budget is not None else None
                if budget is not None and freed > 0:
                    budget.reserved = max(0.0, budget.reserved - freed)
                    budget.available += freed
                    budget.last_updated = clock.now(UTC)
                    self._recount(budget)
                after = replace(budget) if budget is not None else None

                def undo() -> None:
                    if self._entry_kept(order_id, entry, left):
                        if budget and before and after:
                            self._revert_budget(budget, before, after)
                        self._restore_reservation(order_id, entry, marked)
                        if budget:
                            self._recount(budget)

                if budget is not None and freed > 0:
                    await self._save_budget(budget)
                await self._persist_reservation(order_id)
        except BaseException:
            if undo is not None:
                undo()
            raise
        return freed

    async def _awaiting_cost(self, order_id: str) -> float:
        """그 매수의 정산되지 않은 체결의 비용. 보류면 남은 예약보다 작지 않다."""
        if self._order_tracker is None:
            return 0.0
        least = 0.0
        try:
            awaited: Sequence[Any] = await self._order_tracker.awaiting_fills(order_id)
        except HeldFillError as held:
            awaited = held.fills
            least = self._reservations.get(order_id, ("", 0.0))[1]
        fills = [
            fill
            for fill in awaited
            if fill.side == "buy" and fill.account_id == self._account_id
        ]
        if not fills:
            return least
        settled = await self._db.execute_fetch_all(
            "SELECT fill_dedup_key FROM treasury_fill_dedup "
            "WHERE fill_dedup_key IN (SELECT value FROM json_each(?))",
            (json.dumps([fill.fill_dedup_key for fill in fills]),),
        )
        done = {str(row["fill_dedup_key"]) for row in settled}
        cost = sum(_fill_cost(f) for f in fills if f.fill_dedup_key not in done)
        return max(least, cost)

    async def _bot_awaiting_cost(self, bot_id: str) -> float:
        """그 봇의 매수들의 기다리는 몫의 합. 트랜잭션 안에서만 부른다."""
        tracker = self._order_tracker
        if tracker is None:
            return 0.0
        total = 0.0
        for order_id in await tracker.buys_awaiting_settlement(
            self._account_id, bot_id
        ):
            try:
                total += await self._awaiting_cost(order_id)
            except _UNREADABLE as exc:
                key = ", ".join(getattr(exc, "__notes__", [])) or order_id
                raise UnreadableFillsError(
                    "정산을 기다리는 체결을 읽지 못해 예산을 환수하지 않는다: "
                    f"{bot_id} — {key}"
                ) from exc
        return total

    def get_reservations(self, bot_id: str) -> dict[str, float]:
        """특정 봇의 미체결 예약 내역 조회.

        Returns:
            ``{order_id: remaining_reserved, ...}`` — 두번째 항은
            주문의 **잔여 예약**(아직 정산되지 않은 예약 자금)이다. 부분체결된
            주문이면 이미 체결된 분을 제외한 잔여만 반영한다.
        """
        return {
            oid: amt for oid, (bid, amt) in self._reservations.items() if bid == bot_id
        }

    async def _persist_reservation(self, order_id: str) -> None:
        """예약 표의 그 주문 항목을 행에 upsert하고, 항목이 없으면 행을 지운다."""
        entry = self._reservations.get(order_id)
        if entry is None:
            await self._db.execute(
                "DELETE FROM treasury_reservations "
                "WHERE order_id = ? AND account_id = ?",
                (order_id, self._account_id),
            )
            return
        await self._db.execute(
            """INSERT INTO treasury_reservations
               (order_id, bot_id, account_id, remaining)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(order_id) DO UPDATE SET
                 bot_id = excluded.bot_id,
                 remaining = excluded.remaining,
                 updated_at = datetime('now')""",
            (order_id, entry[0], self._account_id, entry[1]),
        )

    def _restore_reservation(
        self, order_id: str, entry: tuple[str, float] | None, marked: bool
    ) -> None:
        """rollback 시 그 주문의 예약 항목과 표지를 연산 전으로(없었으면 부재)."""
        self._released.discard(order_id)
        if entry is None:
            self._reservations.pop(order_id, None)
            return
        self._reservations[order_id] = entry
        if marked:
            self._released.add(order_id)

    def _entry_kept(
        self,
        order_id: str,
        before: tuple[str, float] | None,
        left: tuple[str, float] | None,
    ) -> bool:
        """이 연산이 바꾼 예약 항목이 남긴 그대로인지 보고, 아니면 경고를 남긴다."""
        if before == left or self._reservations.get(order_id) == left:
            return True
        logger.warning(
            "다른 연산이 예약을 이어받아 되돌리지 않는다: order_id=%s", order_id
        )
        return False

    def _log_duplicate_validated(self, order_id: str, bot_id: str) -> None:
        """같은 id의 예약이 있는 검증 이벤트를 발행 없이 버리며 오류 로그를 남긴다."""
        logger.error(
            "같은 order_id의 예약이 이미 있어 검증 이벤트를 버린다: "
            "order_id=%s, bot_id=%s",
            order_id,
            bot_id,
        )

    def _is_my_event(self, event: object) -> bool:
        """이벤트가 이 Treasury의 계좌에 해당하는지 확인."""
        account_id: object = getattr(event, "account_id", None)
        if account_id is None:
            return False
        return account_id == self._account_id

    async def _on_order_validated(self, event: object) -> None:
        """검증된 주문을 제출 중으로 적은 채 승인하고 그 처리가 끝나기를 기다린다."""
        if not isinstance(event, OrderValidatedEvent):
            return

        if not self._is_my_event(event):
            return

        with self._submitting(event.order_id):
            await self._approve(event)

    @contextmanager
    def _submitting(self, order_id: str) -> Iterator[None]:
        """주문을 제출 중으로 적고 나갈 때 하나만 지운다(같은 ID가 겹칠 수 있다)."""
        self._in_submission.append(order_id)
        try:
            yield
        finally:
            self._in_submission.remove(order_id)

    async def _approve(self, event: OrderValidatedEvent) -> None:
        """승인/거부 발행 — 매수 실패는 예외 대신 terminal ``OrderRejectedEvent`` 로."""
        from ante.eventbus.events import OrderApprovedEvent, OrderRejectedEvent

        if event.order_id in self._reservations:
            self._log_duplicate_validated(event.order_id, event.bot_id)
            return

        from ante.account.gate import (
            active_trading_blocked,
            build_not_ready_notification,
            is_liquidation_reason,
            not_ready_reason,
        )

        if active_trading_blocked(
            self._runtime_readiness,
            self._account_id,
            broker_type=self._gate_broker_type,
            trading_mode=self._gate_trading_mode,
        ):
            reason = not_ready_reason(
                self._runtime_readiness,
                self._account_id,
                broker_type=self._gate_broker_type,
                trading_mode=self._gate_trading_mode,
            )
            await self._eventbus.publish(
                OrderRejectedEvent(
                    account_id=self._account_id,
                    order_id=event.order_id,
                    bot_id=event.bot_id,
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                    side=event.side,
                    quantity=event.quantity,
                    price=event.price,
                    order_type=event.order_type,
                    reason=reason,
                    exchange=event.exchange,
                )
            )
            await self._eventbus.publish(
                build_not_ready_notification(
                    account_id=self._account_id,
                    reason=reason,
                    side=event.side,
                    is_liquidation=is_liquidation_reason(getattr(event, "reason", "")),
                )
            )
            return

        if event.side == "buy" and event.order_type == "market" and event.price is None:
            resolver = self._order_reserve_price_resolver
            if resolver is None:
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=(
                            "market_buy_quote_unavailable: resolver not configured"
                        ),
                        exchange=event.exchange,
                    )
                )
                return
            try:
                quote = await resolver(event.symbol)
            except Exception as exc:
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=f"market_buy_quote_unavailable: {exc!s}",
                        exchange=event.exchange,
                    )
                )
                return

            if not is_valid_price(quote):
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=(
                            f"market_buy_quote_unavailable: "
                            f"non-finite or non-positive quote {_safe_repr(quote)}"
                        ),
                        exchange=event.exchange,
                    )
                )
                return
            try:
                quote_d = Decimal(str(quote))
            except Exception as exc:
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=(
                            f"market_buy_quote_unavailable: "
                            f"invalid quote {quote!r}: {exc!s}"
                        ),
                        exchange=event.exchange,
                    )
                )
                return

            quantity_d = Decimal(str(event.quantity))
            buffer = self._market_order_reserve_buffer_rate
            reserve_basis = quantity_d * quote_d * (Decimal("1") + buffer)
            commission_d = reserve_basis * Decimal(str(self._buy_commission_rate))
            total_reserve_d = reserve_basis + commission_d
            total_reserve_market_buy = float(total_reserve_d)

            if (
                not math.isfinite(total_reserve_market_buy)
                or total_reserve_market_buy <= 0
            ):
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=(
                            f"reserve_amount_invalid: "
                            f"total_reserve={total_reserve_market_buy}, "
                            f"quote={quote}, "
                            f"quantity={event.quantity}"
                        ),
                        exchange=event.exchange,
                    )
                )
                return

            try:
                success = await self.reserve_for_order(
                    event.bot_id, event.order_id, total_reserve_market_buy
                )
                if not success:
                    need = plain_money(total_reserve_market_buy, self._currency)
                    available = plain_money(
                        self.get_available(event.bot_id), self._currency
                    )
                    await self._eventbus.publish(
                        OrderRejectedEvent(
                            order_id=event.order_id,
                            bot_id=event.bot_id,
                            strategy_id=event.strategy_id,
                            symbol=event.symbol,
                            side=event.side,
                            quantity=event.quantity,
                            price=event.price,
                            order_type=event.order_type,
                            account_id=self._account_id,
                            reason=(
                                f"insufficient_budget: "
                                f"need {need}, available {available}"
                            ),
                            exchange=event.exchange,
                        )
                    )
                    return

                await self._eventbus.publish(
                    OrderApprovedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=None,
                        order_type=event.order_type,
                        stop_price=event.stop_price,
                        reserved_amount=total_reserve_market_buy,
                        account_id=self._account_id,
                        exchange=event.exchange,
                    )
                )
                return
            except DuplicateReservationError:
                self._log_duplicate_validated(event.order_id, event.bot_id)
                return
            except Exception as exc:
                logger.exception(
                    "Treasury reserve_for_order 실패 (market buy): "
                    "order_id=%s, bot_id=%s",
                    event.order_id,
                    event.bot_id,
                )
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=f"reserve_failed: {exc!s}",
                        exchange=event.exchange,
                    )
                )
                return

        price = event.price or 0.0
        estimated_cost = event.quantity * price
        commission_estimate = estimated_cost * self._buy_commission_rate
        total_reserve = estimated_cost + commission_estimate

        if event.side == "buy":
            if not math.isfinite(total_reserve) or total_reserve <= 0:
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=(
                            f"reserve_amount_invalid: "
                            f"total_reserve={total_reserve}, "
                            f"price={event.price}, "
                            f"quantity={event.quantity}"
                        ),
                        exchange=event.exchange,
                    )
                )
                return

            try:
                success = await self.reserve_for_order(
                    event.bot_id, event.order_id, total_reserve
                )
                if not success:
                    need = plain_money(total_reserve, self._currency)
                    available = plain_money(
                        self.get_available(event.bot_id), self._currency
                    )
                    await self._eventbus.publish(
                        OrderRejectedEvent(
                            order_id=event.order_id,
                            bot_id=event.bot_id,
                            strategy_id=event.strategy_id,
                            symbol=event.symbol,
                            side=event.side,
                            quantity=event.quantity,
                            price=event.price,
                            order_type=event.order_type,
                            account_id=self._account_id,
                            reason=(
                                f"insufficient_budget: "
                                f"need {need}, available {available}"
                            ),
                            exchange=event.exchange,
                        )
                    )
                    return

                await self._eventbus.publish(
                    OrderApprovedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        stop_price=event.stop_price,
                        reserved_amount=total_reserve,
                        account_id=self._account_id,
                        exchange=event.exchange,
                    )
                )
                return
            except DuplicateReservationError:
                self._log_duplicate_validated(event.order_id, event.bot_id)
                return
            except Exception as exc:
                logger.exception(
                    "Treasury reserve_for_order 실패: order_id=%s, bot_id=%s",
                    event.order_id,
                    event.bot_id,
                )
                await self._eventbus.publish(
                    OrderRejectedEvent(
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        account_id=self._account_id,
                        reason=f"reserve_failed: {exc!s}",
                        exchange=event.exchange,
                    )
                )
                return

        await self._eventbus.publish(
            OrderApprovedEvent(
                order_id=event.order_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                side=event.side,
                quantity=event.quantity,
                price=event.price,
                order_type=event.order_type,
                stop_price=event.stop_price,
                reserved_amount=0.0,
                account_id=self._account_id,
                exchange=event.exchange,
            )
        )

    async def _on_order_filled(self, event: object) -> None:
        """체결 이벤트 처리 — 매수는 예약 자금 정산, 매도는 대금을 예산에 더한다."""
        from ante.eventbus.events import OrderFilledEvent

        if not isinstance(event, OrderFilledEvent):
            return

        if not self._is_my_event(event):
            return

        if event.bot_id not in self._budgets:
            return
        await run_to_end(self._settle_fill(event))

    async def _settle_fill(self, event: Any) -> None:
        """체결 하나를 한 트랜잭션으로 정산한다. 실패하면 메모리를 되돌린다."""
        budget = self._budgets.get(event.bot_id)
        if not budget:
            return

        bot_id = event.bot_id
        order_id = event.order_id
        before: BotBudget | None = None
        after: BotBudget | None = None
        reservation_snapshot: tuple[str, float] | None = None
        marked = False
        left: tuple[str, float] | None = None

        try:
            async with self._db.transaction():
                if self._budgets.get(bot_id) is not budget:
                    return
                if event.fill_dedup_key:
                    inserted = await self._db.execute_fetch_one(
                        """INSERT OR IGNORE INTO treasury_fill_dedup
                           (fill_dedup_key, bot_id, account_id)
                           VALUES (?, ?, ?)
                           RETURNING fill_dedup_key""",
                        (event.fill_dedup_key, bot_id, self._account_id),
                    )
                    if inserted is None:
                        return
                record = None
                others: float | None = None
                if event.side == "buy" and self._order_tracker is not None:
                    record = await self._order_tracker.get(order_id)
                    unseen = self._order_tracker.submissions.unseen(order_id)
                    if record is not None and not unseen and self._order_closed(record):
                        others = await self._others_cost(order_id)
                before = replace(budget)
                reservation_snapshot = self._reservations.get(order_id)
                marked = order_id in self._released
                fill_value = self._apply_fill_settlement(event, budget, record, others)
                after = replace(budget)
                left = self._reservations.get(order_id)
                await self._persist_fill_settlement(event, budget, fill_value)
        except BaseException:
            if before is not None and after is None:
                after = replace(budget)
                left = self._reservations.get(order_id)
            if (
                before is not None
                and after is not None
                and self._entry_kept(order_id, reservation_snapshot, left)
            ):
                self._revert_budget(budget, before, after)
                self._restore_reservation(order_id, reservation_snapshot, marked)
                self._recount(budget)
            raise

    async def _others_cost(self, order_id: str) -> float:
        """같은 주문의 다른 체결의 몫. 읽지 못하면 경고하고 남은 예약 전부로 본다."""
        try:
            return await self._awaiting_cost(order_id)
        except _UNREADABLE:
            logger.warning(
                "정산을 기다리는 다른 체결을 읽지 못했다 -- 남은 예약을 모두 둔다: "
                "order_id=%s",
                order_id,
                exc_info=True,
            )
            return math.inf

    def _order_closed(self, record: OrderTrackerRecord) -> bool:
        """전량 체결됐거나 종결됐거나 해제가 정산을 기다리는 몫만 남긴 주문인가."""
        return (
            0 < record.ordered_qty <= record.recorded_filled_qty
            or record.status not in _OPEN_ORDER_STATUSES
            or record.order_id in self._released
        )

    def _apply_fill_settlement(
        self, event: Any, budget: BotBudget, record: Any, others: float | None
    ) -> float:
        """체결 정산의 메모리 갱신(await 없음)을 하고 체결 금액을 돌려준다."""
        fill_value: float = event.quantity * event.price

        if event.side == "buy":
            self._settle_buy_fill(event, budget, record, others)
        else:
            actual_proceeds = fill_value - event.commission
            budget.returned += actual_proceeds
            budget.available += actual_proceeds

        self._recount(budget)
        budget.last_updated = clock.now(UTC)
        return fill_value

    async def _persist_fill_settlement(
        self, event: Any, budget: BotBudget, fill_value: float
    ) -> None:
        """체결 정산의 예산·예약 행 저장과 거래 기록."""
        await self._save_budget(budget)
        if event.side == "buy":
            await self._persist_reservation(event.order_id)
        await self._log_transaction(
            bot_id=event.bot_id,
            tx_type="fill",
            amount=fill_value,
            description=(
                f"{event.side} {event.symbol} {event.quantity} "
                f"@ {plain_money(event.price, self._currency)}"
            ),
        )

    @staticmethod
    def _revert_budget(target: BotBudget, before: BotBudget, after: BotBudget) -> None:
        """실패한 연산의 증감만 되돌린다(필드가 직후 값 그대로면 직전 값으로)."""
        for name in ("allocated", "available", "reserved", "spent", "returned"):
            current = getattr(target, name)
            old = getattr(before, name)
            new = getattr(after, name)
            setattr(target, name, old if current == new else current - (new - old))
        if target.last_updated == after.last_updated:
            target.last_updated = before.last_updated

    def _settle_buy_fill(
        self, event: Any, budget: BotBudget, record: Any, others: float | None
    ) -> None:
        """매수 체결의 비례 정산. 닫힌 주문(``others`` 가 있다)이면 그 몫만 남긴다."""
        order_id = event.order_id
        actual_cost = _fill_cost(event)

        if record is None:
            self._settle_buy_full_fill(event, budget, actual_cost)
            return

        entry = self._reservations.get(order_id)
        remaining = entry[1] if entry else 0.0

        covered = min(remaining, actual_cost)
        budget.reserved = max(0.0, budget.reserved - covered)
        budget.spent += actual_cost
        remaining -= covered

        shortfall = actual_cost - covered
        budget.available -= shortfall
        if shortfall > slack(actual_cost, covered, *_sums(budget)):
            logger.warning(
                "market_order_reserve_shortfall: bot=%s order=%s "
                "shortfall=%s actual=%s (available may be negative)",
                event.bot_id,
                order_id,
                f"{shortfall:,.2f}",
                f"{actual_cost:,.2f}",
            )

        if others is not None:
            kept = min(remaining, others)
            budget.reserved = max(0.0, budget.reserved - (remaining - kept))
            budget.available += remaining - kept
            remaining = kept
        if entry is not None and (others is None or remaining > 0):
            self._reservations[order_id] = (entry[0], remaining)
        else:
            self._reservations.pop(order_id, None)
            self._released.discard(order_id)

    def _settle_buy_full_fill(
        self, event: Any, budget: BotBudget, actual_cost: float
    ) -> None:
        """tracker 부재 매수 full-fill pop-once 정산 (R1-2 fallback)."""
        entry = self._reservations.pop(event.order_id, None)
        self._released.discard(event.order_id)
        reserved_amount = entry[1] if entry else 0.0
        budget.reserved = max(0.0, budget.reserved - reserved_amount)
        budget.spent += actual_cost
        surplus = reserved_amount - actual_cost
        if surplus > 0:
            budget.available += surplus
        elif surplus < 0:
            extra_cost = -surplus
            budget.available -= extra_cost
            if extra_cost > slack(actual_cost, reserved_amount, *_sums(budget)):
                logger.warning(
                    "market_order_reserve_shortfall: bot=%s order=%s "
                    "extra_cost=%s reserved=%s actual=%s "
                    "(available may be negative)",
                    event.bot_id,
                    event.order_id,
                    f"{extra_cost:,.2f}",
                    f"{reserved_amount:,.2f}",
                    f"{actual_cost:,.2f}",
                )

    async def _on_order_cancelled(self, event: object) -> None:
        """주문 취소 시 예약 해제."""
        from ante.eventbus.events import OrderCancelledEvent

        if not isinstance(event, OrderCancelledEvent):
            return

        if not self._is_my_event(event):
            return

        tracker = self._order_tracker
        if tracker is None or not tracker.submissions.unseen(event.order_id):
            await self.release_reservation(event.bot_id, event.order_id)

    async def _on_order_failed(self, event: object) -> None:
        """주문 실패 시 예약 해제."""
        from ante.eventbus.events import OrderFailedEvent

        if not isinstance(event, OrderFailedEvent):
            return

        if not self._is_my_event(event):
            return

        if not self._may_live(event.order_id):
            await self.release_reservation(event.bot_id, event.order_id)

    def _may_live(self, order_id: str) -> bool:
        """증권사에 살아 있을 수 있는지. 그러면 끝낸 뒤에 풀 예약으로 적어 둔다."""
        tracker = self._order_tracker
        if tracker is None or not tracker.may_live(self._account_id, order_id):
            return False
        self._unsure.add(order_id)
        return True

    def owes(self, order_id: str) -> bool:
        """풀 차례에 남겨, 끝난 뒤 만료의 회수가 풀 예약인지."""
        return order_id in self._unsure

    async def reclaim_bot_reservations(self, bot_id: str) -> None:
        """그 봇의 닫힌 주문의 예약을 회수한다. 정산을 기다리는 매수의 것은 둔다."""
        looked_up = list(self.get_reservations(bot_id))
        if not looked_up:
            return

        closed = [oid for oid in looked_up if not await self._order_still_open(oid)]
        if not closed:
            return
        freed = await self._release_bot_reservations(bot_id, closed)
        if not freed:
            return
        held = len(self.get_reservations(bot_id))
        total_released = sum(freed.values())

        await self._log_transaction(
            bot_id=bot_id,
            tx_type="bot_stopped_release",
            amount=total_released,
            description=f"{len(freed)}건 예약 해제, {held}건 유지(열린 주문)",
        )
        logger.info(
            "봇 정지 예약 해제: %s -- %d건, %s, 유지 %d건",
            bot_id,
            len(freed),
            money(total_released, self._currency),
            held,
        )

    async def _order_still_open(self, order_id: str) -> bool:
        """제출 중이거나 열렸거나 정산을 기다리거나 조회가 실패한 주문이면 참이다."""
        if order_id in self._in_submission or self._may_live(order_id):
            return True
        if self._order_tracker is None:
            return False
        try:
            record = await self._order_tracker.get(order_id)
            if record is not None and record.status in _OPEN_ORDER_STATUSES:
                return True
            return order_id in await self._order_tracker.awaiting_settlement()
        except Exception:
            logger.warning(
                "봇 정지: 주문 %s 의 추적 조회 실패 -- 예약 유지",
                order_id,
                exc_info=True,
            )
            return True

    async def _release_expired_reservations(self) -> None:
        """만료나 취소됐거나, 풀려다 미룬 뒤 마지막 물음을 마친 주문의 예약을 푼다."""
        tracker = self._order_tracker
        if tracker is None:
            return
        count = 0
        total = 0.0
        try:
            expired: list[str] = []
            for order_id in list(self._reservations):
                live = tracker.may_live(self._account_id, order_id)
                owed = self.owes(order_id) and not tracker.submissions.keeps(order_id)
                record = await tracker.get(order_id)
                if not live and (
                    owed
                    if record is None or tracker.submissions.unseen(order_id)
                    else record.status in _RECLAIMED_ORDER_STATUSES
                    and record.account_id == self._account_id
                ):
                    expired.append(order_id)
            for order_id in expired:
                if order_id in await tracker.awaiting_settlement():
                    continue
                entry = self._reservations.get(order_id)
                if entry is None:
                    continue
                freed = await self.release_reservation(entry[0], order_id)
                if freed > 0:
                    count += 1
                    total += freed
        except Exception:
            logger.warning(
                "만료 주문 예약 회수 실패 -- 다음 회차에 다시 본다 (account=%s)",
                self._account_id,
                exc_info=True,
            )
        if count:
            logger.info(
                "만료 주문 예약 회수: %d건, %s (account=%s)",
                count,
                money(total, self._currency),
                self._account_id,
            )

    async def _release_bot_reservations(
        self, bot_id: str, order_ids: Collection[str]
    ) -> dict[str, float]:
        """봇의 예약 가운데 다시 보아도 닫힌 것을 한 트랜잭션으로 풀고 푼 것을 준다."""
        freed: dict[str, float] = {}
        marked: set[str] = set()
        budget: BotBudget | None = None
        changes: tuple[BotBudget, BotBudget] | None = None
        try:
            async with self._db.transaction():
                closed = [o for o in order_ids if not await self._order_still_open(o)]
                current = self.get_reservations(bot_id)
                freed = {oid: current[oid] for oid in closed if oid in current}
                marked = self._released & freed.keys()
                for order_id in freed:
                    self._reservations.pop(order_id, None)
                    self._released.discard(order_id)
                budget = self._budgets.get(bot_id)
                if budget and freed:
                    total = math.fsum(freed.values())
                    before = replace(budget)
                    budget.reserved = max(0.0, budget.reserved - total)
                    budget.available += total
                    budget.last_updated = clock.now(UTC)
                    self._recount(budget)
                    changes = (before, replace(budget))
                    await self._save_budget(budget)
                for order_id in freed:
                    await self._persist_reservation(order_id)
        except BaseException:
            kept = [
                oid
                for oid, amount in freed.items()
                if self._entry_kept(oid, (bot_id, amount), None)
            ]
            if budget and changes is not None:
                self._revert_budget(budget, *self._kept_share(changes, freed, kept))
            for oid in kept:
                self._restore_reservation(oid, (bot_id, freed[oid]), oid in marked)
            if budget:
                self._recount(budget)
            raise
        return freed

    @staticmethod
    def _kept_share(
        changes: tuple[BotBudget, BotBudget],
        pending: dict[str, float],
        kept: list[str],
    ) -> tuple[BotBudget, BotBudget]:
        """일괄 회수의 직전·직후 값을 되돌릴 주문들의 몫만 담은 쌍으로 좁힌다."""
        before, after = changes
        if len(kept) == len(pending):
            return changes
        room = before.reserved - after.reserved
        reserved = 0.0
        available = 0.0
        for order_id, amount in pending.items():
            share = min(amount, room)
            room -= share
            if order_id in kept:
                reserved += share
                available += amount
        narrowed = replace(
            after,
            reserved=after.reserved + reserved,
            available=after.available - available,
        )
        return narrowed, after

    def start_sync(
        self,
        broker: BrokerAdapter | None,
        position_history: PositionHistory,
        interval_seconds: int = 300,
        trading_mode: str = "live",
        price_resolver: Callable[[str], Awaitable[float]] | None = None,
    ) -> None:
        """계좌 잔고 주기적 동기화 시작.

        Args:
            broker: 브로커 어댑터. Virtual 모드에서는 None 허용.
            position_history: 포지션 이력 관리자.
            interval_seconds: 동기화 주기 (초).
            trading_mode: "live" 또는 "virtual".
            price_resolver: Virtual 모드에서 종목 현재가를 조회하는 콜백.
                None이면 avg_entry_price를 fallback으로 사용.
        """
        if self._sync_task and not self._sync_task.done():
            logger.warning(
                "이미 동기화 루프가 실행 중입니다 (account=%s)", self._account_id
            )
            return

        self._sync_interval_seconds = interval_seconds
        self._sync_coverage = None
        self._sync_task = asyncio.create_task(
            self._sync_loop(
                broker,
                position_history,
                interval_seconds,
                trading_mode=trading_mode,
                price_resolver=price_resolver,
            ),
            name=f"treasury-balance-sync-{self._account_id}",
        )
        logger.info(
            "잔고 동기화 시작 (주기: %d초, account=%s, mode=%s)",
            interval_seconds,
            self._account_id,
            trading_mode,
        )

    async def stop_sync(self) -> None:
        """잔고 동기화 중지."""
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass
            self._sync_task = None
            logger.info("잔고 동기화 중지 (account=%s)", self._account_id)
        self._sync_coverage = None

    async def _sync_loop(
        self,
        broker: BrokerAdapter | None,
        position_history: PositionHistory,
        interval_seconds: int,
        trading_mode: str = "live",
        price_resolver: Callable[[str], Awaitable[float]] | None = None,
    ) -> None:
        """주기적 잔고 동기화 루프."""
        started = clock.monotonic()
        try:
            while True:
                whole = self._whole_sync
                try:
                    if trading_mode == "virtual":
                        await self._do_sync_virtual(position_history, price_resolver)
                    else:
                        assert broker is not None, "Live 모드에서는 broker가 필수입니다"
                        await self._do_sync(broker, position_history)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    valued = (
                        isinstance(exc, IncompleteListError)
                        and not exc.cursor_broken
                        and self._whole_sync is not whole
                    )
                    logger.warning(
                        "잔고 동기화 실패 -- %s (account=%s)",
                        "받은 보유로 평가만 고침" if valued else "이전 값 유지",
                        self._account_id,
                        exc_info=True,
                    )
                if trading_mode != "virtual":
                    await self._tell_sync_health(started, whole)
                await self._release_expired_reservations()
                await asyncio.sleep(interval_seconds)
                if trading_mode != "virtual":
                    await self._tell_sync_health(started, self._whole_sync)
        except asyncio.CancelledError:
            raise

    async def _tell_sync_health(
        self, started: float, before: _WholeSync | None
    ) -> None:
        """기한을 넘겨 매수가 막힌 것과, 그것을 알린 뒤 풀린 것을 알린다."""
        since = started if before is None else max(started, before[0])
        try:
            if self._sync_overdue(since):
                with self._overdue_told.claim((self._account_id,)) as due:
                    if due:
                        await self._eventbus.publish(self._overdue_notice(before))
                        self._overdue_notified = True
            whole = self._whole_sync
            if (
                self._overdue_notified
                and whole is not None
                and self._sync_overdue(whole[0]) is False
            ):
                await self._eventbus.publish(
                    NotificationEvent(
                        level="info",
                        title="잔고 동기화 회복",
                        message=f"계좌 `{self._account_id}`",
                        category="system",
                    )
                )
                self._overdue_notified = False
        except Exception:
            logger.exception("잔고 동기화의 알림 실패: account=%s", self._account_id)

    def _overdue_notice(self, whole: _WholeSync | None) -> NotificationEvent:
        """온전한 동기화가 기한을 넘겼다는 알림."""
        last = (
            "서버를 띄운 뒤 없음"
            if whole is None
            else whole[1].isoformat(timespec="seconds")
        )
        return NotificationEvent(
            level="error",
            title="잔고 동기화가 기한을 넘김 — 직접 확인 필요",
            message=(
                f"계좌 `{self._account_id}`\n"
                f"기한을 넘긴 온전한 동기화: {last}\n"
                "동기화가 이어서 실패했거나 한 번에 오래 걸립니다. 그동안 총 노출 "
                "한도를 켠 봇의 매수는 거부되고, 미실현 손실 한도를 켠 봇의 매수도 "
                "거부될 수 있습니다. 매도는 나갑니다. 서버의 로그와 증권사 앱에서 "
                "계좌를 확인하세요."
            ),
            category="system",
        )

    def _sync_overdue(self, since: float) -> bool | None:
        """그 단조 시각에서 동기화의 기한이 지났는지. 주기가 불량이면 ``None``."""
        interval = self._sync_interval_seconds
        if not _is_positive_finite(interval):
            return None
        return clock.overdue(since, float(interval))

    def get_exposure_inputs(self) -> ExposureInputs:
        """매수의 총 노출의 판정에 쓸 값을 동기 조회한다.

        실전은 지금의 합계와 마지막 온전한 동기화의 합계 가운데 더 막는 쪽을
        항목마다 고른다. 그 동기화가 없거나 진입에서 동기화의 기한이 지났거나 값이
        유한하지 않으면 까닭을 채운다. 가상은 요약의 값 그대로다.
        """
        external = self._external_eval_now()
        exposure = self._eval_amount - external
        total = self._total_evaluation
        if not self._is_live():
            return ExposureInputs(exposure, total)
        whole = self._whole_sync
        if whole is None:
            return ExposureInputs(
                exposure, total, "no complete balance sync since startup"
            )
        entered, _, whole_total, whole_eval, _, _ = whole
        if self._sync_overdue(entered) is not False:
            return ExposureInputs(
                exposure,
                total,
                "no complete balance sync within twice the sync interval",
            )
        paired = whole_eval - external
        totals = (total, whole_total)
        if not all(_is_finite_number(v) for v in (exposure, paired, *totals)):
            return ExposureInputs(exposure, total, "balance amounts are not finite")
        return ExposureInputs(
            max(exposure, paired), min((t for t in totals if t > 0), default=total)
        )

    def _external_eval_now(self) -> float:
        """외부 평가액에서 지금 장부에 있거나 값이 다르게 두 번 온 종목의 몫을 뺀 값."""
        if self._outside is None:
            return self._external_eval_amount
        ledger, rows = self._outside
        held = ledger.held_symbols_sync(self._account_id)
        named = [sent_symbol(symbol) for symbol, _ in rows]
        held |= {s for s, _ in rows if named.count(sent_symbol(s)) > 1}
        return self._external_eval_amount - sum(
            value for symbol, value in rows if symbol in held and value > 0
        )

    def get_synced_price(self, symbol: str) -> tuple[float | None, str | None]:
        """잔고 동기화가 받은 그 종목의 현재가를 동기 조회한다.

        신선하면 ``(현재가, None)``, 아니면 ``(None, 상세)``다. 상세는
        ``SYNCED_PRICE_MISSING`` 또는 ``SYNCED_PRICE_STALE``이다. 받은 뒤
        ``2 × interval_seconds``를 넘으면 낡았다. ``start_sync`` 전이거나
        보관한 주기가 유한한 양수가 아니면 늘 ``SYNCED_PRICE_MISSING``이다.
        """
        entry = self._synced_prices.get(symbol)
        if entry is None:
            return None, SYNCED_PRICE_MISSING
        price, received_at = entry
        overdue = self._sync_overdue(received_at)
        if overdue is None:
            return None, SYNCED_PRICE_MISSING
        if overdue:
            return None, SYNCED_PRICE_STALE
        return price, None

    def get_last_sync_coverage(self) -> tuple[datetime, frozenset[str]] | None:
        """마지막으로 성공한 동기화의 진입 벽시계 시각과 다룬 종목을 동기 조회한다.

        이 프로세스에서 성공한 동기화가 없거나, 그 진입에서
        ``2 × interval_seconds``가 지났거나, 보관한 주기가 유한한 양수가
        아니면 ``None``이다.
        """
        coverage = self._sync_coverage
        if coverage is None:
            return None
        entered_mono, entered_at, symbols = coverage
        if self._sync_overdue(entered_mono) is not False:
            return None
        return entered_at, symbols

    def _record_synced_price(self, symbol: str, value: object) -> None:
        """검사를 지난 값만 받은 시각과 함께 동기화 시세 표에 덮어쓴다."""
        if _is_positive_finite(value):
            self._synced_prices[symbol] = (float(value), clock.monotonic())

    def _prune_synced_prices(self, handled_symbols: set[str]) -> None:
        """이번 동기화가 다루지 않은 종목을 동기화 시세 표에서 지운다."""
        for symbol in list(self._synced_prices):
            if symbol not in handled_symbols:
                del self._synced_prices[symbol]

    async def _do_sync(
        self,
        broker: BrokerAdapter,
        position_history: PositionHistory,
    ) -> None:
        """실전의 동기화 한 번. 보유가 다 오지 않으면 평가의 입력만 고치고 실패한다."""
        from ante.eventbus.events import BalanceSyncedEvent

        entered = (clock.monotonic(), clock.now(UTC))
        balance_data = await broker.get_account_balance()
        await self.sync_balance(balance_data)
        totals = (self._total_evaluation, self._eval_amount, self._purchase_amount)

        buyable = await broker.get_buyable(broker.purchasable_probe_symbol)
        self._purchasable_amount = buyable.get(
            "order_buyable_amount", self._purchasable_amount
        )

        incomplete: IncompleteListError | None = None
        try:
            broker_positions = await broker.get_positions()
        except IncompleteListError as exc:
            if exc.cursor_broken:
                raise
            incomplete = exc
            broker_positions = exc.received
        broker_positions = without_repeats(broker_positions)
        handled_symbols: set[str] = set()
        for pos in broker_positions:
            handled_symbols.add(pos["symbol"])
            self._record_synced_price(pos["symbol"], pos.get("current_price"))
        internal_positions = await position_history.get_all_positions(
            account_id=self._account_id
        )
        internal_symbols = {p.symbol for p in internal_positions}
        latest = self._own_prices | {
            symbol: self._synced_prices[symbol][0] for symbol in self._synced_prices
        }
        self._own_prices = {s: latest[s] for s in internal_symbols if s in latest}

        external_purchase = 0.0
        external_eval = 0.0
        outside: list[tuple[str, float]] = []
        own_purchase = 0.0
        own_eval = 0.0
        for pos in broker_positions:
            row_purchase = float(pos.get("avg_price", 0)) * float(
                pos.get("quantity", 0)
            )
            row_eval = float(pos.get("eval_amount", 0))
            if pos["symbol"] not in internal_symbols:
                external_purchase += row_purchase
                external_eval += row_eval
                outside += [(pos["symbol"], row_eval)]
            else:
                own_purchase += row_purchase
                own_eval += row_eval
        unreceived = [p for p in internal_positions if p.symbol not in handled_symbols]
        for held in unreceived:
            cost = held.avg_entry_price
            known = held.symbol in self._own_prices
            price = self._own_prices[held.symbol] if known else cost
            own_purchase += cost * held.quantity
            own_eval += price * held.quantity

        self._external_purchase_amount = external_purchase
        self._outside = (position_history, outside)
        self._external_eval_amount = external_eval
        self._whole_sync = (
            *entered,
            *totals,
            None if incomplete is None else (own_eval, own_purchase),
        )
        if incomplete is None:
            self._last_synced_at = clock.now(UTC)
        await self._save_state()

        if incomplete is None:
            await self._eventbus.publish(
                BalanceSyncedEvent(
                    account_id=self._account_id,
                    account_balance=self._account_balance,
                    purchasable_amount=self._purchasable_amount,
                    total_evaluation=self._total_evaluation,
                    external_purchase_amount=self._external_purchase_amount,
                    external_eval_amount=self._external_eval_amount,
                )
            )
        self._prune_synced_prices(handled_symbols)
        self._sync_coverage = (*entered, frozenset(handled_symbols | internal_symbols))
        if incomplete is not None:
            raise incomplete
        logger.info(
            "잔고 동기화 완료: 예수금=%s, 매수가능=%s, 외부종목=%d건 (account=%s)",
            f"{self._account_balance:,.0f}",
            f"{self._purchasable_amount:,.0f}",
            sum(1 for pos in broker_positions if pos["symbol"] not in internal_symbols),
            self._account_id,
        )

    async def _do_sync_virtual(
        self,
        position_history: PositionHistory,
        price_resolver: Callable[[str], Awaitable[float]] | None = None,
    ) -> None:
        """한 번의 잔고 동기화 수행 (Virtual 모드)."""
        from ante.eventbus.events import BalanceSyncedEvent

        entered = (clock.monotonic(), clock.now(UTC))
        positions = await position_history.get_all_positions(
            account_id=self._account_id
        )

        purchase_amount = 0.0
        eval_amount = 0.0
        handled_symbols: set[str] = set()
        for pos in positions:
            handled_symbols.add(pos.symbol)
            purchase_amount += pos.avg_entry_price * pos.quantity
            current_price: float = pos.avg_entry_price
            if price_resolver:
                try:
                    quote: object = await price_resolver(pos.symbol)
                except Exception:
                    logger.debug(
                        "Virtual 시세 조회 실패: %s"
                        " — avg_entry_price 사용 (account=%s)",
                        pos.symbol,
                        self._account_id,
                    )
                else:
                    if _is_finite_number(quote):
                        current_price = quote
                        self._record_synced_price(pos.symbol, quote)
                    else:
                        logger.debug(
                            "Virtual 시세가 유한한 실수가 아님: %s (%s)"
                            " — avg_entry_price 사용 (account=%s)",
                            pos.symbol,
                            type(quote).__name__,
                            self._account_id,
                        )
            eval_amount += current_price * pos.quantity

        if not (math.isfinite(eval_amount) and math.isfinite(purchase_amount)):
            raise ValueError(
                "Virtual 잔고 합계가 유한하지 않음 "
                f"(account={self._account_id}, positions={len(positions)})"
            )
        self._purchase_amount = purchase_amount
        self._eval_amount = eval_amount
        self._external_purchase_amount = 0.0
        self._external_eval_amount = 0.0
        self._last_synced_at = clock.now(UTC)
        await self._save_state()

        await self._eventbus.publish(
            BalanceSyncedEvent(
                account_id=self._account_id,
                account_balance=self._account_balance,
                purchasable_amount=self._purchasable_amount,
                total_evaluation=self._total_evaluation,
                external_purchase_amount=0.0,
                external_eval_amount=0.0,
            )
        )
        self._prune_synced_prices(handled_symbols)
        self._sync_coverage = (*entered, frozenset(handled_symbols))
        logger.info(
            "Virtual 잔고 동기화 완료: 매수금=%s, 평가금=%s, 포지션=%d건 (account=%s)",
            f"{purchase_amount:,.0f}",
            f"{eval_amount:,.0f}",
            len(positions),
            self._account_id,
        )

    async def sync_balance(self, balance_data: dict[str, float]) -> None:
        """KIS 잔고 데이터로 Treasury 상태 동기화.

        ``purchasable_amount``(주문가능액)는 무인자 ``get_account_balance``
        (``inquire-balance``)가 산출할 수 없어 반환 dict에 없으므로,
        ``sync_balance``는 이를 **읽지 않는다**. 주문가능액은 ``_do_sync``가
        ``BrokerAdapter.get_buyable`` 결과로 별도 주입한다(매수가능액 동기화 규약,
        treasury/04-treasury-interface 참조). 실전은 계좌 잔고를 ``cash_d2``로
        읽고, 없거나 0이면 미할당을 유지한다(treasury/03 「미할당의 산식」).
        """
        if not self._is_live():
            self._account_balance = balance_data.get("cash", self._account_balance)
            self._recalculate_unallocated()
        elif _is_finite_number(cash_d2 := balance_data.get("cash_d2")) and cash_d2:
            self._account_balance = float(cash_d2)
            self._recalculate_unallocated()
        else:
            self._account_balance = self._unallocated + self._held_by_bots()
            logger.warning(
                "잔고 동기화: cash_d2(D+2 예수금)를 판단할 수 없어 미할당을 유지한다"
                " — 계좌 잔고를 %s로 맞춤 (account=%s)",
                f"{self._account_balance:,.0f}",
                self._account_id,
            )
        self._total_evaluation = balance_data.get(
            "total_assets", self._total_evaluation
        )
        self._purchase_amount = balance_data.get(
            "purchase_amount", self._purchase_amount
        )
        self._eval_amount = balance_data.get("eval_amount", self._eval_amount)
        self._total_profit_loss = balance_data.get(
            "total_profit_loss", self._total_profit_loss
        )

        await self._save_state()

    def list_budgets(self) -> list[BotBudget]:
        """전체 봇 예산 목록 반환."""
        return list(self._budgets.values())

    def get_summary(self) -> dict[str, Any]:
        """자금 현황 요약. 키는 반환 dict가 정본이다.

        ``account_balance``는 ``account_balance`` 프로퍼티와 같은 값이다.
        ``purchasable_amount``는 실전 동기화가 ``BrokerAdapter.get_buyable``의
        ``order_buyable_amount``(대표 종목의 시장가 조회)로 채운다.
        ``total_available``은 봇 예산의 ``available``의 합이고,
        ``budget_exceeds_purchasable``은 ``purchasable_amount``가 0보다 크고
        ``total_available``이 그보다 클 때 True다. ``ante_purchase_amount``·
        ``ante_eval_amount``는 전체에서 ``external_*``을 뺀 값이다.
        """
        total_allocated = sum(b.allocated for b in self._budgets.values())
        total_reserved = sum(b.reserved for b in self._budgets.values())

        ante_purchase = self._purchase_amount - self._external_purchase_amount
        ante_eval = self._eval_amount - self._external_eval_amount
        ante_profit_loss = ante_eval - ante_purchase

        total_available = sum(b.available for b in self._budgets.values())
        budget_exceeds_purchasable = (
            self._purchasable_amount > 0 and total_available > self._purchasable_amount
        )

        return {
            "currency": self._currency,
            "account_balance": self._account_balance,
            "purchasable_amount": self._purchasable_amount,
            "total_evaluation": self._total_evaluation,
            "purchase_amount": self._purchase_amount,
            "eval_amount": self._eval_amount,
            "total_profit_loss": self._total_profit_loss,
            "total_allocated": total_allocated,
            "total_reserved": total_reserved,
            "total_available": total_available,
            "unallocated": self._unallocated,
            "bot_count": len(self._budgets),
            "external_purchase_amount": self._external_purchase_amount,
            "external_eval_amount": self._external_eval_amount,
            "ante_purchase_amount": ante_purchase,
            "ante_eval_amount": ante_eval,
            "ante_profit_loss": ante_profit_loss,
            "budget_exceeds_purchasable": budget_exceeds_purchasable,
            "account_number": self._account_number,
            "is_demo_trading": self._is_demo_trading,
            "last_sync_time": self.last_sync_time,
        }

    async def load_from_db(self) -> None:
        """DB에서 자금 상태 복원 (테스트용 리로드 포함).

        기존 메모리 상태를 초기화한 뒤 DB에서 다시 로드한다.
        """
        self._budgets.clear()
        self._reservations.clear()
        self._released.clear()
        self._drifted.clear()
        await self._load_from_db()

    async def _load_from_db(self) -> None:
        """DB에서 자금 상태 복원."""
        rows = await self._db.fetch_all(
            "SELECT * FROM treasury_state WHERE account_id = ?",
            (self._account_id,),
        )
        if rows:
            r = rows[0]
            self._account_balance = float(r["account_balance"])
            self._purchasable_amount = float(r["purchasable_amount"])
            self._total_evaluation = float(r["total_evaluation"])
            self._purchase_amount = float(r["purchase_amount"])
            self._eval_amount = float(r["eval_amount"])
            self._total_profit_loss = float(r["total_profit_loss"])
            self._external_purchase_amount = float(r["external_purchase_amount"])
            self._external_eval_amount = float(r["external_eval_amount"])
            last_synced = r["last_synced_at"]
            self._last_synced_at = (
                datetime.fromisoformat(last_synced) if last_synced else None
            )

        rows = await self._db.fetch_all(
            "SELECT * FROM bot_budgets WHERE account_id = ?",
            (self._account_id,),
        )
        for r in rows:
            self._budgets[r["bot_id"]] = BotBudget(
                bot_id=r["bot_id"],
                account_id=r["account_id"],
                allocated=float(r["allocated"]),
                available=float(r["available"]),
                reserved=float(r["reserved"]),
                spent=float(r["spent"]),
                returned=float(r["returned"]),
                last_updated=datetime.fromisoformat(r["last_updated"]),
            )

        rows = await self._db.fetch_all(
            "SELECT order_id, bot_id, remaining FROM treasury_reservations "
            "WHERE account_id = ?",
            (self._account_id,),
        )
        for r in rows:
            self._reservations[r["order_id"]] = (r["bot_id"], float(r["remaining"]))
        for budget in self._budgets.values():
            self._mark_drifted(budget)
            self._recount(budget)
        self._warn_unattributed_reserved()

        self._recalculate_unallocated()

    def _warn_unattributed_reserved(self) -> None:
        """어긋난 채 적재된 ``reserved``나 ``available``을 경고만 한다(값은 그대로)."""
        for bot_id, budget in self._budgets.items():
            held = math.fsum(self.get_reservations(bot_id).values())
            gap = budget.reserved - held
            if (bot_id, "reserved") in self._drifted:
                logger.warning(
                    "unattributed_reserved: bot=%s account=%s gap=%s",
                    bot_id,
                    self._account_id,
                    f"{gap:,.2f}",
                )
            elif (bot_id, "available") in self._drifted:
                counted = self._counted(budget) or (math.nan, math.nan)
                logger.warning(
                    "drifted_available: bot=%s account=%s gap=%s",
                    bot_id,
                    self._account_id,
                    budget.available - counted[0],
                )

    async def _save_state(self) -> None:
        """계좌 상태 저장."""
        await self._db.execute(
            """INSERT INTO treasury_state
               (account_id, account_balance, purchasable_amount,
                total_evaluation, currency,
                purchase_amount, eval_amount, total_profit_loss,
                external_purchase_amount, external_eval_amount,
                last_synced_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id) DO UPDATE SET
                 account_balance = excluded.account_balance,
                 purchasable_amount = excluded.purchasable_amount,
                 total_evaluation = excluded.total_evaluation,
                 currency = excluded.currency,
                 purchase_amount = excluded.purchase_amount,
                 eval_amount = excluded.eval_amount,
                 total_profit_loss = excluded.total_profit_loss,
                 external_purchase_amount = excluded.external_purchase_amount,
                 external_eval_amount = excluded.external_eval_amount,
                 last_synced_at = excluded.last_synced_at""",
            (
                self._account_id,
                self._account_balance,
                self._purchasable_amount,
                self._total_evaluation,
                self._currency,
                self._purchase_amount,
                self._eval_amount,
                self._total_profit_loss,
                self._external_purchase_amount,
                self._external_eval_amount,
                self._last_synced_at.isoformat() if self._last_synced_at else None,
            ),
        )

    async def _save_budget(self, budget: BotBudget) -> None:
        """봇 예산 저장."""
        account_id = require_account_id(
            budget.account_id, context="treasury._save_budget"
        )
        await self._db.execute(
            """INSERT INTO bot_budgets
               (bot_id, account_id, allocated, available, reserved,
                spent, returned, last_updated)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(bot_id) DO UPDATE SET
                 account_id = excluded.account_id,
                 allocated = excluded.allocated,
                 available = excluded.available,
                 reserved = excluded.reserved,
                 spent = excluded.spent,
                 returned = excluded.returned,
                 last_updated = excluded.last_updated""",
            (
                budget.bot_id,
                account_id,
                budget.allocated,
                budget.available,
                budget.reserved,
                budget.spent,
                budget.returned,
                budget.last_updated.isoformat(),
            ),
        )

    def _snapshot_assets(self, snapshot_date: str) -> dict[str, Any] | None:
        """그날의 행에 적을 자산의 값. 실전에서 쓰지 않을 때는 ``None``."""
        summary = self.get_summary()
        unallocated = summary["unallocated"]
        picked = (summary["ante_eval_amount"], summary["ante_purchase_amount"])
        if self._is_live():
            whole = self._whole_sync
            candidates = [picked]
            if whole is not None:
                *_, whole_eval, whole_purchase, own = whole
                candidates.append(
                    (
                        whole_eval - self._external_eval_amount,
                        whole_purchase - self._external_purchase_amount,
                    )
                )
                if own is not None:
                    candidates.append(own)
            usable = [c for c in candidates if _is_positive_finite(c[0] + unallocated)]
            if usable:
                picked = min(usable, key=lambda c: c[0])
            elif whole is None:
                logger.warning(
                    "일별 스냅샷을 쓰지 않음 — 온전한 동기화가 없고 총 자산이 양수가 "
                    "아님: account=%s date=%s total_asset=%s",
                    self._account_id,
                    snapshot_date,
                    picked[0] + unallocated,
                )
                return None
        return {
            "total_asset": picked[0] + unallocated,
            "ante_eval_amount": picked[0],
            "ante_purchase_amount": picked[1],
            "unallocated": unallocated,
            "account_balance": summary["account_balance"],
            "total_allocated": summary["total_allocated"],
            "bot_count": summary["bot_count"],
        }

    async def save_daily_snapshot(self, snapshot_date: str) -> None:
        """당일 자산 현황만 스냅샷에 저장 (하위 호환).

        DailyReportEvent 기반의 take_snapshot()이 주 진입점이며,
        이 메서드는 이벤트 발행 전 자산 현황만 먼저 기록할 때 사용한다.
        실전에서 행을 쓰지 않는 때는 ``treasury/08`` 「실전의 평가액」이 정한다.

        Args:
            snapshot_date: YYYY-MM-DD 형식의 날짜 문자열.
        """
        assets = self._snapshot_assets(snapshot_date)
        if assets is None:
            return
        await self._db.execute(
            """INSERT INTO treasury_daily_snapshots
               (account_id, snapshot_date, total_asset,
                ante_eval_amount, ante_purchase_amount,
                unallocated, account_balance, total_allocated, bot_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
                 total_asset = excluded.total_asset,
                 ante_eval_amount = excluded.ante_eval_amount,
                 ante_purchase_amount = excluded.ante_purchase_amount,
                 unallocated = excluded.unallocated,
                 account_balance = excluded.account_balance,
                 total_allocated = excluded.total_allocated,
                 bot_count = excluded.bot_count""",
            (
                self._account_id,
                snapshot_date,
                *assets.values(),
            ),
        )

    async def take_snapshot(self, event: object) -> dict[str, Any] | None:
        """DailyReportEvent 수신 시 자산 현황 + 성과 필드를 합쳐 스냅샷 저장.

        Args:
            event: DailyReportEvent 인스턴스.

        Returns:
            저장된 스냅샷 dict. DailyReportEvent가 아니거나 행을 쓰지 않으면 None.
        """
        from ante.eventbus.events import DailyReportEvent

        if not isinstance(event, DailyReportEvent):
            return None

        snapshot_date = event.report_date
        assets = self._snapshot_assets(event.report_date)
        if assets is None:
            await self._cleanup_old_snapshots()
            return None

        snapshot_data: dict[str, Any] = {
            "account_id": self._account_id,
            "snapshot_date": snapshot_date,
            **assets,
            "daily_pnl": event.daily_pnl,
            "daily_return": event.daily_return,
            "net_trade_amount": event.net_trade_amount,
            "unrealized_pnl": event.unrealized_pnl,
        }

        await self._db.execute(
            """INSERT INTO treasury_daily_snapshots
               (account_id, snapshot_date, total_asset,
                ante_eval_amount, ante_purchase_amount,
                unallocated, account_balance, total_allocated, bot_count,
                daily_pnl, daily_return, net_trade_amount, unrealized_pnl)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
                 total_asset = excluded.total_asset,
                 ante_eval_amount = excluded.ante_eval_amount,
                 ante_purchase_amount = excluded.ante_purchase_amount,
                 unallocated = excluded.unallocated,
                 account_balance = excluded.account_balance,
                 total_allocated = excluded.total_allocated,
                 bot_count = excluded.bot_count,
                 daily_pnl = excluded.daily_pnl,
                 daily_return = excluded.daily_return,
                 net_trade_amount = excluded.net_trade_amount,
                 unrealized_pnl = excluded.unrealized_pnl""",
            (
                snapshot_data["account_id"],
                snapshot_data["snapshot_date"],
                snapshot_data["total_asset"],
                snapshot_data["ante_eval_amount"],
                snapshot_data["ante_purchase_amount"],
                snapshot_data["unallocated"],
                snapshot_data["account_balance"],
                snapshot_data["total_allocated"],
                snapshot_data["bot_count"],
                snapshot_data["daily_pnl"],
                snapshot_data["daily_return"],
                snapshot_data["net_trade_amount"],
                snapshot_data["unrealized_pnl"],
            ),
        )

        await self._cleanup_old_snapshots()

        logger.info(
            "일별 스냅샷 저장: account=%s, date=%s, pnl=%.0f",
            self._account_id,
            snapshot_date,
            event.daily_pnl,
        )

        return snapshot_data

    async def get_daily_snapshot(self, snapshot_date: str) -> dict[str, Any] | None:
        """특정 날짜의 스냅샷 조회.

        Args:
            snapshot_date: YYYY-MM-DD 형식의 날짜 문자열.

        Returns:
            스냅샷 딕셔너리 또는 None.
        """
        rows = await self._db.fetch_all(
            """SELECT * FROM treasury_daily_snapshots
               WHERE account_id = ? AND snapshot_date = ?""",
            (self._account_id, snapshot_date),
        )
        if not rows:
            return None
        return self._row_to_snapshot(rows[0])

    async def get_prev_day_snapshot(self, before_date: str) -> dict[str, Any] | None:
        """``snapshot_date < before_date``인 가장 최근 스냅샷. 없으면 None."""
        rows = await self._db.fetch_all(
            """SELECT * FROM treasury_daily_snapshots
               WHERE account_id = ? AND snapshot_date < ?
               ORDER BY snapshot_date DESC LIMIT 1""",
            (self._account_id, before_date),
        )
        if not rows:
            return None
        return self._row_to_snapshot(rows[0])

    async def get_latest_snapshot(self) -> dict[str, Any] | None:
        """가장 최근 일별 스냅샷 조회.

        Returns:
            최신 스냅샷 딕셔너리 또는 None.
        """
        rows = await self._db.fetch_all(
            """SELECT * FROM treasury_daily_snapshots
               WHERE account_id = ?
               ORDER BY snapshot_date DESC LIMIT 1""",
            (self._account_id,),
        )
        if not rows:
            return None
        return self._row_to_snapshot(rows[0])

    async def get_snapshots(
        self, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        """날짜 범위의 스냅샷 조회.

        Args:
            start_date: 시작 날짜 (YYYY-MM-DD, 포함).
            end_date: 종료 날짜 (YYYY-MM-DD, 포함).

        Returns:
            스냅샷 딕셔너리 리스트 (날짜순 정렬).
        """
        rows = await self._db.fetch_all(
            """SELECT * FROM treasury_daily_snapshots
               WHERE account_id = ? AND snapshot_date >= ? AND snapshot_date <= ?
               ORDER BY snapshot_date ASC""",
            (self._account_id, start_date, end_date),
        )
        return [self._row_to_snapshot(r) for r in rows]

    async def _cleanup_old_snapshots(self) -> None:
        """5년 초과 스냅샷 자동 삭제."""
        cutoff = (clock.now(UTC) - timedelta(days=_SNAPSHOT_RETENTION_DAYS)).strftime(
            "%Y-%m-%d"
        )
        await self._db.execute(
            """DELETE FROM treasury_daily_snapshots
               WHERE account_id = ? AND snapshot_date < ?""",
            (self._account_id, cutoff),
        )

    @staticmethod
    def _row_to_snapshot(row: Any) -> dict[str, Any]:
        """DB 행을 스냅샷 딕셔너리로 변환."""
        return {
            "account_id": row["account_id"],
            "snapshot_date": row["snapshot_date"],
            "total_asset": float(row["total_asset"]),
            "ante_eval_amount": float(row["ante_eval_amount"]),
            "ante_purchase_amount": float(row["ante_purchase_amount"]),
            "unallocated": float(row["unallocated"]),
            "account_balance": float(row["account_balance"]),
            "total_allocated": float(row["total_allocated"]),
            "bot_count": int(row["bot_count"]),
            "daily_pnl": float(row["daily_pnl"]),
            "daily_return": float(row["daily_return"]),
            "net_trade_amount": float(row["net_trade_amount"]),
            "unrealized_pnl": float(row["unrealized_pnl"]),
            "created_at": row["created_at"],
        }

    async def _on_daily_report(self, event: object) -> None:
        """DailyReportEvent 핸들러 -- 일별 스냅샷 저장."""
        from ante.eventbus.events import DailyReportEvent

        if not isinstance(event, DailyReportEvent):
            return

        if not self._is_my_event(event):
            return

        await self.take_snapshot(event)

    async def _log_transaction(
        self,
        bot_id: str,
        tx_type: TransactionType,
        amount: float,
        description: str = "",
    ) -> None:
        """자금 거래 이력 기록."""
        await self._db.execute(
            """INSERT INTO treasury_transactions
               (bot_id, account_id, transaction_type, amount, description)
               VALUES (?, ?, ?, ?, ?)""",
            (bot_id, self._account_id, tx_type, amount, description),
        )
