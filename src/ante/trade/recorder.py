"""TradeRecorder — 이벤트 기반 거래 자동 기록."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, tzinfo
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ante.account.errors import InvalidAccountIdError
from ante.account.presets import Market, account_market
from ante.account.scoping import require_account_id
from ante.account.timezone import StoredDayZones, day_zone
from ante.core import clock
from ante.core.money import money
from ante.core.time import day_first, day_last
from ante.eventbus.fill_dedup_guard import FillDedupGuard
from ante.trade.market import market_or_default
from ante.trade.models import TradeRecord, TradeStatus, TradeType

if TYPE_CHECKING:
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.instrument.service import InstrumentService
    from ante.trade.position import PositionHistory

logger = logging.getLogger(__name__)


def _stored_form(value: datetime) -> str:
    """aware 경계는 저장값처럼 UTC isoformat으로, naive는 그대로 isoformat."""
    if value.tzinfo is None:
        return value.isoformat()
    return value.astimezone(UTC).isoformat()


def _day_edges(
    from_day: date | None, to_day: date | None, zone: tzinfo
) -> tuple[tuple[str, str], ...]:
    """``zone`` 의 하루로 본 (조건, 저장값과 견줄 글)."""
    edges = []
    if from_day:
        edges.append(("timestamp >= ?", day_first(from_day, zone).isoformat()))
    if to_day:
        edges.append(("timestamp <= ?", day_last(to_day, zone).isoformat()))
    return tuple(edges)


def _day_conditions(
    zones: StoredDayZones | None,
    account_id: str | None,
    from_day: date | None,
    to_day: date | None,
) -> tuple[list[str], list[str]]:
    """날짜의 조건과 인자. 경계가 한국 시각과 다른 계좌는 계좌마다 따로 거른다."""
    if zones is None:
        return [], []
    if account_id in zones.known:
        edges = _day_edges(from_day, to_day, zones.of(account_id))
        return [text for text, _ in edges], [value for _, value in edges]
    common = _day_edges(from_day, to_day, day_zone(None))
    groups: dict[tuple[tuple[str, str], ...], list[str]] = {}
    for known in zones.known if account_id is None else []:
        edges = _day_edges(from_day, to_day, zones.of(known))
        if edges != common:
            groups.setdefault(edges, []).append(known)
    if not groups:
        return [text for text, _ in common], [value for _, value in common]
    apart = [name for names in groups.values() for name in names]
    parts, params = [], []
    for negation, names, edges in (
        ("NOT ", apart, common),
        *(("", names, edges) for edges, names in groups.items()),
    ):
        slots = ", ".join("?" for _ in names)
        texts = " AND ".join(text for text, _ in edges)
        parts.append(f"(account_id {negation}IN ({slots}) AND {texts})")
        params += [*names, *(value for _, value in edges)]
    return [f"({' OR '.join(parts)})"], params


def _warn_missing_accounts(
    zones: StoredDayZones | None, rows: list[dict[str, Any]]
) -> None:
    """날짜로 거른 조회가 돌려줄 행에 계좌의 행이 없는 것이 있으면 알린다."""
    if zones is None:
        return
    for row in rows:
        zones.of(row["account_id"])
    zones.warn_missing()


TRADE_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    trade_id       TEXT PRIMARY KEY,
    bot_id         TEXT NOT NULL,
    strategy_id    TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    side           TEXT NOT NULL,
    quantity       REAL NOT NULL,
    price          REAL NOT NULL,
    status         TEXT NOT NULL,
    order_type     TEXT DEFAULT '',
    reason         TEXT DEFAULT '',
    commission     REAL DEFAULT 0.0,
    timestamp      TEXT,
    order_id       TEXT,
    created_at     TEXT DEFAULT (datetime('now')),
    account_id     TEXT NOT NULL,
    currency       TEXT DEFAULT 'KRW',
    exchange       TEXT DEFAULT 'KRX'
);
CREATE INDEX IF NOT EXISTS idx_trades_account ON trades(account_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_trades_bot ON trades(bot_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades(strategy_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades(symbol, timestamp);
CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
"""


