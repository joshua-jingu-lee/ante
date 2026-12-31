"""OrderTracker — 추적 주문 영속 + 누적 체결 단조 advance."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Collection, Coroutine
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from enum import StrEnum
from math import inf
from typing import TYPE_CHECKING, Any, NamedTuple

from ante.account.errors import AccountNotFoundError
from ante.account.scoping import require_account_id
from ante.account.timezone import day_zone
from ante.core import clock
from ante.core.amounts import slack
from ante.core.fill_report import (
    HeldFillError,
    PriceBasis,
    Stage,
    UnfitFill,
    order_number_key,
    sent_symbol,
)
from ante.core.time import UnreadableTimezoneError, business_date
from ante.core.uncancelled import run_to_end
from ante.trade.order_numbers import FoldedFills, NumberRow, fold_fills, living_number
from ante.trade.order_submissions import OrderSubmissions, Submission

if TYPE_CHECKING:
    from ante.broker.exceptions import IncompleteListError
    from ante.broker.models import LivingAnswer
    from ante.core.database import Database
    from ante.eventbus.events import (
        OrderApprovedEvent,
        OrderFilledEvent,
        OrderSubmittedEvent,
    )
    from ante.trade.fill_outbox import FillOutbox
    from ante.trade.models import TradeRecord

logger = logging.getLogger(__name__)


_LATE_FILL_WINDOW = timedelta(days=2)
"기동한 뒤의 첫 폴이 다시 볼 수 있는 취소의 때(감시의 창을 덮는다)."


def _utc_text(ago: timedelta = timedelta(0)) -> str:
    """시계의 현재(``ago`` 앞의) UTC 시각을 ``YYYY-MM-DD HH:MM:SS`` 로."""
    return (clock.now(UTC) - ago).strftime("%Y-%m-%d %H:%M:%S")


def _submitted_moment(event: OrderSubmittedEvent) -> datetime:
    """제출의 시각. 이벤트의 시각이 없거나 시간대가 없으면 경고하고 지금이다."""
    stamp = event.timestamp
    if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
        return stamp
    logger.warning(
        "제출 이벤트의 시각을 읽지 못해 지금으로 적는다: order_id=%s timestamp=%r",
        event.order_id,
        stamp,
    )
    return clock.now(UTC)


class OrderStatus(StrEnum):
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    FAILED = "failed"
    EXPIRED = "expired"


ORDER_STATUS_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.OPEN: {
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.FAILED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.PARTIALLY_FILLED: {
        OrderStatus.PARTIALLY_FILLED,
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.FAILED,
        OrderStatus.EXPIRED,
    },
    OrderStatus.FILLED: {OrderStatus.FILLED},
    OrderStatus.CANCELLED: {OrderStatus.CANCELLED},
    OrderStatus.REJECTED: {OrderStatus.REJECTED},
    OrderStatus.FAILED: {OrderStatus.FAILED},
    OrderStatus.EXPIRED: {OrderStatus.EXPIRED},
}

OPEN_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED}
)
TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(OrderStatus) - OPEN_STATUSES
LATE_FILL_WATCH_STATUSES: frozenset[OrderStatus] = frozenset(
    {OrderStatus.CANCELLED, OrderStatus.EXPIRED}
)

ORDER_TRACKER_SCHEMA = """
CREATE TABLE IF NOT EXISTS order_tracker (
    order_id            TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL,
    bot_id              TEXT NOT NULL,
    strategy_id         TEXT NOT NULL,
    broker_order_id     TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    side                TEXT NOT NULL,
    order_type          TEXT NOT NULL DEFAULT '',
    ordered_qty         REAL NOT NULL DEFAULT 0.0,
    order_price         REAL,
    exchange            TEXT,
    stop_price          REAL,
    recorded_filled_qty REAL NOT NULL DEFAULT 0.0,
    avg_fill_price      REAL NOT NULL DEFAULT 0.0,
    status              TEXT NOT NULL DEFAULT 'open',
    submitted_at        TEXT,
    submitted_date      TEXT NOT NULL,
    last_polled_at      TEXT,
    terminal_at         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_order_tracker_broker
    ON order_tracker(account_id, broker_order_id, submitted_date);
CREATE INDEX IF NOT EXISTS idx_order_tracker_number
    ON order_tracker(account_id, LTRIM(TRIM(broker_order_id), '0'));
CREATE INDEX IF NOT EXISTS idx_order_tracker_open
    ON order_tracker(account_id, status);
CREATE TABLE IF NOT EXISTS order_broker_numbers (
    order_id        TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    account_id      TEXT NOT NULL,
    broker_order_id TEXT,
    number_date     TEXT NOT NULL,
    row_qty         REAL NOT NULL DEFAULT 0.0,
    filled_qty      REAL NOT NULL DEFAULT 0.0,
    filled_amount   REAL NOT NULL DEFAULT 0.0,
    recorded_at     TEXT NOT NULL,
    PRIMARY KEY (order_id, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_order_broker_numbers_number
    ON order_broker_numbers(account_id, broker_order_id, number_date);
CREATE INDEX IF NOT EXISTS idx_order_broker_numbers_key
    ON order_broker_numbers(account_id, LTRIM(TRIM(broker_order_id), '0'));
"""

_BY_NUMBER = """JOIN (
    SELECT order_id, submitted_date AS number_date, 0 AS revised,
           recorded_filled_qty AS counted,
           recorded_filled_qty * avg_fill_price AS amount FROM order_tracker o
     WHERE account_id = ?1 AND LTRIM(TRIM(broker_order_id), '0') = ?2 AND NOT EXISTS (
         SELECT 1 FROM order_broker_numbers n WHERE n.order_id = o.order_id)
    UNION ALL
    SELECT order_id, number_date, 1 AS revised, filled_qty, filled_amount
      FROM order_broker_numbers
     WHERE account_id = ?1 AND LTRIM(TRIM(broker_order_id), '0') = ?2
) m ON m.order_id = t.order_id"""
"증권사의 번호로 주문을 찾는 유일한 자리. ``?2`` 는 ``order_number_key`` 의 꼴이다."


@dataclass(frozen=True, slots=True)
class RecordFillResult:
    """``record_fill`` CAS 결과.

    Attributes:
        delta: 적용된 증분(``new_cumulative - 이전 recorded``). no-op이면 0.
        confirmed_cumulative: **CAS ``RETURNING recorded_filled_qty`` 로 확정된**
            누적 체결량(= new_cumulative). no-op이면 직전 recorded 값이다.
        new_status: advance 후 확정된 주문 상태(``filled``·``partially_filled``,
            종결된 행이면 유지한 그 상태). no-op 이면 직전 status 다.
        price: 그 체결분의 단가. no-op 이면 0이다.
    """

    delta: float
    confirmed_cumulative: float
    new_status: str = ""
    price: float = 0.0


def priced_fill(
    booked_qty: float,
    booked_average: float,
    cumulative: float,
    average: float,
    price: float,
    basis: PriceBasis,
) -> tuple[float, float]:
    """늘어난 체결분의 단가와 저장할 평균(spec 18 §4.4, §5.5).

    ``average`` 는 주문의 새 누적 평균이고 ``price`` 는 그 관측이 온 번호의 가격이다.
    """
    delta = cumulative - booked_qty
    booked, seen = booked_qty * booked_average, cumulative * average
    gap, allowed = seen - booked, slack(seen, booked)
    if basis is PriceBasis.FILLED:
        if abs(gap - delta * average) <= allowed:
            return average, average
        if gap > allowed:
            return gap / delta, average
    return price, (booked + delta * price) / cumulative


@dataclass(frozen=True, slots=True)
class OrderTrackerRecord:
    """추적 주문 스냅샷."""

    order_id: str
    account_id: str
    bot_id: str
    strategy_id: str
    broker_order_id: str
    symbol: str
    side: str
    order_type: str
    ordered_qty: float
    recorded_filled_qty: float
    avg_fill_price: float
    status: str
    submitted_at: str | None
    submitted_date: str
    order_price: float | None = None
    exchange: str | None = None
    stop_price: float | None = None
    number_unknown: bool = False

    @property
    def is_open(self) -> bool:
        """아직 끝나지 않은 주문인지."""
        return self.status in OPEN_STATUSES

    def is_whole(self, filled: float) -> bool:
        """그 누적이면 전량인지."""
        return filled >= self.ordered_qty > 0

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> OrderTrackerRecord:
        raw_price = row.get("order_price")
        raw_stop = row.get("stop_price")
        return cls(
            order_id=row["order_id"],
            account_id=row["account_id"],
            bot_id=row["bot_id"],
            strategy_id=row["strategy_id"],
            broker_order_id=row["broker_order_id"],
            symbol=row["symbol"],
            side=row["side"],
            order_type=row.get("order_type", "") or "",
            ordered_qty=float(row.get("ordered_qty", 0.0) or 0.0),
            recorded_filled_qty=float(row.get("recorded_filled_qty", 0.0) or 0.0),
            avg_fill_price=float(row.get("avg_fill_price", 0.0) or 0.0),
            status=row["status"],
            submitted_at=row.get("submitted_at"),
            submitted_date=row["submitted_date"],
            order_price=float(raw_price) if raw_price is not None else None,
            exchange=row.get("exchange"),
            stop_price=float(raw_stop) if raw_stop is not None else None,
            number_unknown=bool(row.get("number_unknown", False)),
        )

    def to_open_order_dict(self) -> dict[str, object]:
        """통일 OpenOrder dict 스키마로 매핑.

        OrderView ``get_open_orders`` 의 SSOT 스키마. 전략/telegram/IPC 소비자가
        공통으로 의존한다. ``remaining_qty = ordered_qty - recorded_filled_qty``
        (중복방어 판단용). ``amount`` (예약 금액)는 Treasury 도메인이지
        OrderView 가시성이 아니므로 **제외**한다.

        스키마 SSOT: ``docs/specs/strategy/03-04-provider-and-views.md``.
        """
        remaining = self.ordered_qty - self.recorded_filled_qty
        return {
            "order_id": self.order_id,
            "symbol": self.symbol,
            "side": self.side,
            "ordered_qty": self.ordered_qty,
            "recorded_filled_qty": self.recorded_filled_qty,
            "remaining_qty": remaining if remaining > 0 else 0.0,
            "status": self.status,
            "submitted_at": self.submitted_at,
            "order_type": self.order_type,
            "stop_price": self.stop_price,
            "submitted_date": self.submitted_date,
        }


@dataclass(frozen=True, slots=True)
class NumberedOrder:
    """번호로 찾은 주문과 그 번호의 날짜. ``revised`` 면 정정한 주문이다.

    ``counted`` 와 ``amount`` 는 그 번호에 앞서 적은 누적 수량과 금액이다."""

    record: OrderTrackerRecord
    date: str
    revised: bool
    counted: float = 0.0
    amount: float = 0.0


@dataclass(frozen=True, slots=True)
class HeldFill:
    """통보가 보류된 주문의 번호 하나. ``record`` 는 처음 보류할 때의 기록이다."""

    record: OrderTrackerRecord
    unfit: UnfitFill


@dataclass(frozen=True, slots=True)
class _Judged:
    """살아 있는 주문의 답을 주문에 댄 결과. ``used`` 가 아니면 쓰지 않은 답이다."""

    number: str | None = None
    settled: bool = False
    old: bool = False
    used: bool = True


class FillDoubt(StrEnum):
    """그 종목의 체결을 다 반영했다고 말할 수 없는 까닭. 대사의 사유로 쓴다."""

    HELD = "체결의 통보가 보류돼 보정하지 않음"
    NAMELESS = "주문번호 없는 체결이 있어 보정하지 않음"
    UNSEEN = "기동 뒤 체결 내역을 다 읽지 못해 보정하지 않음"
    UNANSWERED = "보내는 중이거나 접수 여부를 모르는 주문이 있어 보정하지 않음"
    UNREAD = "마지막 체결 내역을 다 반영하지 못해 보정하지 않음"
    RESTED = "대사가 미룬 종목이 있음"


@dataclass(slots=True)
class Provisional:
    """증권사가 장부보다 적을 때, 고쳤다면 적었을 보유(trade/03-07).

    ``ahead`` 는 장부보다 앞서 줄여 둔 몫의 남은 것이다."""

    quantity: float
    avg_price: float
    ahead: float

    def move(self, side: str, quantity: float, price: float, *, caused: bool) -> None:
        """체결 하나를 옮긴다. 까닭이던 주문이면 줄여 둔 몫에서 먼저 던다."""
        caused = caused and self.ahead > 0
        if side == "sell":
            already = min(quantity, self.ahead) if caused else 0.0
            self.ahead -= already
            self.quantity = max(self.quantity - quantity + already, 0.0)
            return
        cost = self.quantity * self.avg_price + quantity * price
        mixed = cost / (self.quantity + quantity)
        self.avg_price = max(self.avg_price, mixed) if caused else mixed
        self.ahead += quantity if caused else 0.0
        self.quantity += 0.0 if caused else quantity


@dataclass(eq=False, slots=True)
class Rested:
    """대사가 맞추지 않고 미룬 종목. ``bot_id`` 는 그 대사가 맞추던 봇이다.

    ``owned`` 가 아니면 ``later`` (표지의 뒤에 낸 주문)의 밖이 모두 까닭이던 주문이다.
    """

    bot_id: str
    symbol: str
    reason: str
    order_ids: frozenset[str]
    owned: bool = False
    later: set[str] = field(default_factory=set)
    held: Provisional | None = None

    def caused_by(self, order_id: str) -> bool:
        """그 주문의 체결이 잠정 보유에 이미 들었을 수 있는지."""
        unnamed = not self.owned and order_id not in self.later
        return unnamed or order_id in self.order_ids


class Began(NamedTuple):
    """대사 하나가 보유를 묻는 때. 그때 있던 표지와, 그때까지 장부에 든 일의 차례다."""

    marks: Collection[Rested] = ()
    nth: float = inf


class Doubt(NamedTuple):
    """까닭 하나와 그 주문, 보류, 대사가 쉴 종목. 주문이 없으면 주인을 모른다."""

    kind: FillDoubt
    record: OrderTrackerRecord | Submission | Rested | None = None
    unfit: UnfitFill | None = None
    symbols: Collection[str] = ()


async def _never(*_: str) -> bool:
    """물을 곳이 없으면 환수한 봇도, 추적을 되살려도 되는 주문도 없다."""
    return False


class OrderTracker:
    """추적 주문 영속 저장소 + 누적 체결 단조 advance.

    ``record_fill`` 은 ``FillApplier`` 의 단일 트랜잭션 + ``asyncio.Lock`` 안에서만
    호출되어야 한다 (멱등·crash 원자성은 FillApplier 가 보장). ``open``/
    ``mark_terminal``/``expire_stale`` 는 자체 commit 을 소유한다 — 외부
    ``Database.transaction()`` 내부에서 호출하지 않는다.

    인메모리 open 캐시: LIVE ``ctx.get_open_orders()`` 의 sync 백엔드.
    캐시는 **commit 된 DB 상태의 미러**일 뿐 진리원이 아니다(DB 가 SSOT).
    """

    def __init__(
        self,
        db: Database,
        outbox: FillOutbox | None = None,
        day_zone: Callable[[str], tzinfo] = lambda _: day_zone(None),
        refunded: Callable[[str], Awaitable[bool]] = _never,
        may_revive: Callable[[str, str], Awaitable[bool]] = _never,
    ) -> None:
        self._db = db
        self._outbox = outbox
        self._day_zone = day_zone
        self._refunded = refunded
        self._may_revive = may_revive
        self.submissions = OrderSubmissions(db)
        self._open_cache: dict[tuple[str, str, str], OrderTrackerRecord] = {}
        self._last = (0, "")
        self._modifying: set[str] = set()
        self._unknown_since: dict[str, float] = {}
        self._old_answers: dict[str, str] = {}
        self._history_since: dict[str, str] = {}
        self._history_whole: set[str] = set()
        self._history_seen: set[str] = set()
        self._unread: set[str] = set()
        self._rested: dict[str, dict[str, Rested]] = {}
        self._nth = 0
        self._filled: dict[tuple[str, str], int] = {}
        self._read_at: dict[str, tuple[float, float]] = {}
        self._nameless: dict[str, dict[str, frozenset[str]]] = {}
        self._list_cut: set[str] = set()
        self._held: dict[str, dict[str, HeldFill]] = {}
        self._unlooked: dict[str, OrderTrackerRecord] = {}
        self._stuck: dict[str, dict[str, str]] = {}

    def day_zone(self, account_id: str) -> tzinfo:
        """그 계좌의 하루의 시간대. 제출일과 체결의 폴이 함께 쓴다."""
        return self._day_zone(account_id)

    def is_past_day(self, record: OrderTrackerRecord) -> bool:
        """제출일이 그 계좌의 오늘보다 앞인지. 판정할 수 없으면 거짓이다."""
        try:
            datetime.strptime(record.submitted_date, "%Y%m%d")
            today = business_date(clock.now(UTC), self.day_zone(record.account_id))
        except Exception:
            logger.warning(
                "주문이 지난 날의 것인지 판정하지 못함: order=%s submitted_date=%r",
                record.order_id,
                record.submitted_date,
                exc_info=True,
            )
            return False
        return len(record.submitted_date) == len(today) and (
            record.submitted_date < today
        )

    @property
    def last_order_id(self) -> str:
        """추적에 마지막으로 적힌 주문의 ID(없으면 빈 글)."""
        return self._last[1]

    async def initialize(self) -> None:
        """스키마 생성 + open 캐시 warm.

        DB 의 open/partially_filled row 로 캐시를 적재한다. warm 완료 전 sync
        조회는 빈 결과(cold)일 수 있으며, 이는 best-effort 한계다(DB 가 진리원,
        잔여 안전망은 reconciler).
        """
        await self._db.execute_script(ORDER_TRACKER_SCHEMA)
        await self.submissions.initialize()
        await self._warm_open_cache()
        last = await self._db.fetch_one(
            "SELECT rowid AS row, order_id FROM order_tracker"
            " ORDER BY rowid DESC LIMIT 1"
        )
        if last is not None:
            self._last = (last["row"], last["order_id"])
        ended = await self._records(
            """WHERE status IN (?, ?) AND recorded_filled_qty < ordered_qty
                  AND terminal_at >= ?""",
            (*sorted(LATE_FILL_WATCH_STATUSES), _utc_text(_LATE_FILL_WINDOW)),
        )
        self._unlooked = {record.order_id: record for record in ended}
        logger.info("OrderTracker 초기화 완료 (open 캐시 %d건)", len(self._open_cache))

    async def _records(
        self, tail: str, params: tuple[Any, ...], *, inside: bool = False
    ) -> list[OrderTrackerRecord]:
        """추적 기록의 조회. 번호를 모르는지도 읽는다. ``inside`` 면 트랜잭션 안이다."""
        rows = await self._rows(tail, params, inside=inside)
        return [OrderTrackerRecord.from_row(row) for row in rows]

    async def _rows(
        self, tail: str, params: tuple[Any, ...], *, columns: str = "", inside: bool
    ) -> list[dict[str, Any]]:
        """추적 기록의 행. ``columns`` 는 이은 표에서 더 읽을 열이다."""
        sql = f"""SELECT t.*{columns}, EXISTS (
                      SELECT 1 FROM order_broker_numbers n
                       WHERE n.order_id = t.order_id AND n.broker_order_id IS NULL
                  ) AS number_unknown FROM order_tracker t {tail}"""
        if inside:
            return await self._db.execute_fetch_all(sql, params)
        return await self._db.fetch_all(sql, params)

    async def _warm_open_cache(self) -> None:
        """DB 의 non-terminal 주문을 인메모리 open 캐시에 적재."""
        placeholders = ", ".join("?" for _ in OPEN_STATUSES)
        records = await self._records(
            f"WHERE status IN ({placeholders})", tuple(sorted(OPEN_STATUSES))
        )
        self._open_cache.clear()
        for record in records:
            self._open_cache[self._cache_key(record)] = record

    @staticmethod
    def _cache_key(record: OrderTrackerRecord) -> tuple[str, str, str]:
        """캐시 키 = (account_id, bot_id, order_id)."""
        return (record.account_id, record.bot_id, record.order_id)

    def _evict_open_cache(self, order_id: str) -> None:
        """terminal 전이 공통 헬퍼 — order_id 의 캐시 엔트리와 물음의 기억을 제거."""
        for key in [k for k in self._open_cache if k[2] == order_id]:
            del self._open_cache[key]
        self._unknown_since.pop(order_id, None)
        self._old_answers.pop(order_id, None)

    async def open(
        self,
        *,
        order_id: str,
        account_id: str,
        bot_id: str,
        strategy_id: str,
        broker_order_id: str,
        symbol: str,
        side: str,
        order_type: str,
        ordered_qty: float,
        submitted_date: str,
        submitted_at: str | None = None,
        order_price: float | None = None,
        exchange: str | None = None,
        stop_price: float | None = None,
        revived: Submission | None = None,
    ) -> bool:
        """``OrderSubmittedEvent`` 로 추적 주문 seed.

        order_id PK 재제출(중복 이벤트)은 무시한다. 열린 주문이면 쓰기 잠금도 기다리지
        않는다 — 끊긴 제출의 기록을 마치는 길이 정지의 취소를 늦추지 않게 한다.
        같은 ``(account_id, broker_order_id, submitted_date)`` UNIQUE 충돌도
        저장하지 않고, 다른 주문이면 오류 로그와 거짓이다. 제출 기록은 같은 트랜잭션에서
        지우거나 번호를 채워 남긴다. ``revived`` 는 ``revive`` 만 준다.

        **외부 ``Database.transaction()`` 안에서 호출 금지(자체 commit 소유)**.
        """
        validated = require_account_id(account_id, context="order_tracker.open")
        opened = (validated, bot_id, order_id) in self._open_cache
        if opened or self.submissions.unseen(order_id):
            return True

        async def write() -> tuple[int | None, bool]:
            if revived and not await self._readied(revived, broker_order_id):
                return None, False
            inserted = await self._db.execute_fetch_one(
                """INSERT INTO order_tracker
                       (order_id, account_id, bot_id, strategy_id, broker_order_id,
                        symbol, side, order_type, ordered_qty, order_price, exchange,
                        stop_price, recorded_filled_qty, avg_fill_price, status,
                        submitted_at, submitted_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, ?, ?, ?)
                   ON CONFLICT DO NOTHING
                   RETURNING rowid AS row""",
                (
                    order_id,
                    validated,
                    bot_id,
                    strategy_id,
                    broker_order_id,
                    symbol,
                    side,
                    order_type,
                    ordered_qty,
                    order_price,
                    exchange,
                    stop_price,
                    OrderStatus.OPEN,
                    submitted_at,
                    submitted_date,
                ),
            )
            known = inserted is not None or await self._read(order_id) is not None
            if known or revived is None:
                kept = None if known and revived is None else broker_order_id
                await self.submissions.settle(order_id, kept)
            return None if inserted is None else int(inserted["row"]), known

        def mirror(written: tuple[int | None, bool]) -> None:
            row, known = written
            if known:
                self.submissions.tracked(
                    order_id, revived=broker_order_id if revived else ""
                )
            if row is None:
                return
            self._last = max(self._last, (row, order_id))
            record = OrderTrackerRecord(
                order_id=order_id,
                account_id=validated,
                bot_id=bot_id,
                strategy_id=strategy_id,
                broker_order_id=broker_order_id,
                symbol=symbol,
                side=side,
                order_type=order_type,
                ordered_qty=ordered_qty,
                recorded_filled_qty=0.0,
                avg_fill_price=0.0,
                status=OrderStatus.OPEN.value,
                submitted_at=submitted_at,
                submitted_date=submitted_date,
                order_price=order_price,
                exchange=exchange,
                stop_price=stop_price,
                number_unknown=False,
            )
            self._open_cache[self._cache_key(record)] = record
            for mark in self.rests(validated):
                mark.later.add(order_id)

        row, known = await self._saved(write, mirror)
        if not known and revived is None:
            logger.error(
                "다른 주문이 쓰는 번호라 추적 기록을 만들지 못함: order=%s odno=%s",
                order_id,
                broker_order_id,
            )
        logger.debug(
            "주문 추적 seed: %s / odno=%s %s %s qty=%s (account=%s, inserted=%s)",
            order_id,
            broker_order_id,
            side,
            symbol,
            ordered_qty,
            validated,
            row is not None,
        )
        return known

    async def _revivable(self, order: Submission, number: str | None) -> bool:
        """끝나지 않았고, 번호를 다른 주문이 쓰지 않고, 그 봇의 주문을 적어도 되는가."""
        day = order.submitted_date
        return (
            number is not None
            and await self.submissions.revivable(order)
            and await self.order_by_number(order.account_id, number, day) is None
            and await self._may_revive(order.bot_id, order.order_id)
        )

    async def _readied(self, order: Submission, number: str) -> bool:
        """트랜잭션 안에서 다시 보고, 되살릴 주문이면 그 기록의 행이 있게 한다."""
        may = await self._revivable(order, number)
        if may:
            await self.submissions.save(order)
        return may

    async def revive(self, order: Submission, found: str | None = None) -> bool:
        """받은 번호나 내역에서 찾은 번호로 추적에 적는다. 적지 않았으면 거짓이다."""
        number = found or order.broker_order_id
        if not await self._revivable(order, number):
            return False
        sent = {**asdict(order), "broker_order_id": number}
        del sent["absent_at"]
        quantity, price = sent.pop("quantity"), sent.pop("price")
        return await self.open(
            **sent, ordered_qty=quantity, order_price=price, revived=order
        )

    async def open_submitted(self, event: OrderSubmittedEvent) -> None:
        """제출 이벤트로 추적 주문을 seed 한다 — 주문번호가 빠졌으면 건너뛴다."""
        if not event.order_id or not event.broker_order_id:
            logger.warning(
                "OrderSubmittedEvent 추적 seed skip — order_id/broker_order_id 누락:"
                " order_id=%s broker_order_id=%s",
                event.order_id,
                event.broker_order_id,
            )
            return
        moment = _submitted_moment(event)
        await self.open(
            order_id=event.order_id,
            account_id=event.account_id,
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            broker_order_id=event.broker_order_id,
            symbol=event.symbol,
            side=event.side,
            order_type=event.order_type,
            ordered_qty=event.quantity,
            submitted_date=self._submitted_date(moment, event),
            submitted_at=moment.isoformat(),
            order_price=event.price,
            exchange=event.exchange,
            stop_price=event.stop_price,
        )

    async def record_submission(self, event: OrderApprovedEvent) -> bool:
        """승인된 주문을 증권사로 보내기 전에 적는다. 적고 커밋했으면 참이다."""
        now = clock.now(UTC)
        stop = event.stop_price if event.order_type == "stop_limit" else None
        return await self.submissions.record(
            Submission(
                order_id=event.order_id,
                account_id=event.account_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                side=event.side,
                order_type=event.order_type,
                quantity=event.quantity,
                price=event.price,
                stop_price=stop,
                exchange=event.exchange,
                submitted_at=now.isoformat(),
                submitted_date=self._submitted_date(now, event),
            )
        )

    def _submitted_date(
        self,
        moment: datetime,
        event: OrderSubmittedEvent | OrderApprovedEvent | OrderTrackerRecord,
    ) -> str:
        """제출일이나 정정으로 난 번호의 날짜. 하루를 얻지 못하면 UTC의 날짜다."""
        try:
            return business_date(moment, self.day_zone(event.account_id))
        except (AccountNotFoundError, UnreadableTimezoneError):
            logger.error(
                "계좌의 하루를 읽지 못해 주문의 제출일을 UTC의 날짜로 남긴다: "
                "order=%s account=%s",
                event.order_id,
                event.account_id,
                exc_info=True,
            )
            return business_date(moment, UTC)

    async def record_fill(
        self,
        order_id: str,
        new_cumulative: float,
        avg_price: float,
        *,
        price: float | None = None,
        basis: PriceBasis = PriceBasis.FILLED,
    ) -> RecordFillResult:
        """원자 CAS advance. 결과를 반환하고, 단가는 ``priced_fill`` 이 정한다.

        행이 없으면 ``(0, 0, "")``. ``delta = new_cumulative - 이전 recorded``가 0
        이하이거나 CAS(조건부 UPDATE)가 행을 돌려주지 않으면 delta 0, confirmed는
        직전 recorded, new_status는 읽은 상태. 성공하면 confirmed는 ``RETURNING``의
        확정값. 읽은 상태가 종결이면 상태와 ``terminal_at`` 을 유지하고, 반영되면
        경고 로그를 남긴다.
        **반드시 FillApplier 의 ``Database.transaction()`` + Lock 안에서 호출.**
        invariant: 이 메서드는 **인메모리 open 캐시를 절대 건드리지 않는다.**
        """
        row = await self._db.execute_fetch_one(
            """SELECT recorded_filled_qty, avg_fill_price, ordered_qty, status,
                      terminal_at
                 FROM order_tracker WHERE order_id = ?""",
            (order_id,),
        )
        if row is None:
            return RecordFillResult(delta=0.0, confirmed_cumulative=0.0, new_status="")

        prev = float(row["recorded_filled_qty"] or 0.0)
        ordered = float(row["ordered_qty"] or 0.0)
        delta = new_cumulative - prev
        if delta <= 0:
            return RecordFillResult(
                delta=0.0,
                confirmed_cumulative=prev,
                new_status=str(row["status"]),
            )

        unit, average = priced_fill(
            prev,
            float(row["avg_fill_price"] or 0.0),
            new_cumulative,
            avg_price,
            avg_price if price is None else price,
            basis,
        )
        prev_status = str(row["status"])
        now = _utc_text()
        keep_terminal = prev_status in TERMINAL_STATUSES
        terminal_at: str | None
        if keep_terminal:
            new_status = prev_status
            terminal_at = row["terminal_at"]
        elif ordered > 0 and new_cumulative >= ordered:
            new_status = OrderStatus.FILLED.value
            terminal_at = now
        else:
            new_status = OrderStatus.PARTIALLY_FILLED.value
            terminal_at = None
        updated = await self._db.execute_fetch_one(
            """UPDATE order_tracker
                  SET recorded_filled_qty = ?,
                      avg_fill_price = ?,
                      status = ?,
                      last_polled_at = ?,
                      terminal_at = ?
                WHERE order_id = ? AND recorded_filled_qty < ? AND status = ?
            RETURNING recorded_filled_qty""",
            (
                new_cumulative,
                average,
                new_status,
                now,
                terminal_at,
                order_id,
                new_cumulative,
                prev_status,
            ),
        )
        if updated is None:
            return RecordFillResult(
                delta=0.0, confirmed_cumulative=prev, new_status=prev_status
            )
        if keep_terminal:
            logger.warning(
                "종결된 주문에 늦은 체결 반영(상태 유지): order=%s status=%s "
                "delta=%s cumulative=%s",
                order_id,
                prev_status,
                delta,
                new_cumulative,
            )
        confirmed = float(updated["recorded_filled_qty"] or 0.0)
        return RecordFillResult(
            delta=delta,
            confirmed_cumulative=confirmed,
            new_status=new_status,
            price=unit,
        )

    def mirror_fill_to_cache(
        self,
        order_id: str,
        confirmed_cumulative: float,
        new_status: str,
    ) -> None:
        """**post-commit 전용** 체결 캐시 미러 (sync).

        FillApplier 가 ``Database.transaction()`` 블록이 **정상 COMMIT 된 직후**에만
        호출한다(rollback 경로에서는 호출되지 않는다). 캐시의
        ``recorded_filled_qty``/``status`` 를 **CAS 확정값**(``confirmed_cumulative``)
        으로 미러링하고, terminal(``filled``)이면 evict 한다. 전량이면 보류도 지운다.
        """
        held = self._held.get(order_id, {}).values()
        if any(h.record.is_whole(confirmed_cumulative) for h in held):
            self._held.pop(order_id, None)
        if new_status == OrderStatus.FILLED:
            self.submissions.saw({order_id})
        for key, record in list(self._open_cache.items()):
            if key[2] != order_id:
                continue
            if new_status == OrderStatus.FILLED or new_status in TERMINAL_STATUSES:
                self._evict_open_cache(order_id)
                return
            self._open_cache[key] = replace(
                record,
                recorded_filled_qty=confirmed_cumulative,
                status=new_status or record.status,
            )
            return

    def _mirror(self, order_id: str, **changes: Any) -> None:
        """커밋한 값을 캐시의 그 주문에 옮긴다(없으면 하지 않는다)."""
        for key, record in self._open_cache.items():
            if key[2] == order_id:
                self._open_cache[key] = replace(record, **changes)
                return

    def current(self, record: OrderTrackerRecord) -> OrderTrackerRecord:
        """열린 주문의 지금 기록을 기다림 없이 준다(캐시에 없으면 받은 것)."""
        return self._open_cache.get(self._cache_key(record), record)

    def unknown_since(self, order_id: str) -> float:
        """이때 뒤에 묻기 시작한 답만 그 주문의 번호를 정한다(``clock.monotonic``)."""
        return self._unknown_since.get(order_id, float("-inf"))

    async def _read(self, order_id: str) -> OrderTrackerRecord | None:
        """그 주문의 기록. 트랜잭션 안에서 부른다."""
        found = await self._records("WHERE order_id = ?", (order_id,), inside=True)
        return found[0] if found else None

    async def _numbers(self, order_id: str) -> list[NumberRow]:
        """그 주문의 번호의 행. 트랜잭션 안에서 부른다."""
        rows = await self._db.execute_fetch_all(
            "SELECT * FROM order_broker_numbers WHERE order_id = ? ORDER BY seq",
            (order_id,),
        )
        return [NumberRow.from_row(row) for row in rows]

    async def _add_numbers(
        self, record: OrderTrackerRecord, numbers: list[str | None], date: str
    ) -> None:
        """번호의 행을 더한다. 첫 행이면 처음의 번호와 그때까지의 누적을 먼저 적는다."""
        rows = await self._numbers(record.order_id)
        filled = record.recorded_filled_qty
        values: list[tuple[Any, ...]] = []
        if not rows:
            first = (record.broker_order_id, record.submitted_date, record.ordered_qty)
            values.append((*first, filled, filled * record.avg_fill_price))
        values += [(number, date, 0.0, 0.0, 0.0) for number in numbers]
        start = rows[-1].seq + 1 if rows else 0
        for seq, value in enumerate(values, start):
            await self._db.execute(
                """INSERT INTO order_broker_numbers
                       (order_id, seq, account_id, recorded_at, broker_order_id,
                        number_date, row_qty, filled_qty, filled_amount)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (record.order_id, seq, record.account_id, _utc_text(), *value),
            )

    async def begin_modify(self, order_id: str) -> str | None:
        """정정을 보내기 전에 번호를 모르는 행을 적고, 보낼 번호를 준다.

        ``open`` 이 아니거나 이미 번호를 모르면 적지 않고 ``None`` 이다. 적었으면
        ``end_modify`` 를 부를 때까지 그 정정을 보내는 중으로 센다.
        """

        async def write() -> str | None:
            record = await self._read(order_id)
            if (
                record is None
                or record.status != OrderStatus.OPEN
                or record.number_unknown
            ):
                return None
            await self._add_numbers(
                record, [None], self._submitted_date(clock.now(UTC), record)
            )
            return record.broker_order_id

        def mirror(number: str | None) -> None:
            if number is not None:
                self._modifying.add(order_id)
                self._now_unknown(order_id)

        return await self._saved(write, mirror)

    async def _saved[T](
        self, write: Callable[[], Coroutine[Any, Any, T]], mirror: Callable[[T], None]
    ) -> T:
        """번호를 적는 트랜잭션과 메모리에 옮기기를 한 덩어리로 끝까지 돌린다."""

        async def whole() -> T:
            async with self._db.transaction():
                written = await write()
            mirror(written)
            return written

        return await run_to_end(whole())

    def end_modify(self, order_id: str) -> None:
        """그 정정을 보내기를 마쳤다. 이 뒤에 물은 답부터 번호를 정한다."""
        self._modifying.discard(order_id)
        if order_id in self._unknown_since:
            self._unknown_since[order_id] = clock.monotonic()

    def _now_unknown(self, order_id: str) -> None:
        """번호를 모르게 된 것을 메모리에 적는다(열린 주문이 아니면 적지 않는다)."""
        if any(key[2] == order_id for key in self._open_cache):
            self._unknown_since[order_id] = clock.monotonic()
            self._old_answers.pop(order_id, None)
            self._mirror(order_id, number_unknown=True)

    async def finish_modify(self, order_id: str, number: str) -> bool:
        """모르던 번호를 채워 살아 있는 번호로 삼는다. 적지 못하면 거짓이다."""
        return await self._saved(
            lambda: self._settle_number(order_id, number),
            lambda settled: self._mirror_number(order_id, number, settled),
        )

    async def _settle_number(self, order_id: str, number: str) -> bool:
        """트랜잭션 안에서 그 번호를 살아 있는 번호로 적고 모름의 행을 없앤다."""
        rows = await self._numbers(order_id)
        unknown = next((row.seq for row in rows if row.number is None), None)
        last = max((row.seq for row in rows), default=0)
        record = await self._read(order_id)
        if unknown is None or record is None:
            return False
        date = self._submitted_date(clock.now(UTC), record)
        known = order_number_key(number) in {row.key for row in rows}
        if not known and await self._taken(record, number, date):
            logger.error(
                "다른 주문이 쓰는 번호라 살아 있는 번호로 적지 않음: order=%s odno=%s",
                order_id,
                number,
            )
            return False
        if known:
            await self._db.execute(
                "DELETE FROM order_broker_numbers WHERE order_id = ? AND seq = ?",
                (order_id, unknown),
            )
        else:
            await self._db.execute(
                """UPDATE order_broker_numbers
                      SET broker_order_id = ?, number_date = ?, recorded_at = ?,
                          seq = ?
                    WHERE order_id = ? AND seq = ?""",
                (number, date, _utc_text(), last + 1, order_id, unknown),
            )
        await self._db.execute(
            "UPDATE order_tracker SET broker_order_id = ? WHERE order_id = ?",
            (number, order_id),
        )
        return True

    async def _taken(self, record: OrderTrackerRecord, number: str, date: str) -> bool:
        """그 번호를 그날의 다른 주문이 쓰는지. 트랜잭션 안에서 부른다."""
        found = await self._records(
            f"""{_BY_NUMBER}
                 WHERE m.number_date IN (?3, ?4) AND t.order_id != ?5""",
            (
                record.account_id,
                order_number_key(number),
                date,
                record.submitted_date,
                record.order_id,
            ),
            inside=True,
        )
        return bool(found)

    def _mirror_number(self, order_id: str, number: str, settled: bool) -> None:
        """커밋한 살아 있는 번호를 메모리에 옮긴다."""
        if settled:
            self._old_answers.pop(order_id, None)
            self._mirror(order_id, broker_order_id=number, number_unknown=False)

    async def drop_modify(self, order_id: str) -> None:
        """나가지 않은 정정의 모름의 행을 지운다. 처음의 번호만 남으면 그것도 지운다.

        그 사이에 원주문번호로 붙은 번호가 있으면 살아 있는 번호를 모르므로 둔다.
        """

        async def write() -> bool:
            rows = await self._numbers(order_id)
            if not rows or rows[-1].number is not None:
                return False
            await self._db.execute(
                "DELETE FROM order_broker_numbers WHERE order_id = ? AND seq >= ?",
                (order_id, rows[-1].seq if len(rows) > 2 else 0),
            )
            return True

        def mirror(dropped: bool) -> None:
            if dropped:
                self._mirror(order_id, number_unknown=False)

        await self._saved(write, mirror)

    async def settle_numbers(
        self, account_id: str, answer: LivingAnswer, *, polled: bool
    ) -> dict[str, str]:
        """증권사의 살아 있는 주문으로 그 계좌의 모르는 번호를 정한다(spec 18 §6.5).

        옛 번호의 답은 폴이 이어서 두 번 같은 답을 받을 때만 적는다. 주문마다 이 답이
        살아 있다고 한 번호를 돌려준다(적지 않은 옛 번호도).
        """
        alive: dict[str, str] = {}
        for record in await self.get_open_orders(account_id):
            if record.number_unknown and not self.is_past_day(record):
                number = await self._settle_by(record, answer, polled=polled)
                if number is not None:
                    alive[record.order_id] = number
        return alive

    async def _settle_by(
        self, record: OrderTrackerRecord, answer: LivingAnswer, *, polled: bool
    ) -> str | None:
        """그 답으로 주문 하나의 번호를 정하고, 살아 있다고 한 번호를 준다."""
        order_id = record.order_id

        def mirror(judged: _Judged) -> None:
            if judged.used and polled:
                self._old_answers.pop(order_id, None)
                if judged.old and not judged.settled and judged.number is not None:
                    self._old_answers[order_id] = judged.number
            if judged.number is not None:
                self._mirror_number(order_id, judged.number, judged.settled)

        judged = await self._saved(
            lambda: self._judged(record, answer, polled=polled), mirror
        )
        return judged.number

    async def _judged(
        self, record: OrderTrackerRecord, answer: LivingAnswer, *, polled: bool
    ) -> _Judged:
        """트랜잭션 안에서 답을 그 주문에 대고, 정했으면 적는다."""
        order_id = record.order_id
        if (
            order_id in self._modifying
            or answer.asked_at < self.unknown_since(order_id)
            or (answer.orders is None and not polled)
        ):
            return _Judged(used=False)
        rows = await self._numbers(order_id)
        seqs = {row.key: row.seq for row in rows if row.key is not None}
        number = living_number(answer.orders or [], seqs.keys())
        now = await self._read(order_id) or record
        living = seqs.get(order_number_key(now.broker_order_id), 0)
        if number is None:
            return _Judged()
        old = seqs.get(order_number_key(number), living + 1) <= living
        if old and not (polled and self._old_answers.get(order_id) == number):
            return _Judged(number, old=True)
        return _Judged(number, await self._settle_number(order_id, number), old)

    async def adopt_numbers(
        self, record: OrderTrackerRecord, numbers: list[str], date: str
    ) -> bool | None:
        """원주문번호로 이은 번호들을 그 주문에 붙이고 살아 있는 번호를 모름으로 둔다.

        **FillApplier 의 트랜잭션 안에서만 호출.** 다른 주문이 쓰는 번호가 있으면
        ``None``, 그 사이에 모두 적혀 더할 것이 없으면 거짓이다. 참이면 커밋 뒤에
        ``mirror_adopted`` 를 부른다.
        """
        for number in numbers:
            if await self._taken(record, number, date):
                return None
        rows = await self._numbers(record.order_id)
        known = {row.key for row in rows}
        added: list[str | None] = [
            n for n in numbers if order_number_key(n) not in known
        ]
        if not added:
            return False
        await self._add_numbers(
            record, added if None in known else [*added, None], date
        )
        return True

    def mirror_adopted(self, order_id: str) -> None:
        """**post-commit 전용** 번호를 붙인 주문의 번호를 모름으로 옮긴다."""
        self._now_unknown(order_id)

    async def record_number_fill(
        self,
        order_id: str,
        number: str,
        *,
        filled_qty: float,
        price: float,
        basis: PriceBasis,
        row_qty: float,
        ordered_qty: float,
    ) -> FoldedFills | None:
        """그 번호의 누적을 적고 주문의 누적을 준다. 정정하지 않은 주문이면 ``None``.

        **FillApplier 의 트랜잭션 안에서만 호출.** 번호마다의 누적은 줄지 않는다.
        주문가로 메운 관측이면 늘어난 몫에만 그 가격을 곱해 더한다.
        """
        await self._db.execute(
            """UPDATE order_broker_numbers
                  SET row_qty = MAX(row_qty, ?1),
                      filled_amount = CASE
                          WHEN filled_qty >= ?2 THEN filled_amount
                          WHEN ?6 THEN filled_amount + (?2 - filled_qty) * ?3
                          ELSE ?2 * ?3 END,
                      filled_qty = MAX(filled_qty, ?2)
                WHERE order_id = ?4 AND LTRIM(TRIM(broker_order_id), '0') = ?5""",
            (
                row_qty,
                filled_qty,
                price,
                order_id,
                order_number_key(number),
                basis is PriceBasis.ORDERED,
            ),
        )
        rows = await self._numbers(order_id)
        return fold_fills(rows, ordered_qty) if rows else None

    async def mark_terminal(self, order_id: str, status: str) -> None:
        """주문을 종료 상태로 표기 (취소/거부/실패/만료).

        이미 종결된 주문은 덮어쓰지 않는다 (첫 종결이 우선).

        DB write 후 ``_evict_open_cache`` 로 캐시에서 제거(terminal 은 open
        이 아니므로). **외부 ``Database.transaction()`` 안에서 호출 금지(자체 commit
        소유)**. 이미 종결됐던 주문은 캐시에 없으므로 evict 가 no-op 이고,
        non-terminal 이었던 주문만 제거된다.
        """
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"비-terminal status: {status!r}")
        await self._db.execute(
            """UPDATE order_tracker
                  SET status = ?, terminal_at = ?
                WHERE order_id = ? AND status IN (?, ?)""",
            (
                status,
                _utc_text(),
                order_id,
                OrderStatus.OPEN,
                OrderStatus.PARTIALLY_FILLED,
            ),
        )
        self._evict_open_cache(order_id)

    def get_open_orders_for_bot_sync(
        self, account_id: str, bot_id: str
    ) -> list[OrderTrackerRecord]:
        """``(account_id, bot_id)`` 의 non-terminal 주문 sync 조회.

        LIVE ``ctx.get_open_orders()`` 의 백엔드. 이벤트 루프 스레드 위 await 된
        코루틴 내부에서 전략이 sync 호출하므로 **DB I/O 없이 인메모리 캐시만** 읽는다.
        캐시는 OPEN_STATUSES(open/partially_filled) 만 보관하므로 terminal 은
        자연히 제외된다. ``(account_id, bot_id)`` 스코프로 필터해 단일계좌 다중봇에서
        타-봇 주문 누출을 막는다. cold-cache 시 빈 결과(best-effort) — known-limitation.
        """
        validated = require_account_id(
            account_id, context="order_tracker.get_open_orders_for_bot_sync"
        )
        records = [
            record
            for (acct, bid, _oid), record in self._open_cache.items()
            if acct == validated and bid == bot_id
        ]
        records.sort(key=lambda r: (r.submitted_at or "", r.order_id))
        return records

    async def get_open_orders(self, account_id: str) -> list[OrderTrackerRecord]:
        """계좌의 non-terminal(open/partially_filled) 주문."""
        validated = require_account_id(
            account_id, context="order_tracker.get_open_orders"
        )
        placeholders = ", ".join("?" for _ in OPEN_STATUSES)
        return await self._records(
            f"WHERE account_id = ? AND status IN ({placeholders})"
            " ORDER BY submitted_at",
            (validated, *sorted(OPEN_STATUSES)),
        )

    async def get_open_orders_for(
        self,
        account_id: str,
        bot_id: str,
        symbol: str,
        side: str,
        *,
        without_past_buys: bool = False,
    ) -> list[OrderTrackerRecord]:
        """``(account_id, bot_id, symbol, side)`` 의 non-terminal 주문.

        PositionReconciler 의 self-submitted fill 분류(reconciler self-check)에
        쓰인다. ``open``/``partially_filled`` 인 주문만 반환하므로, FillApplier 가
        아직 기록 못 한(``recorded_filled_qty < ordered_qty``) ante 주문이 정확히
        이 범위에 든다. terminal(filled/expired/cancelled/...) 주문은 제외되어,
        주문 해소 후 잔여 broker 초과분이 외부 거래로 재검출되게 한다(R2-1 bounded
        known-limitation). 상세: ``docs/specs/trade/03-07-position-reconciler.md``.
        ``without_past_buys`` 면 끊긴 목록으로 만료가 쉬는 동안 지난 날의 매수를 뺀다.
        """
        validated = require_account_id(
            account_id, context="order_tracker.get_open_orders_for"
        )
        placeholders = ", ".join("?" for _ in OPEN_STATUSES)
        found = await self._records(
            f"""WHERE account_id = ? AND bot_id = ? AND symbol = ? AND side = ?
                   AND status IN ({placeholders})
                 ORDER BY submitted_at""",
            (validated, bot_id, symbol, side, *sorted(OPEN_STATUSES)),
        )
        if side != "buy" or not without_past_buys or validated not in self._list_cut:
            return found
        return [order for order in found if not self.is_past_day(order)]

    def asking_history(self, account_id: str, since: str) -> None:
        """``since`` 부터의 이력을 묻는다. 모두 반영할 때까지 온전하지 않은 것이다."""
        self._history_since[account_id] = since
        self._history_whole.discard(account_id)
        self._unread.add(account_id)

    def history_applied(self, account_id: str, apart: Collection[str] = ()) -> None:
        """끝까지 온 이력의 체결을 모두 반영했다(물을 주문이 없는 폴도 같다).

        ``apart`` 는 따로 묻는 날이다. 그 날에 닿는 주문번호 없는 체결의 기억은 남긴다.
        """
        self._history_whole.add(account_id)
        self._history_seen.add(account_id)
        self.others_applied(account_id)
        seen = self._nameless.get(account_id, {})
        self._nameless[account_id] = {
            day: frozenset().union(*(s for since, s in seen.items() if since <= day))
            for day in apart
        }

    def others_applied(self, account_id: str) -> None:
        """번호 없는 체결만 빼고 반영했다. 그 종목은 ``NAMELESS`` 가 쉬게 한다."""
        self._unread.discard(account_id)

    def list_cut(self, account_id: str, error: IncompleteListError | None) -> None:
        """폴이 끊긴 목록을 받아 만료가 쉰다. 연속 키가 깨진 응답은 세지 않는다."""
        if error is None:
            return
        if not error.cursor_broken:
            self._list_cut.add(account_id)

    def saw_nameless(self, account_id: str, day: str, symbols: frozenset[str]) -> None:
        """``day`` 부터 물은 이력에 있던 주문번호 없는 체결의 종목을 적는다."""
        days = self._nameless.setdefault(account_id, {})
        days[day] = days.get(day, frozenset()) | symbols

    def drop_nameless(self, account_id: str, day: str) -> None:
        """따로 물은 그 날의 온전한 이력을 반영했다."""
        self._nameless.get(account_id, {}).pop(day, None)

    def expiry_done(self, account_id: str, began: float, interval: float) -> None:
        """만료까지 마친 읽은 폴의 시작과, 그 기한을 재는 주기(``clock.overdue``)."""
        self._list_cut.discard(account_id)
        self._read_at[account_id] = (began, interval)

    async def sell_may_fill(self, account_id: str, bot_id: str, symbol: str) -> bool:
        """그 봇의 그 종목에 더 체결될 수 있는 매도가 있는지. 온전한 이력 뒤면 없다."""
        if account_id in self._history_whole:
            return False
        found = await self._may_fill(account_id, symbol)
        return any(o.bot_id == bot_id and o.side == "sell" for o in found)

    async def _may_fill(self, account_id: str, symbol: str) -> list[OrderTrackerRecord]:
        """마지막 이력의 시작일부터의 주문 가운데 다 체결되지 않은 것(끝난 것도)."""
        found = await self._records(
            """WHERE account_id = ?1 AND recorded_filled_qty < ordered_qty
                   AND (submitted_date >= ?2 OR EXISTS (
                        SELECT 1 FROM order_broker_numbers m
                         WHERE m.order_id = t.order_id AND m.number_date >= ?2))""",
            (account_id, self._history_since.get(account_id, "")),
        )
        return [o for o in found if sent_symbol(o.symbol) == sent_symbol(symbol)]

    def known_doubt(self, account_id: str, symbol: str) -> FillDoubt | None:
        """``fill_doubt`` 의 까닭 가운데 메모리만 읽고 기다림 없이 답하는 것."""
        return next((d.kind for d in self._doubts_on(account_id, symbol)), None)

    def _doubts_on(self, account_id: str, symbol: str) -> list[Doubt]:
        """그 종목을 대사가 쉬게 하는 까닭 가운데 메모리에 있는 것 모두."""
        asked = {"", sent_symbol(symbol.strip()).upper()}
        return [
            doubt
            for doubt in self.doubts(account_id, Stage)
            if asked & {sent_symbol(name.strip()).upper() for name in doubt.symbols}
        ]

    async def fill_doubt(self, account_id: str, symbol: str) -> FillDoubt | None:
        """그 계좌의 그 종목의 체결을 다 반영했다고 말할 수 없는 까닭(trade/03-07)."""
        if (known := self.known_doubt(account_id, symbol)) is not None:
            return known
        asked = self._history_since.keys() - self._history_seen
        if account_id not in asked | self._unread:
            return None
        try:
            if not await self._may_fill(account_id, symbol):
                return None
        except Exception:
            logger.exception("추적기를 읽지 못해 대사가 쉼: %s %s", account_id, symbol)
        return FillDoubt.UNSEEN if account_id in asked else FillDoubt.UNREAD

    def may_rest(self, account_id: str) -> bool:
        """대사가 쉴 까닭이 계좌에 있는지. 어느 종목인지는 ``fill_doubt`` 가 답한다."""
        unread = self._history_since.keys() - self._history_seen | self._unread
        return account_id in unread or bool(self.doubts(account_id, Stage))

    def rest(
        self,
        account_id: str,
        bot_id: str,
        symbol: str,
        reason: str,
        held: Provisional | None = None,
        nth: float = inf,
    ) -> None:
        """대사가 그 종목을 미뤘다. 다시 판정할 때까지 매수의 관문이 열리지 않는다.

        보유를 물은 뒤 체결이 들었으면 ``held`` 대신 앞의 잠정 보유를 잇는다.
        """
        found = [d.record for d in self._doubts_on(account_id, symbol)]
        orders = frozenset(
            r.order_id for r in found if r is not None and not isinstance(r, Rested)
        )
        named = bool(found) and None not in found and account_id not in self._unread
        made = Rested(bot_id, symbol, reason, orders, named)
        before = self.rested(account_id, bot_id, symbol)
        fresh = self.renew(account_id, made, held, nth)
        if before and before.held and (held is before.held or not fresh):
            made = replace(before, reason=reason)
        self._rested.setdefault(account_id, {})[symbol] = made

    def rested(self, account_id: str, bot_id: str, symbol: str) -> Rested | None:
        """그 봇의 그 종목(장부의 표기)의 표지."""
        mark = self._rested.get(account_id, {}).get(symbol)
        return mark if mark is not None and mark.bot_id == bot_id else None

    def renew(
        self, account_id: str, mark: Rested, held: Provisional | None, nth: float
    ) -> bool:
        """잠정 보유를 새로 적는다. ``nth`` 에 물은 뒤 체결이 들었으면 거짓이다."""
        if self._filled.get((account_id, sent_symbol(mark.symbol)), 0) > nth:
            return False
        mark.held = held
        return True

    def mirror_rested(self, trade: TradeRecord) -> None:
        """**post-commit 전용** 장부에 든 체결을 잠정 보유로 옮긴다."""
        account_id, symbol = trade.account_id, trade.symbol
        self._nth += 1
        self._filled[account_id, sent_symbol(symbol)] = self._nth
        mark = self.rested(account_id, trade.bot_id, symbol)
        if mark is not None and mark.held is not None:
            caused = mark.caused_by(str(trade.order_id))
            mark.held.move(trade.side, trade.quantity, trade.price, caused=caused)

    def asks(self, account_id: str) -> Began:
        """이제 대사가 증권사에 보유를 묻는다."""
        return Began(self.rests(account_id), self._nth)

    def rests(self, account_id: str) -> list[Rested]:
        """그 계좌의 대사가 미룬 종목."""
        return [*self._rested.get(account_id, {}).values()]

    def rejudged(
        self, account_id: str, began: Collection[Rested], stay: set[str]
    ) -> None:
        """대사의 한 회가 끝났다. ``stay`` 의 종목과 보유를 물은 뒤에 선 것은 남긴다."""
        marks = self._rested.get(account_id, {})
        for mark in began:
            if marks.get(mark.symbol) is mark and sent_symbol(mark.symbol) not in stay:
                del marks[mark.symbol]

    def only_rested(self, account_id: str) -> float | None:
        """까닭이 모두 끝나 미룬 종목만 남았으면 마지막 읽은 폴의 시작. 아니면 없다."""
        kinds = {doubt.kind for doubt in self.doubts(account_id, Stage)}
        if account_id in self._unread or kinds != {FillDoubt.RESTED}:
            return None
        return self._read_at.get(account_id, (None,))[0]

    def doubts(
        self, account_id: str, stages: Collection[Stage] = (Stage.UNKNOWN,)
    ) -> list[Doubt]:
        """그 계좌에 지금 있는 까닭 모두. 메모리만 읽어 기다림이 없다.

        ``UNSEEN`` 은 끝난 주문이면 묻기 전부터 서고, 읽은 폴의 앞이면 주문을 가리지
        않는다(어느 주문에 체결이 더 올지는 DB만 안다). ``UNREAD`` 는 그 기한의 뒤다.
        ``stages`` 는 ``UNANSWERED`` 에 드는 때다.
        """
        held = [(h.record, h.unfit) for h in self.held_fills(account_id)]
        found = [Doubt(FillDoubt.HELD, r, unfit, (r.symbol,)) for r, unfit in held]
        found += [Doubt(FillDoubt.UNSEEN, r) for r in self.unlooked(account_id)]
        seen = self._nameless.get(account_id, {}).values()
        named = frozenset().union(self.submissions.nameless(account_id), *seen)
        if named:
            found.append(Doubt(FillDoubt.NAMELESS, symbols=named))
        read = self._read_at.get(account_id)
        if read is None and account_id in self._history_since:
            found.append(Doubt(FillDoubt.UNSEEN))
        for order in self.submissions.unanswered(account_id, stages):
            found.append(Doubt(FillDoubt.UNANSWERED, order, symbols=(order.symbol,)))
        if read is not None and clock.overdue(*read):
            found.append(Doubt(FillDoubt.UNREAD))
        return found + [Doubt(FillDoubt.RESTED, r) for r in self.rests(account_id)]

    async def orders_by_number(
        self, account_id: str, number: str
    ) -> list[NumberedOrder]:
        """그 번호(정정으로 난 것도)를 쓴 주문들. 번호의 날짜가 늦은 것부터다."""
        validated = require_account_id(
            account_id, context="order_tracker.orders_by_number"
        )
        rows = await self._rows(
            f"{_BY_NUMBER} ORDER BY m.number_date DESC, t.rowid",
            (validated, order_number_key(number)),
            columns=", m.number_date, m.revised, m.counted, m.amount",
            inside=False,
        )
        return [
            NumberedOrder(
                OrderTrackerRecord.from_row(row),
                str(row["number_date"]),
                bool(row["revised"]),
                float(row["counted"]),
                float(row["amount"]),
            )
            for row in rows
        ]

    async def order_by_number(
        self, account_id: str, number: str, date: str
    ) -> NumberedOrder | None:
        """번호와 날짜가 같은 주문. 상태를 가리지 않는다(spec 18 §4.1)."""
        found = await self.orders_by_number(account_id, number)
        return next((order for order in found if order.date == date), None)

    async def numbers_on(self, account_id: str, day: str) -> dict[str, str]:
        """그 날짜의 번호(견주는 꼴)마다 그 주문의 종목과 방향과 수량을 이은 글."""
        rows = await self._db.fetch_all(
            """SELECT broker_order_id, symbol || side || CAST(ordered_qty AS INT) AS of
                 FROM order_tracker o
                WHERE account_id = ?1 AND submitted_date = ?2 AND NOT EXISTS (
                    SELECT 1 FROM order_broker_numbers n WHERE n.order_id = o.order_id)
               UNION SELECT n.broker_order_id,
                      symbol || side || CAST(ordered_qty AS INT)
                 FROM order_broker_numbers n JOIN order_tracker USING (order_id)
                WHERE n.account_id = ?1 AND number_date = ?2
                  AND n.broker_order_id IS NOT NULL""",
            (account_id, day),
        )
        return {order_number_key(row["broker_order_id"]): row["of"] for row in rows}

    async def sent_on(self, account_id: str, day: str) -> list[OrderTrackerRecord]:
        """그 날에 내거나 정정한 추적된 주문. 상태를 가리지 않는다."""
        return await self._records(
            """WHERE account_id = ?1 AND (submitted_date = ?2 OR order_id IN (
                      SELECT m.order_id FROM order_broker_numbers m
                       WHERE m.number_date = ?2))""",
            (account_id, day),
        )

    async def lookup_order_id(
        self, account_id: str, broker_order_id: str, submitted_date: str
    ) -> str | None:
        """번호와 날짜로 찾은 주문의 내부 ID. 없으면 ``None`` 이다."""
        found = await self.order_by_number(account_id, broker_order_id, submitted_date)
        return found.record.order_id if found else None

    async def get_late_fill_watch(
        self, account_id: str, terminal_since: str
    ) -> list[OrderTrackerRecord]:
        """늦은 체결 감시 대상(spec 18 §6.3).

        ``cancelled``·``expired`` 이면서 ``recorded_filled_qty < ordered_qty`` 이고
        ``terminal_at >= terminal_since`` (UTC ``YYYY-MM-DD HH:MM:SS``)인 행이다.
        """
        validated = require_account_id(
            account_id, context="order_tracker.get_late_fill_watch"
        )
        return await self._records(
            """WHERE account_id = ? AND status IN (?, ?)
                   AND recorded_filled_qty < ordered_qty
                   AND terminal_at >= ?
                 ORDER BY submitted_date""",
            (validated, *sorted(LATE_FILL_WATCH_STATUSES), terminal_since),
        )

    async def get(self, order_id: str) -> OrderTrackerRecord | None:
        """order_id 로 추적 주문 단건 조회 (이벤트 정체성 복원용)."""
        found = await self._records("WHERE order_id = ?", (order_id,))
        return found[0] if found else None

    async def find_by_broker_order(
        self, account_id: str, broker_order_id: str, submitted_date: str
    ) -> OrderTrackerRecord | None:
        """번호와 날짜로 찾은 추적 기록. 없으면 ``None`` 이다."""
        found = await self.order_by_number(account_id, broker_order_id, submitted_date)
        return found.record if found else None

    async def open_through(
        self, account_id: str, bot_id: str, last: str, sent: Collection[str] = ()
    ) -> frozenset[str]:
        """``last`` 까지 적힌 그 봇의 열린 주문과 ``sent`` 의 ID. 적힌 차례로 견준다.

        그 뒤에 적힌 그 봇의 다른 주문(끝난 것도)이 있으면 없다. ``last`` 를 모르면
        모두 그 뒤에 적힌 것이다. ``sent`` 는 뒤에 적혔거나 아직 적히지 않아도 센다.
        """
        rows = await self._db.fetch_all(
            """SELECT order_id, status, rowid <=
                      (SELECT rowid FROM order_tracker WHERE order_id = ?) AS through
                 FROM order_tracker WHERE account_id = ? AND bot_id = ?""",
            (last, account_id, bot_id),
        )
        if not all(row["through"] or row["order_id"] in sent for row in rows):
            return frozenset()
        opened = {r["order_id"] for r in rows if r["status"] in OPEN_STATUSES}
        return frozenset(opened.union(sent))

    async def awaiting_settlement(self) -> frozenset[str]:
        """체결 이벤트의 발행이 끝나지 않았거나 체결의 통보가 보류된 주문.

        기동한 뒤 아직 이력을 보지 못한 끝난 주문도 든다(보류는 메모리에 있다).
        """
        unsure = self._held.keys() | self._unlooked.keys()
        if self._outbox is None:
            return frozenset(unsure)
        return frozenset(await self._outbox.unpublished_order_ids()) | unsure

    async def awaiting_fills(self, order_id: str) -> list[OrderFilledEvent]:
        """그 주문의 발행이 끝나지 않은 체결. 보류된 주문이면 ``HeldFillError`` 다."""
        fills: list[OrderFilledEvent] = []
        if self._outbox is not None:
            fills = await self._outbox.unpublished_fills(order_id)
        if order_id in self._held or order_id in self._unlooked:
            raise HeldFillError(order_id, fills)
        return fills

    def may_live(self, account_id: str, order_id: str) -> bool:
        """보내는 중이거나 접수 여부를 모르는 주문인지. 기다림이 없다."""
        found = self.submissions.unanswered(account_id, Stage)
        return any(order.order_id == order_id for order in found)

    def held_fills(
        self, account_id: str, bot_id: str | None = None, symbol: str | None = None
    ) -> list[HeldFill]:
        """그 계좌의(봇과 종목을 주면 그것의) 보류. 메모리만 읽는다."""
        return [
            held
            for numbers in self._held.values()
            for held in numbers.values()
            if held.record.account_id == account_id
            and bot_id in (None, held.record.bot_id)
            and symbol in (None, held.record.symbol)
        ]

    def hold_fill(self, record: OrderTrackerRecord, unfit: UnfitFill) -> None:
        """그 번호의 통보를 보류한다. 체결이 있다고 본 것은 다시 걸어도 남는다."""
        numbers = self._held.setdefault(record.order_id, {})
        before = numbers.get(unfit.key)
        if before is not None and before.unfit.filled:
            unfit = replace(unfit, filled=True)
        numbers[unfit.key] = HeldFill(record, unfit)

    def release_fill(self, order_id: str, key: str) -> None:
        """그 번호의 보류를 푼다."""
        numbers = self._held.get(order_id, {})
        numbers.pop(key, None)
        if not numbers:
            self._held.pop(order_id, None)

    def unlooked(self, account_id: str) -> list[OrderTrackerRecord]:
        """기동한 뒤 아직 이력을 보지 못한 끝난 주문."""
        return [r for r in self._unlooked.values() if r.account_id == account_id]

    def looked(self, account_id: str, stuck: dict[str, str]) -> None:
        """이력의 행을 모두 본 폴이 끝났다. 끝난 주문의 보류를 이제 안다.

        ``stuck`` 은 지난 날의 것인데 열려 있어 봇의 삭제가 보류하고 닫을 주문의
        ID와 까닭이다.
        """
        for record in self.unlooked(account_id):
            del self._unlooked[record.order_id]
        self._stuck[account_id] = stuck

    def closable(self, records: list[OrderTrackerRecord]) -> set[str]:
        """봇의 삭제를 막지 않는 지난 날의 주문. 보류되지 않은 것은 여기서 보류한다."""
        for record in records:
            stuck = self._stuck.get(record.account_id, {})
            if record.is_open and (reason := stuck.get(record.order_id)) is not None:
                unfit = UnfitFill("", record.submitted_date, reason, filled=False)
                self.hold_fill(record, unfit)
        return {
            r.order_id
            for r in records
            if r.order_id in self._held and self.is_past_day(r)
        }

    async def is_refunded(self, bot_id: str) -> bool:
        """삭제가 예산을 환수한 봇인지. 그런 봇의 주문에는 보류를 걸지 않는다."""
        return await self._refunded(bot_id)

    async def close_held(
        self, account_id: str, bot_id: str, unseen: Collection[str] = ()
    ) -> None:
        """환수한 봇의 보류된 주문과 행을 못 봤던 주문을 만료로 닫고 보류를 지운다."""

        async def whole() -> None:
            for held in self.held_fills(account_id, bot_id):
                await self.mark_terminal(held.record.order_id, OrderStatus.EXPIRED)
                self._held.pop(held.record.order_id, None)
            for order_id in unseen:
                await self.mark_terminal(order_id, OrderStatus.EXPIRED)

        await run_to_end(whole())

    async def buys_awaiting_settlement(self, account_id: str, bot_id: str) -> list[str]:
        """그 봇의 매수 가운데 발행이 끝나지 않은 체결이 있는 주문(종결 포함)."""
        awaiting = await self.awaiting_settlement()
        if not awaiting:
            return []
        rows = await self._db.fetch_all(
            """SELECT order_id FROM order_tracker
                 WHERE account_id = ? AND bot_id = ? AND side = 'buy'
                   AND order_id IN (SELECT value FROM json_each(?))
                 ORDER BY order_id""",
            (account_id, bot_id, json.dumps(sorted(awaiting))),
        )
        return [str(row["order_id"]) for row in rows]

    async def expire_stale(
        self, account_id: str, before_date: str, only: Collection[str] | None = None
    ) -> int:
        """``submitted_date < before_date`` 인 열린 주문을 ``expired`` 로 표기한다.

        spec §8: ``open``·``partially_filled`` 가 대상이고 체결분(누적·평단)은 그대로
        둔다. 정산을 기다리는 주문(``awaiting_settlement``)은 빼서, 만료 회수가 그
        체결보다 먼저 돌지 않게 한다. ``only`` 를 주면 그 가운데서만이다. 건수를 준다.
        """
        validated = require_account_id(account_id, context="order_tracker.expire_stale")
        async with self._db.transaction():
            held = await self.awaiting_settlement()
            expired = await self._db.execute_fetch_all(
                """UPDATE order_tracker
                   SET status = ?, terminal_at = ?
                 WHERE account_id = ? AND submitted_date < ?
                   AND status IN (?, ?)
                   AND order_id NOT IN (SELECT value FROM json_each(?))
                   AND (? OR order_id IN (SELECT value FROM json_each(?)))
            RETURNING order_id""",
                (
                    OrderStatus.EXPIRED,
                    _utc_text(),
                    validated,
                    before_date,
                    OrderStatus.OPEN,
                    OrderStatus.PARTIALLY_FILLED,
                    json.dumps(sorted(held)),
                    only is None,
                    json.dumps([*(only or ())]),
                ),
            )
        count = len(expired)
        if count:
            for row in expired:
                self._evict_open_cache(row["order_id"])
            logger.info(
                "OrderTracker EOD 만료: account=%s, %d건 (before=%s)",
                validated,
                count,
                before_date,
            )
        return count
