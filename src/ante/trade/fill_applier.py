"""FillApplier — 단일 멱등 choke point."""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import uuid4

from ante.account.errors import AccountDeletedException
from ante.account.presets import Market, account_market
from ante.account.scoping import require_account_id
from ante.core import clock
from ante.core.fill_report import (
    FillMismatchError,
    FillReport,
    PriceBasis,
    order_number_key,
)
from ante.core.uncancelled import run_to_end
from ante.eventbus.events import NotificationEvent
from ante.trade.fill_outbox import make_fill_dedup_key
from ante.trade.market import market_or_default
from ante.trade.models import TradeRecord, TradeStatus

if TYPE_CHECKING:
    from datetime import datetime

    from ante.broker.models import CommissionInfo
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.eventbus.events import OrderFilledEvent
    from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
    from ante.trade.order_tracker import (
        NumberedOrder,
        OrderTracker,
        OrderTrackerRecord,
    )
    from ante.trade.position import PositionHistory

logger = logging.getLogger(__name__)

_VIRTUAL_TRADE_NAMESPACE = uuid.UUID("5b0c7f3e-2611-4a5e-9d1c-7f3a2b8e6c41")


@dataclass(slots=True)
class _Seen:
    """관측 하나의 날짜와 주문 수량과 붙일 번호. ``overlapping`` 는 셈이 적는다."""

    date: str
    row_qty: float
    adopted: list[str] = field(default_factory=list)
    overlapping: bool = False


class InsufficientHoldingsError(Exception):
    """가상 매도 수량이 그 봇의 포지션 보유를 넘는다."""