class TradeRecorder:
    """EventBus 이벤트를 구독하여 거래를 자동 기록."""

    def __init__(
        self,
        db: Database,
        position_history: PositionHistory,
        instrument_service: InstrumentService | None = None,
        *,
        market: Callable[[str], Market] = lambda _: account_market(None),
    ) -> None:
        self._db = db
        self._position_history = position_history
        self._instrument_service = instrument_service
        self._market = market
        self._eventbus: EventBus | None = None
        self._fill_dedup_guard = FillDedupGuard()

    async def initialize(self) -> None:
        """스키마 생성."""
        await self._db.execute_script(TRADE_SCHEMA)
        logger.info("TradeRecorder 초기화 완료")

    def subscribe(self, eventbus: EventBus) -> None:
        """이벤트 구독 등록."""
        from ante.eventbus.events import (
            OrderCancelFailedEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderFilledEvent,
            OrderModifyExecutedEvent,
            OrderRejectedEvent,
        )

        self._eventbus = eventbus
        eventbus.subscribe(OrderFilledEvent, self._on_filled, priority=10)
        eventbus.subscribe(OrderRejectedEvent, self._on_rejected, priority=10)
        eventbus.subscribe(OrderFailedEvent, self._on_failed, priority=10)
        eventbus.subscribe(OrderCancelledEvent, self._on_cancelled, priority=10)
        eventbus.subscribe(OrderCancelFailedEvent, self._on_cancel_failed, priority=10)
        eventbus.subscribe(OrderModifyExecutedEvent, self._on_modified, priority=10)

    async def _on_filled(self, event: object) -> None:
        """체결 이벤트 → 체결 알림 발행."""
        from ante.eventbus.events import NotificationEvent, OrderFilledEvent

        if not isinstance(event, OrderFilledEvent):
            return

        if event.fill_dedup_key and self._fill_dedup_guard.seen_or_add(
            event.fill_dedup_key
        ):
            return

        side_label = "매수" if event.side == "buy" else "매도"
        if self._eventbus:
            position = await self._position_history.get_current(
                event.bot_id, event.symbol, account_id=event.account_id
            )
            symbol_label = (
                self._instrument_service.format_label(
                    event.symbol, event.exchange, markdown=True
                )
                if self._instrument_service is not None
                else f"`{event.symbol}`"
            )
            currency = market_or_default(
                self._market, event.account_id, warn=False
            ).currency
            avg_price = money(position["avg_entry_price"], currency)
            base_msg = (
                f"봇 `{event.bot_id}`\n"
                f"종목: {symbol_label}\n"
                f"{side_label} {event.quantity}주 @ {money(event.price, currency)}"
            )
            if event.side == "buy":
                base_msg += f"\n누적 {position['quantity']:.0f}주 · 평단가 {avg_price}"
            else:
                pnl = position["realized_pnl"]
                pnl_sign = "+" if pnl >= 0 else ""
                base_msg += (
                    f"\n잔여 {position['quantity']:.0f}주"
                    f" · 평단가 {avg_price}"
                    f"\n실현 손익 {pnl_sign}{money(pnl, currency)}"
                )
            await self._eventbus.publish(
                NotificationEvent(
                    level="info",
                    title=f"체결 완료 ({side_label})",
                    message=base_msg,
                    category="trade",
                )
            )

    async def _on_rejected(self, event: object) -> None:
        """거부 이벤트 → 거부 기록 저장."""
        from ante.eventbus.events import OrderRejectedEvent

        if not isinstance(event, OrderRejectedEvent):
            return

        record = TradeRecord(
            trade_id=event.event_id,
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            side=event.side,
            quantity=event.quantity,
            price=event.price or 0.0,
            status=TradeStatus.REJECTED,
            order_type=event.order_type,
            reason=event.reason,
            timestamp=event.timestamp,
            order_id=event.order_id,
            account_id=event.account_id,
            exchange=event.exchange,
            currency=market_or_default(self._market, event.account_id).currency,
        )
        await self._save(record)

    async def _on_failed(self, event: object) -> None:
        """실패 이벤트 → 실패 기록 저장."""
        from ante.eventbus.events import OrderFailedEvent

        if not isinstance(event, OrderFailedEvent):
            return

        record = TradeRecord(
            trade_id=event.event_id,
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            side=event.side,
            quantity=event.quantity,
            price=0.0,
            status=TradeStatus.FAILED,
            order_type=event.order_type,
            reason=event.error_message,
            timestamp=event.timestamp,
            order_id=event.order_id,
            account_id=event.account_id,
            exchange=event.exchange,
            currency=market_or_default(self._market, event.account_id).currency,
        )
        await self._save(record)

    async def _on_cancelled(self, event: object) -> None:
        """취소 완료 이벤트 → 취소 기록 저장."""
        from ante.eventbus.events import OrderCancelledEvent

        if not isinstance(event, OrderCancelledEvent):
            return

        record = TradeRecord(
            trade_id=event.event_id,
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            side=event.side,
            quantity=event.quantity,
            price=0.0,
            status=TradeStatus.CANCELLED,
            order_type="",
            reason=event.reason,
            timestamp=event.timestamp,
            order_id=event.order_id,
            account_id=event.account_id,
            exchange=event.exchange,
            currency=market_or_default(self._market, event.account_id).currency,
        )
        await self._save(record)

    async def _on_modified(self, event: object) -> None:
        """정정 완료 이벤트 → 정정 기록 저장 (v1=price-only)."""
        from ante.eventbus.events import OrderModifyExecutedEvent

        if not isinstance(event, OrderModifyExecutedEvent):
            return

        record = TradeRecord(
            trade_id=event.event_id,
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            side=event.side,
            quantity=event.quantity,
            price=event.price or 0.0,
            status=TradeStatus.MODIFIED,
            order_type="",
            reason=event.reason,
            timestamp=event.timestamp,
            order_id=event.order_id,
            account_id=event.account_id,
            exchange=event.exchange,
            currency=market_or_default(self._market, event.account_id).currency,
        )
        await self._save(record)

    async def _on_cancel_failed(self, event: object) -> None:
        """주문 취소 실패 알림 발행(다시 낸 취소의 실패는 알리지 않는다)."""
        from ante.eventbus.events import NotificationEvent, OrderCancelFailedEvent

        if not isinstance(event, OrderCancelFailedEvent) or event.retry:
            return

        if self._eventbus:
            await self._eventbus.publish(
                NotificationEvent(
                    level="error",
                    title="주문 취소 실패",
                    message=(
                        f"봇 `{event.bot_id}` · 주문 `{event.order_id}`\n"
                        f"{event.error_message}"
                    ),
                    category="trade",
                )
            )

    async def _save(self, record: TradeRecord) -> None:
        """거래 기록을 SQLite에 저장."""
        account_id = require_account_id(
            record.account_id, context="trade_recorder._save"
        )
        await self._db.execute(
            """INSERT OR IGNORE INTO trades
               (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
                status, order_type, reason, commission, timestamp, order_id,
                account_id, currency, exchange)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(record.trade_id),
                record.bot_id,
                record.strategy_id,
                record.symbol,
                record.side,
                record.quantity,
                record.price,
                record.status.value,
                record.order_type,
                record.reason,
                record.commission,
                record.timestamp.isoformat() if record.timestamp else None,
                record.order_id,
                account_id,
                record.currency,
                record.exchange,
            ),
        )

    async def save(self, record: TradeRecord) -> None:
        """거래 기록을 그대로 저장. 통화와 거래소도 받은 값을 바꾸지 않는다."""
        await self._save(record)

    async def save_adjustment(
        self,
        bot_id: str,
        symbol: str,
        old_quantity: float,
        new_quantity: float,
        reason: str,
        *,
        account_id: str,
    ) -> None:
        """대사 보정 이력 기록."""
        from ante.account.scoping import require_account_id

        account_id = require_account_id(
            account_id, context="trade_recorder.save_adjustment"
        )
        market = market_or_default(self._market, account_id)
        timestamp = clock.now(UTC).isoformat()
        await self._db.execute(
            """INSERT INTO trades
               (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
                status, order_type, reason, timestamp, account_id,
                currency, exchange)
               VALUES (?, ?, '', ?, ?, ?, 0.0, ?, '', ?, ?, ?, ?, ?)""",
            (
                str(uuid4()),
                bot_id,
                symbol,
                TradeType.ADJUSTMENT.value,
                abs(new_quantity - old_quantity),
                TradeStatus.ADJUSTED.value,
                reason,
                timestamp,
                account_id,
                market.currency,
                market.exchange,
            ),
        )

    async def _zones_of_days(self, *days: date | None) -> StoredDayZones | None:
        """날짜를 하나라도 받았으면 계좌마다의 하루의 시간대를 읽는다."""
        return await StoredDayZones.read(self._db) if any(days) else None

    async def get_trades(
        self,
        account_id: str | None = None,
        bot_id: str | None = None,
        strategy_id: str | None = None,
        symbol: str | None = None,
        status: TradeStatus | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        limit: int = 100,
        offset: int = 0,
        *,
        from_day: date | None = None,
        to_day: date | None = None,
    ) -> list[TradeRecord]:
        """거래 기록 조회.

        from_date·to_date는 양끝 포함이고, 시간대가 있으면 UTC로 바꿔, 없으면
        그대로 저장값과 비교한다. from_day·to_day도 양끝 포함이고, 거래마다 그
        계좌의 하루의 날짜다.
        """
        from ante.account.scoping import INVALID_RUNTIME_ACCOUNT_IDS

        conditions: list[str] = []
        params: list[Any] = []
        validated_account_id: str | None = None
        if account_id is not None:
            validated_account_id = require_account_id(
                account_id, context="trade_recorder.get_trades"
            )

        invalid_ids = sorted(INVALID_RUNTIME_ACCOUNT_IDS)
        invalid_placeholders = ", ".join("?" for _ in invalid_ids)
        conditions.append(
            f"account_id IS NOT NULL AND account_id != '' "
            f"AND account_id NOT IN ({invalid_placeholders})"
        )
        params.extend(invalid_ids)

        if validated_account_id is not None:
            conditions.append("account_id = ?")
            params.append(validated_account_id)
        if bot_id:
            conditions.append("bot_id = ?")
            params.append(bot_id)
        if strategy_id:
            conditions.append("strategy_id = ?")
            params.append(strategy_id)
        if symbol:
            conditions.append("symbol = ?")
            params.append(symbol)
        if status:
            conditions.append("status = ?")
            params.append(status.value)
        if from_date:
            conditions.append("timestamp >= ?")
            params.append(_stored_form(from_date))
        if to_date:
            conditions.append("timestamp <= ?")
            params.append(_stored_form(to_date))
        zones = await self._zones_of_days(from_day, to_day)
        if zones is not None:
            await zones.require(
                self._db,
                account_id=validated_account_id,
                bot_id=bot_id,
                strategy_id=strategy_id,
                symbol=symbol,
                status=status.value if status else None,
                start=_stored_form(from_date) if from_date else None,
                end=_stored_form(to_date) if to_date else None,
            )
        texts, values = _day_conditions(zones, validated_account_id, from_day, to_day)
        conditions += texts
        params += values

        where = " AND ".join(conditions)
        query = f"""SELECT * FROM trades
                    WHERE {where}
                    ORDER BY timestamp DESC
                    LIMIT ? OFFSET ?"""
        params.extend([limit, offset])

        rows = await self._db.fetch_all(query, tuple(params))
        _warn_missing_accounts(zones, rows)
        return self._rows_to_records(rows, context="get_trades")

    @classmethod
    def _rows_to_records(
        cls, rows: list[dict[str, Any]], *, context: str
    ) -> list[TradeRecord]:
        """rows → TradeRecord 목록, legacy invalid account_id row는 skip."""
        records: list[TradeRecord] = []
        for row in rows:
            record = cls._row_to_record_safe(row, context=context)
            if record is not None:
                records.append(record)
        return records

    @classmethod
    def _row_to_record_safe(
        cls, row: dict[str, Any], *, context: str
    ) -> TradeRecord | None:
        """DB row → TradeRecord, legacy invalid account_id row는 skip."""
        try:
            return cls._row_to_record(row)
        except InvalidAccountIdError as e:
            logger.warning(
                "%s: invalid account_id trade row skip "
                "(legacy migration 필요): %s, row=%s",
                context,
                e,
                dict(row),
            )
            return None

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> TradeRecord:
        """DB row → TradeRecord 변환."""
        from uuid import UUID as _UUID

        raw_id = row["trade_id"]
        try:
            trade_id = _UUID(raw_id)
        except (ValueError, AttributeError):
            logger.warning("trade_id UUID 파싱 실패, 문자열 그대로 사용: %s", raw_id)
            trade_id = raw_id

        ts = row.get("timestamp")
        return TradeRecord(
            trade_id=trade_id,
            bot_id=row["bot_id"],
            strategy_id=row["strategy_id"],
            symbol=row["symbol"],
            side=row["side"],
            quantity=float(row["quantity"]),
            price=float(row["price"]),
            status=TradeStatus(row["status"]),
            order_type=row.get("order_type", ""),
            reason=row.get("reason", ""),
            commission=float(row.get("commission", 0)),
            timestamp=datetime.fromisoformat(ts) if ts else None,
            order_id=row.get("order_id"),
            exchange=row.get("exchange") or "KRX",
            account_id=row["account_id"],
            currency=row.get("currency", "KRW"),
        )