class FillApplier:
    """체결 반영 단일 권위자. 단일 인스턴스로 운영한다."""

    InsufficientHoldingsError: ClassVar[type[InsufficientHoldingsError]] = (
        InsufficientHoldingsError
    )

    def __init__(
        self,
        *,
        db: Database,
        order_tracker: OrderTracker,
        position_history: PositionHistory,
        eventbus: EventBus,
        outbox: FillOutbox | None = None,
        publisher: FillOutboxPublisher | None = None,
        market: Callable[[str], Market] = lambda _: account_market(None),
        fees: Callable[[str], CommissionInfo | None] | None = None,
    ) -> None:
        self._db = db
        self._tracker = order_tracker
        self._position_history = position_history
        self._eventbus = eventbus
        self._outbox = outbox
        self._publisher = publisher
        self._market = market
        self._fees = fees
        self._lock = asyncio.Lock()
        self._told_overlaps: set[str] = set()

    async def apply_cumulative(
        self, *, account_id: str, report: FillReport, frees: bool = False
    ) -> float:
        """관측 누적 체결량을 멱등 적용. 적용된 delta 를 반환 (no-op이면 0).

        1. 번호와 날짜로 추적 주문 확인 — 없으면 원주문번호로 찾고, 그래도 없으면
           무시(self/external 경계). 주문과 다른 통보는 ``FillMismatchError`` 다.
        2. 단일 트랜잭션: CAS advance → delta>0 이면 TradeRecord + position 적용 +
           OrderFilledEvent payload 를 outbox 에 INSERT(동일 원자 커밋). ``frees`` 면
           커밋한 뒤 그 번호의 보류를 푼다. 실패하면 보류가 남는다.
        3. commit 이후 publisher 워커가 outbox 미발행분을 at-least-once 발행한다
           (outbox 미주입 fallback 경로는 commit 직후 직접 1회 발행).
        """
        validated = require_account_id(
            account_id, context="fill_applier.apply_cumulative"
        )

        async with self._lock:
            found = await self._tracker.order_by_number(
                validated, report.number, report.date
            )
            seen = _Seen(report.date, report.quantity or 0.0)
            if found is None:
                found, seen.adopted = await self.trace(
                    validated, report.chain, report.date
                )
            if found is None:
                logger.debug(
                    "추적되지 않는 체결 무시: account=%s odno=%s date=%s",
                    validated,
                    report.number,
                    report.date,
                )
                return 0.0

            order_id = found.record.order_id
            record = await self._tracker.get(order_id)
            if record is None:
                return 0.0
            reason = report.misfit(
                record.symbol, record.side, record.ordered_qty, revised=found.revised
            )
            if reason is not None:
                raise FillMismatchError(order_id, reason)

            delta = await run_to_end(
                self._apply_whole(
                    record=record,
                    order_id=order_id,
                    broker_order_id=report.number,
                    observed_cumulative=report.cumulative,
                    price=report.price,
                    basis=report.basis,
                    account_id=validated,
                    seen=seen,
                    frees=order_number_key(report.number) if frees else None,
                )
            )
            if seen.overlapping and order_id not in self._told_overlaps:
                self._told_overlaps.add(order_id)
                await self._eventbus.publish(_overlap_notice(record))
            return delta

    async def _apply_whole(
        self, *, order_id: str, seen: _Seen, frees: str | None, **given: Any
    ) -> float:
        """체결을 적고 메모리에 옮기는 한 덩어리. 보류도 커밋한 뒤에 푼다."""
        delta = await self._apply_locked(order_id=order_id, seen=seen, **given)
        if seen.adopted:
            self._tracker.mirror_adopted(order_id)
        if frees is not None:
            self._tracker.release_fill(order_id, frees)
        return delta

    async def trace(
        self, account_id: str, chain: Sequence[str], date: str
    ) -> tuple[NumberedOrder | None, list[str]]:
        """원주문번호를 따라가 닿은 우리 지정가 주문과, 붙일 번호(앞의 것부터).

        종목과 방향은 견주지 않는다. 부르는 쪽이 ``FillReport.misfit`` 으로 견준다.
        """
        for at, number in enumerate(chain[1:], 1):
            found = await self._tracker.order_by_number(account_id, number, date)
            if found is None:
                continue
            if found.record.order_type != "limit":
                return None, []
            return replace(found, revised=True), list(reversed(chain[:at]))
        return None, []

    async def _apply_locked(
        self,
        *,
        record: object,
        order_id: str,
        broker_order_id: str,
        observed_cumulative: float,
        price: float,
        basis: PriceBasis,
        account_id: str,
        seen: _Seen,
    ) -> float:
        """Lock 보유 상태의 공통 코어: 단일 트랜잭션 적용, delta 반환(0 이하면 0.0)."""
        from ante.trade.order_tracker import OrderTrackerRecord

        assert isinstance(record, OrderTrackerRecord)
        fill_dedup_key = ""
        currency = market_or_default(self._market, account_id).currency
        fees, unread = self._read_fees(account_id)
        counted, average = observed_cumulative, price
        with self._position_history.defer_cache():
            async with self._db.transaction():
                if numbers := seen.adopted:
                    seen.adopted = []
                    attached = await self._tracker.adopt_numbers(
                        record, numbers, seen.date
                    )
                    if attached is None:
                        return 0.0
                    seen.adopted = numbers if attached else []
                folded = await self._tracker.record_number_fill(
                    order_id,
                    broker_order_id,
                    filled_qty=observed_cumulative,
                    price=price,
                    basis=basis,
                    row_qty=seen.row_qty,
                    ordered_qty=record.ordered_qty,
                )
                if folded is not None and folded.quantity > 0:
                    counted, average = folded.quantity, folded.average
                    seen.overlapping = folded.overlapping
                result = await self._tracker.record_fill(
                    order_id,
                    counted,
                    average,
                    price=price,
                    basis=basis,
                )
                delta = result.delta
                if delta <= 0:
                    return 0.0
                amount = delta * result.price
                commission = fees.calculate(record.side, amount) if fees else 0.0
                trade = TradeRecord(
                    trade_id=uuid4(),
                    bot_id=record.bot_id,
                    strategy_id=record.strategy_id,
                    symbol=record.symbol,
                    side=record.side,
                    quantity=delta,
                    price=result.price,
                    status=TradeStatus.FILLED,
                    order_type=record.order_type,
                    commission=commission,
                    timestamp=clock.now(UTC),
                    order_id=order_id,
                    account_id=account_id,
                    exchange=record.exchange or "KRX",
                    currency=currency,
                )
                await self._save_trade(trade)
                mark = self._tracker.rested(account_id, trade.bot_id, trade.symbol)
                cost = mark.held.avg_price if mark and mark.held else None
                await self._position_history.on_trade(trade, cost=cost)

                if self._outbox is not None:
                    fill_dedup_key = make_fill_dedup_key(
                        order_id, result.confirmed_cumulative
                    )
                    payload = self._build_payload(
                        record,
                        order_id,
                        broker_order_id,
                        delta,
                        result.price,
                        fill_dedup_key,
                    )
                    payload |= {"commission": commission} if commission else {}
                    await self._outbox.enqueue(
                        fill_dedup_key=fill_dedup_key, payload=payload
                    )

        self._tracker.mirror_fill_to_cache(
            order_id, result.confirmed_cumulative, result.new_status
        )
        self._tracker.mirror_rested(trade)

        if fees is None:
            self._tell_unusable(account_id, order_id, unread)
        if self._outbox is not None:
            if self._publisher is not None:
                self._publisher.notify()
        else:
            await self._publish_filled(
                record, commission, order_id, broker_order_id, delta, result.price
            )
        logger.info(
            "체결 반영: order=%s odno=%s %s %s delta=%s @ %s commission=%s "
            "(cumulative=%s)",
            order_id,
            broker_order_id,
            record.side,
            record.symbol,
            delta,
            result.price,
            commission,
            result.confirmed_cumulative,
        )
        return delta

    def _read_fees(
        self, account_id: str
    ) -> tuple[CommissionInfo | None, Exception | None]:
        """계좌의 요율과, 읽다 난 예외. 체결은 이미 났으므로 올리지 않는다."""
        try:
            return self._fees(account_id) if self._fees else None, None
        except Exception as exc:
            logger.debug("수수료율을 읽지 못함: account=%s", account_id, exc_info=True)
            return None, exc

    def _tell_unusable(
        self, account_id: str, order_id: str, unread: Exception | None
    ) -> None:
        """수수료를 0으로 적은 체결의 로그. 삭제된 계좌면 경고, 그 밖은 오류다."""
        if isinstance(unread, AccountDeletedException):
            logger.warning(
                "계좌가 삭제돼 요율을 알 수 없다 — 수수료를 0으로 적는다: order=%s",
                order_id,
            )
        elif self._fees is not None:
            logger.error(
                "계좌의 수수료율을 쓸 수 없어 체결의 수수료를 0으로 적었다: account=%s "
                "order=%s. 서버를 멈추고 `ante account set-commission %s --buy-rate "
                "<비율> --sell-rate <비율>`로 두 율을 고치세요.",
                account_id,
                order_id,
                account_id,
                exc_info=unread,
            )

    async def _save_trade(self, trade: TradeRecord) -> None:
        """trades 테이블에 체결 기록 insert (트랜잭션 내)."""
        await self._db.execute(
            """INSERT OR IGNORE INTO trades
                   (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
                    status, order_type, reason, commission, timestamp, order_id,
                    account_id, currency, exchange)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(trade.trade_id),
                trade.bot_id,
                trade.strategy_id,
                trade.symbol,
                trade.side,
                trade.quantity,
                trade.price,
                trade.status.value,
                trade.order_type,
                trade.reason,
                trade.commission,
                trade.timestamp.isoformat() if trade.timestamp else None,
                trade.order_id,
                trade.account_id,
                trade.currency,
                trade.exchange,
            ),
        )

    def _build_payload(
        self,
        record: object,
        order_id: str,
        broker_order_id: str,
        delta: float,
        price: float,
        fill_dedup_key: str,
    ) -> dict[str, object]:
        """outbox 에 저장할 ``OrderFilledEvent`` 생성자 인자 payload."""
        from ante.trade.order_tracker import OrderTrackerRecord

        assert isinstance(record, OrderTrackerRecord)
        return {
            "account_id": record.account_id,
            "order_id": order_id,
            "broker_order_id": broker_order_id,
            "bot_id": record.bot_id,
            "strategy_id": record.strategy_id,
            "symbol": record.symbol,
            "side": record.side,
            "quantity": delta,
            "price": price,
            "order_type": record.order_type,
            "fill_dedup_key": fill_dedup_key,
            "exchange": record.exchange or "KRX",
        }

    async def _publish_filled(
        self,
        record: object,
        commission: float,
        order_id: str,
        broker_order_id: str,
        delta: float,
        price: float,
    ) -> None:
        """``OrderFilledEvent`` 직접 발행 (outbox 미주입 legacy fallback)."""
        from ante.eventbus.events import OrderFilledEvent
        from ante.trade.order_tracker import OrderTrackerRecord

        assert isinstance(record, OrderTrackerRecord)
        await self._eventbus.publish(
            OrderFilledEvent(
                account_id=record.account_id,
                order_id=order_id,
                broker_order_id=broker_order_id,
                bot_id=record.bot_id,
                strategy_id=record.strategy_id,
                symbol=record.symbol,
                side=record.side,
                quantity=delta,
                price=price,
                commission=commission,
                order_type=record.order_type,
                exchange=record.exchange or "KRX",
            )
        )

    async def apply_direct_fill(
        self,
        *,
        account_id: str,
        order_id: str,
        bot_id: str,
        strategy_id: str,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        commission: float,
        order_type: str,
        exchange: str,
        timestamp: datetime,
    ) -> bool:
        validated = require_account_id(
            account_id, context="fill_applier.apply_direct_fill"
        )
        if not order_id:
            raise ValueError("apply_direct_fill: order_id must not be empty")
        if not exchange:
            raise ValueError("apply_direct_fill: exchange must not be empty")
        if not (math.isfinite(quantity) and quantity > 0) or not (
            math.isfinite(price) and price > 0
        ):
            raise ValueError(
                f"apply_direct_fill: quantity and price must be finite and positive "
                f"(quantity={quantity}, price={price})"
            )
        trade = TradeRecord(
            trade_id=uuid.uuid5(_VIRTUAL_TRADE_NAMESPACE, f"virtual:{order_id}"),
            bot_id=bot_id,
            strategy_id=strategy_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            status=TradeStatus.FILLED,
            order_type=order_type,
            commission=commission,
            timestamp=timestamp,
            order_id=order_id,
            account_id=validated,
            exchange=exchange,
            currency=market_or_default(self._market, validated).currency,
        )
        return await run_to_end(self._record_direct(trade))

    async def _record_direct(self, trade: TradeRecord) -> bool:
        """거래와 보유와 outbox 행을 한 트랜잭션으로 쓴다. 새 거래면 참."""
        async with self._lock:
            with (
                _keeping_the_commit(trade) as committed,
                self._position_history.defer_cache(),
            ):
                async with self._db.transaction():
                    inserted = await self._db.execute_fetch_one(
                        """INSERT INTO trades
                               (trade_id, bot_id, strategy_id, symbol, side,
                                quantity, price, status, order_type, reason,
                                commission, timestamp, order_id, account_id,
                                currency, exchange)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT DO NOTHING
                           RETURNING trade_id""",
                        (
                            str(trade.trade_id),
                            trade.bot_id,
                            trade.strategy_id,
                            trade.symbol,
                            trade.side,
                            trade.quantity,
                            trade.price,
                            trade.status.value,
                            trade.order_type,
                            trade.reason,
                            trade.commission,
                            trade.timestamp.isoformat() if trade.timestamp else None,
                            trade.order_id,
                            trade.account_id,
                            trade.currency,
                            trade.exchange,
                        ),
                    )
                    if inserted is None:
                        return False
                    if trade.side == "sell":
                        position = await self._position_history.get_current(
                            trade.bot_id, trade.symbol, account_id=trade.account_id
                        )
                        if trade.quantity > position["quantity"]:
                            raise InsufficientHoldingsError(
                                f"apply_direct_fill: sell quantity {trade.quantity} "
                                f"exceeds holdings {position['quantity']} "
                                f"(bot={trade.bot_id}, symbol={trade.symbol})"
                            )
                    await self._position_history.on_trade(trade)
                    if self._outbox is not None:
                        payload = _direct_payload(trade)
                        await self._outbox.enqueue(
                            fill_dedup_key=str(payload["fill_dedup_key"]),
                            payload=payload,
                        )
                committed.append(True)
        return True

    @contextmanager
    def direct_delivery(self, order_id: str, quantity: float) -> Iterator[str]:
        """가상 체결의 기록과 첫 발행을 감싸고 그 키를 준다(outbox가 없으면 빈키).

        블록 안에서는 퍼블리셔가 그 키의 행을 건너뛴다. 블록이 끊기면 붙든 것을 놓은
        뒤 퍼블리셔를 깨워 남은 행의 발행을 맡긴다.
        """
        if self._outbox is None:
            yield ""
            return
        key = make_fill_dedup_key(order_id, quantity)
        finished = False
        try:
            with self._outbox.held(key):
                yield key
            finished = True
        finally:
            if not finished and self._publisher is not None:
                self._publisher.notify()

    async def publish_direct(self, event: OrderFilledEvent) -> None:
        """기록한 가상 체결을 그 자리에서 발행하고 그 outbox 행을 발행됨으로 적는다."""
        await self._eventbus.publish(event)
        if self._outbox is not None and event.fill_dedup_key:
            await self._outbox.mark_key_published(event.fill_dedup_key)


@contextmanager
def _keeping_the_commit(trade: TradeRecord) -> Iterator[list[bool]]:
    """커밋한 체결을 로그로 남긴다. 그 뒤의 예외는 체결의 실패가 아니라 오류 로그다."""
    committed: list[bool] = []
    try:
        yield committed
        if committed:
            logger.info(
                "가상 체결 기록: order=%s %s %s qty=%s @ %s commission=%s",
                trade.order_id,
                trade.side,
                trade.symbol,
                trade.quantity,
                trade.price,
                trade.commission,
            )
    except Exception:
        if not committed:
            raise
        logger.exception("가상 체결을 저장한 뒤의 예외: order=%s", trade.order_id)


def _direct_payload(trade: TradeRecord) -> dict[str, object]:
    """가상 체결의 ``OrderFilledEvent`` 생성자 인자 payload(전량이라 수량이 누적)."""
    order_id = str(trade.order_id)
    return {
        "account_id": trade.account_id,
        "order_id": order_id,
        "broker_order_id": f"virtual-{order_id[:8]}",
        "bot_id": trade.bot_id,
        "strategy_id": trade.strategy_id,
        "symbol": trade.symbol,
        "side": trade.side,
        "quantity": trade.quantity,
        "price": trade.price,
        "commission": trade.commission,
        "order_type": trade.order_type,
        "fill_dedup_key": make_fill_dedup_key(order_id, trade.quantity),
        "exchange": trade.exchange,
    }


def _overlap_notice(record: OrderTrackerRecord) -> NotificationEvent:
    """두 번호의 체결이 겹친 것인지 가르지 못한 주문의 알림."""
    side = "매수" if record.side == "buy" else "매도"
    return NotificationEvent(
        level="error",
        title="정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요",
        message=(
            f"계좌 `{record.account_id}` · 봇 `{record.bot_id}` · "
            f"주문 `{record.order_id}`\n"
            f"{side} `{record.symbol}` {record.ordered_qty:g}주. 정정 앞과 뒤의 번호의 "
            "체결이 겹친 것인지 가를 수 없어 큰 쪽만 셌습니다. 증권사의 체결 내역과 "
            "포지션을 견주세요."
        ),
        category="trade",
    )
