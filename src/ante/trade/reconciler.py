"""포지션 정합성 검증 및 자동 보정."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

from ante.core.fill_report import sent_symbol
from ante.trade.order_tracker import Began, Provisional

if TYPE_CHECKING:
    from ante.account.service import AccountService
    from ante.eventbus.bus import EventBus
    from ante.instrument.service import InstrumentService
    from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord, Rested
    from ante.trade.service import TradeService

logger = logging.getLogger(__name__)

REASON_EXTERNAL_LIQUIDATION = "외부 청산"
REASON_EXTERNAL_PARTIAL_SELL = "외부 일부 매도"
REASON_EXTERNAL_BUY = "외부 매수"
REASON_QTY_MISMATCH = "수량 불일치"
REASON_SELF_SUBMITTED = "ante 미반영 체결"
REASON_UNATTRIBUTED_HOLDING = "미귀속 보유"
REASON_SELL_UNCONFIRMED = "자기 매도의 체결을 다 확인하지 못해 보정하지 않음"


def _shares(quantity: float) -> str:
    """알림에 적는 수량. 정수가 아니면 소수까지 적는다."""
    whole = float(quantity).is_integer()
    return f"{quantity:.0f}" if whole else f"{Decimal(repr(float(quantity))):f}"


def _compared(
    internal: Iterable[str], rows: list[dict[str, Any]], *, received_only: bool
) -> set[str]:
    """견줄 종목. 끝까지 오지 않은 목록이면 받은 행에 있는 종목뿐이다."""
    named = {row["symbol"] for row in rows}
    return named if received_only else named | set(internal)


def _as_held(
    rows: list[dict[str, Any]], held: Collection[str], received_only: bool
) -> list[dict[str, Any]]:
    """장부의 표기로 바꾼 보유의 행. 끊긴 목록이면 두 표기로 있는 종목은 뺀다."""
    names = {sent_symbol(name): name for name in sorted(held, key=len)}
    spare = set(held) - set(names.values()) if received_only else set()
    several = {sent_symbol(name) for name in spare}
    if several:
        logger.warning("장부에 두 표기로 있어 끊긴 보유와 견주지 않음: %s", several)
    return [
        {**row, "symbol": names.get(sent_symbol(row["symbol"]), row["symbol"])}
        for row in rows
        if sent_symbol(row["symbol"]) not in several
    ]


class PositionReconciler:
    """브로커 실제 포지션과 내부 포지션의 불일치를 감지하고 보정한다."""

    def __init__(
        self,
        trade_service: TradeService,
        eventbus: EventBus,
        order_tracker: OrderTracker | None = None,
        instrument_service: InstrumentService | None = None,
        account_service: AccountService | None = None,
    ) -> None:
        """``order_tracker``가 없으면 자기 체결·미귀속 보유를 판정하지 않는다.

        두 판정을 모두 하지 않고, 그 불일치를 기존대로 외부 거래로 분류한다.
        """
        self._trade_service = trade_service
        self._eventbus = eventbus
        self._order_tracker = order_tracker
        self._instrument_service = instrument_service
        self._account_service = account_service

    def _symbol_label(self, account_id: str, symbol: str) -> str:
        """알림용 ``\\`{symbol}\\` (종목명)`` 라벨. 계좌를 못 찾으면 코드만."""
        if self._instrument_service is None:
            return f"`{symbol}`"
        account = (
            self._account_service.get_sync(account_id)
            if self._account_service is not None
            else None
        )
        if account is None:
            return f"`{symbol}`"
        return self._instrument_service.format_label(
            symbol, account.exchange, markdown=True
        )

    async def reconcile(
        self,
        bot_id: str,
        broker_positions: list[dict[str, Any]],
        *,
        account_id: str,
        skip_external_buy: bool = False,
        dry_run: bool = False,
        rest_stopped: bool = False,
        received_only: bool = False,
        began: Began = Began(),
    ) -> list[dict[str, Any]]:
        """포지션을 대조해 보정. 실제로 적용한 보정만 반환(감지만·dry-run·건너뜀 제외).

        Args:
            skip_external_buy: True 면 "외부 매수"(브로커>내부) 분류의 보정·이벤트
                발행을 **건너뛴다**(경고 로그만). 체결 복구가 성공하지 못한 계좌의
                미복구 체결을 그렇게 오분류하지 않으려는 것이고, 다른 분류는 그대로다.
            rest_stopped: 멈춘 봇의 대사다. ``dry_run`` 이어도 까닭의 표지는 세운다.
            received_only: 끝까지 오지 않은 보유다. 받은 행에 있는 종목만 견준다.
            began: 보유를 묻기 앞의 :meth:`asks`. 이 회는 여기 있는 표지만 내린다.
        """
        from ante.account.scoping import require_account_id
        from ante.eventbus.events import (
            NotificationEvent,
            PositionMismatchEvent,
            ReconcileEvent,
        )

        account_id = require_account_id(account_id, context="reconciler.reconcile")
        tracker = self._order_tracker

        internal = await self._trade_service.get_positions(
            bot_id, account_id=account_id
        )
        internal_map: dict[str, dict[str, float]] = {
            p.symbol: {
                "quantity": p.quantity,
                "avg_price": p.avg_entry_price,
            }
            for p in internal
            if p.quantity > 0
        }

        broker_positions = _as_held(broker_positions, internal_map, received_only)
        broker_map: dict[str, dict[str, float]] = {
            p["symbol"]: {
                "quantity": p["quantity"],
                "avg_price": p.get("avg_price", 0.0),
            }
            for p in broker_positions
            if p["quantity"] > 0
        }

        corrections: list[dict[str, Any]] = []
        known = tracker.known_doubt if tracker is not None else lambda *_: None
        rest = tracker.rest if tracker is not None else lambda *_: None
        stay: set[str] = set()
        renewed = began.marks if rest_stopped or not dry_run else ()

        def renew(mark: Rested | None, held: Provisional | None) -> None:
            if tracker is not None and mark is not None and mark in renewed:
                tracker.renew(account_id, mark, held, began.nth)

        compared = _compared(
            internal_map, broker_positions, received_only=received_only
        )
        for symbol in compared:
            i_qty = internal_map.get(symbol, {}).get("quantity", 0.0)
            b_qty = broker_map.get(symbol, {}).get("quantity", 0.0)
            b_avg = broker_map.get(symbol, {}).get("avg_price", 0.0)

            if i_qty == b_qty:
                continue

            mark = tracker.rested(account_id, bot_id, symbol) if tracker else None
            booked = internal_map.get(symbol, {}).get("avg_price", 0.0)
            cost = b_avg if b_avg > 0 else booked
            held = await self._provisional(account_id, mark, i_qty, b_qty, cost)

            if await self._is_self_submitted_fill(
                bot_id=bot_id,
                account_id=account_id,
                symbol=symbol,
                excess=abs(i_qty - b_qty),
                side="sell" if b_qty < i_qty else "buy",
            ):
                stay.add(sent_symbol(symbol))
                renew(mark, held if mark and held is mark.held else None)
                self._log_self_submitted(bot_id, symbol, i_qty, b_qty)
                await self._publish_self_submitted(
                    account_id=account_id,
                    bot_id=bot_id,
                    symbol=symbol,
                    i_qty=i_qty,
                    b_qty=b_qty,
                )
                continue

            is_external_buy = False
            is_detect_only = False
            if b_qty < i_qty:
                if b_qty == 0:
                    reason = REASON_EXTERNAL_LIQUIDATION
                else:
                    reason = REASON_EXTERNAL_PARTIAL_SELL
                if received_only and await self._sell_may_fill(
                    bot_id=bot_id, account_id=account_id, symbol=symbol
                ):
                    reason = REASON_SELL_UNCONFIRMED
                    is_detect_only = True
            elif b_qty > i_qty:
                if i_qty == 0 and await self._is_unattributed_holding(
                    bot_id=bot_id,
                    account_id=account_id,
                    symbol=symbol,
                ):
                    reason = REASON_UNATTRIBUTED_HOLDING
                    is_detect_only = True
                else:
                    reason = REASON_EXTERNAL_BUY
                    is_external_buy = True
            else:
                reason = REASON_QTY_MISMATCH

            doubt = None
            if tracker is not None and not is_detect_only:
                doubt = await tracker.fill_doubt(account_id, symbol)
            if doubt is not None:
                reason, is_external_buy = doubt.value, False

            delayed = is_external_buy and skip_external_buy
            unsure = doubt is not None or reason == REASON_SELL_UNCONFIRMED
            looks = dry_run and not (rest_stopped and unsure)
            if looks and reason != REASON_UNATTRIBUTED_HOLDING:
                stay.add(sent_symbol(symbol))
                renew(mark, held)
            elif unsure or delayed:
                rest(account_id, bot_id, symbol, reason, held, began.nth)

            if delayed:
                logger.warning(
                    "포지션 불일치 [%s] %s: 내부=%.2f, 브로커=%.2f → %s "
                    "(fill 복구 미성공 — external-buy 분류 연기)",
                    bot_id,
                    symbol,
                    i_qty,
                    b_qty,
                    reason,
                )
                continue

            if reason == REASON_UNATTRIBUTED_HOLDING:
                logger.warning(
                    "포지션 불일치 [%s] %s: 내부=%.2f, 브로커=%.2f → %s "
                    "(미귀속 보유 — 어느 봇도 추적하지 않은 보유, "
                    "force-write 보류·detect-only)",
                    bot_id,
                    symbol,
                    i_qty,
                    b_qty,
                    reason,
                )
            else:
                logger.warning(
                    "포지션 불일치 [%s] %s: 내부=%.2f, 브로커=%.2f → %s",
                    bot_id,
                    symbol,
                    i_qty,
                    b_qty,
                    reason,
                )

            await self._eventbus.publish(
                PositionMismatchEvent(
                    account_id=account_id,
                    bot_id=bot_id,
                    symbol=symbol,
                    internal_qty=i_qty,
                    broker_qty=b_qty,
                    reason=reason,
                )
            )
            if doubt is not None:
                continue
            await self._eventbus.publish(
                NotificationEvent(
                    level="critical",
                    title="포지션 불일치",
                    message=(
                        f"계좌: `{account_id}` · 봇: `{bot_id}` · "
                        f"종목: {self._symbol_label(account_id, symbol)}\n"
                        f"내부: {_shares(i_qty)}주 · 브로커: {_shares(b_qty)}주\n"
                        f"사유: {reason}"
                    ),
                    category="broker",
                )
            )

            if is_detect_only:
                continue

            if dry_run:
                logger.info(
                    "포지션 불일치 [%s] %s: 내부=%.2f, 브로커=%.2f → %s "
                    "(dry-run — 보정 보류)",
                    bot_id,
                    symbol,
                    i_qty,
                    b_qty,
                    reason,
                )
                continue

            correction = await self._trade_service.correct_position(
                bot_id=bot_id,
                symbol=symbol,
                quantity=b_qty,
                avg_price=b_avg if b_avg > 0 else None,
                reason=reason,
                account_id=account_id,
                unless=partial(known, account_id, symbol),
            )
            if correction:
                corrections.append(correction)
            else:
                why = known(account_id, symbol) or reason
                rest(account_id, bot_id, symbol, why, held, began.nth)
                logger.warning("그 사이에 안 까닭으로 보정하지 않음: %s", symbol)

        if tracker is not None:
            if received_only:
                seen = {sent_symbol(symbol) for symbol in compared}
                stay |= {sent_symbol(mark.symbol) for mark in began.marks} - seen
            for mark in began.marks:
                same = internal_map.get(mark.symbol, {}).get("quantity") == (
                    broker_map.get(mark.symbol, {}).get("quantity")
                )
                if same and await tracker.fill_doubt(account_id, mark.symbol):
                    stay.add(sent_symbol(mark.symbol))
                    renew(mark, None)
            tracker.rejudged(account_id, began.marks, stay)
        if corrections:
            logger.info(
                "포지션 보정 완료 [%s]: %d건",
                bot_id,
                len(corrections),
            )
            await self._eventbus.publish(
                ReconcileEvent(
                    account_id=account_id,
                    bot_id=bot_id,
                    discrepancy_count=len(corrections),
                    corrections=corrections,
                )
            )

        return corrections

    async def compute_account_diff(
        self,
        broker_positions: list[dict[str, Any]],
        *,
        account_id: str,
        received_only: bool = False,
    ) -> list[dict[str, Any]]:
        """계좌 총합(broker) vs 전 봇 internal 합산 비교 — **순수(side-effect 無)**.

        비교 기준:
            - internal: 해당 계좌의 **모든 봇(상태 무관) open 포지션을 심볼별로
              합산**(``TradeService.get_all_positions(account_id)``). per-bot
              비교가 같은 심볼을 보유한 다중봇을 false external-buy/청산으로
              오판하던 것을 제거한다.
        """
        from ante.account.scoping import require_account_id

        account_id = require_account_id(
            account_id, context="reconciler.compute_account_diff"
        )

        internal = await self._trade_service.get_all_positions(account_id=account_id)
        internal_totals: dict[str, float] = {}
        for p in internal:
            if p.quantity > 0:
                internal_totals[p.symbol] = (
                    internal_totals.get(p.symbol, 0.0) + p.quantity
                )

        broker_positions = _as_held(broker_positions, internal_totals, received_only)
        broker_totals: dict[str, float] = {}
        for bp in broker_positions:
            qty = float(bp.get("quantity", 0.0))
            if qty > 0:
                symbol = bp["symbol"]
                broker_totals[symbol] = broker_totals.get(symbol, 0.0) + qty

        mismatches: list[dict[str, Any]] = []
        compared = _compared(
            internal_totals, broker_positions, received_only=received_only
        )
        for symbol in sorted(compared):
            i_qty = internal_totals.get(symbol, 0.0)
            b_qty = broker_totals.get(symbol, 0.0)
            if i_qty == b_qty:
                continue
            mismatches.append(
                {
                    "symbol": symbol,
                    "broker_qty": b_qty,
                    "internal_qty": i_qty,
                    "diff": b_qty - i_qty,
                }
            )
        return mismatches

    async def detect_account_level(
        self,
        broker_positions: list[dict[str, Any]],
        *,
        account_id: str,
        received_only: bool = False,
        began: Began = Began(),
    ) -> list[dict[str, Any]]:
        """계좌 단위 불일치 **detect-only** — 탐지 + account-scoped 알림.

        다중봇(또는 0봇) 계좌에서 ``correct_position`` 을 **절대 호출하지 않고**,
        :meth:`compute_account_diff` 로 계산한 불일치를 account-scoped
        ``NotificationEvent`` 로 알린다. 신규 도메인 이벤트를
        신설하지 않고 ``NotificationEvent`` 만 사용한다 — bot-scoped 인
        ``PositionMismatchEvent``/``ReconcileEvent`` 는 다중봇 귀속이 ambiguous
        하므로 이 경로에서 발행하지 않는다.
        """
        from ante.account.scoping import require_account_id
        from ante.eventbus.events import NotificationEvent

        account_id = require_account_id(
            account_id, context="reconciler.detect_account_level"
        )
        tracker = self._order_tracker

        mismatches = await self.compute_account_diff(
            broker_positions, account_id=account_id, received_only=received_only
        )
        for m in mismatches:
            symbol = m["symbol"]
            i_qty = m["internal_qty"]
            b_qty = m["broker_qty"]
            logger.warning(
                "계좌 단위 포지션 불일치 [%s] %s: 내부합산=%.2f, 브로커=%.2f "
                "(detect-only — 다중봇 귀속 ambiguous, 보정 보류 #2270)",
                account_id,
                symbol,
                i_qty,
                b_qty,
            )
            await self._eventbus.publish(
                NotificationEvent(
                    level="critical",
                    title="계좌 단위 포지션 불일치",
                    message=(
                        f"계좌: `{account_id}` · "
                        f"종목: {self._symbol_label(account_id, symbol)}\n"
                        f"내부 합산: {_shares(i_qty)}주 · 브로커: {_shares(b_qty)}주\n"
                        "사유: 계좌 단위 수량 불일치 (다중봇 귀속 ambiguous — "
                        "자동 보정 보류, 수동 확인 필요)"
                    ),
                    category="broker",
                )
            )

        if tracker is not None and not received_only:
            tracker.rejudged(account_id, began.marks, set())
        if mismatches:
            logger.info(
                "계좌 단위 대사 완료 [%s]: 불일치 %d건 (detect-only)",
                account_id,
                len(mismatches),
            )
        return mismatches

    def rests(self, account_id: str) -> list[Rested]:
        """지금 미룬 종목의 표지. 증권사에 묻는 때가 아니다."""
        tracker = self._order_tracker
        return tracker.rests(account_id) if tracker is not None else []

    def asks(self, account_id: str) -> Began:
        """대사를 부르는 쪽이 보유를 묻기 앞에 떠서 넘긴다."""
        tracker = self._order_tracker
        return tracker.asks(account_id) if tracker is not None else Began()

    def only_rested(self, account_id: str) -> float | None:
        """까닭이 모두 끝나 이 대사가 미룬 종목만 남았으면 마지막 읽은 폴의 시작."""
        tracker = self._order_tracker
        return tracker.only_rested(account_id) if tracker is not None else None

    def _log_self_submitted(
        self, bot_id: str, symbol: str, i_qty: float, b_qty: float
    ) -> None:
        """self-submitted 미반영 체결 info 로그 (방향 중립 — buy / sell)."""
        logger.info(
            "포지션 불일치 [%s] %s: 내부=%.2f, 브로커=%.2f → %s "
            "(ante 미반영 체결 — 보정 skip, FillApplier 위임)",
            bot_id,
            symbol,
            i_qty,
            b_qty,
            REASON_SELF_SUBMITTED,
        )

    async def _publish_self_submitted(
        self,
        *,
        account_id: str,
        bot_id: str,
        symbol: str,
        i_qty: float,
        b_qty: float,
    ) -> None:
        """self-submitted 공통 발행: `PositionMismatchEvent` + `NotificationEvent`."""
        from ante.eventbus.events import NotificationEvent, PositionMismatchEvent

        await self._eventbus.publish(
            PositionMismatchEvent(
                account_id=account_id,
                bot_id=bot_id,
                symbol=symbol,
                internal_qty=i_qty,
                broker_qty=b_qty,
                reason=REASON_SELF_SUBMITTED,
            )
        )
        await self._eventbus.publish(
            NotificationEvent(
                level="info",
                title="포지션 동기화 지연",
                message=(
                    f"계좌: `{account_id}` · 봇: `{bot_id}` · "
                    f"종목: {self._symbol_label(account_id, symbol)}\n"
                    f"내부: {_shares(i_qty)}주 · 브로커: {_shares(b_qty)}주\n"
                    f"사유: {REASON_SELF_SUBMITTED} "
                    "(체결 반영 대기 — 자동 보정 없음)"
                ),
                category="broker",
            )
        )

    async def _is_self_submitted_fill(
        self,
        *,
        bot_id: str,
        account_id: str,
        symbol: str,
        excess: float,
        side: str,
    ) -> bool:
        """broker-internal 불일치(``excess``)가 ante 미반영 체결로 설명되는지 판정."""
        open_orders = await self._counted_orders(
            account_id,
            bot_id,
            symbol,
            side,
            on_failure="self-check OrderTracker 조회 실패 — external 분류로 폴백",
        )
        if not open_orders:
            return False

        capacity = sum(
            max(o.ordered_qty - o.recorded_filled_qty, 0.0) for o in open_orders
        )
        return excess <= capacity

    async def _provisional(
        self,
        account_id: str,
        mark: Rested | None,
        i_qty: float,
        b_qty: float,
        cost: float,
    ) -> Provisional | None:
        """증권사가 적을 때 고쳤다면 적었을 보유. 열린 주문이 설명하면 앞의 것이다."""
        if b_qty >= i_qty:
            return None
        if mark is not None and (held := mark.held) is not None:
            more = b_qty - held.quantity
            if not more or await self._is_self_submitted_fill(
                bot_id=mark.bot_id,
                account_id=account_id,
                symbol=mark.symbol,
                excess=abs(more),
                side="buy" if more > 0 else "sell",
            ):
                return held
        return Provisional(b_qty, cost, i_qty - b_qty)

    async def _is_unattributed_holding(
        self,
        *,
        bot_id: str,
        account_id: str,
        symbol: str,
    ) -> bool:
        """미귀속 보유(carryover) 시그니처인지 판정."""
        open_orders = await self._counted_orders(
            account_id,
            bot_id,
            symbol,
            "buy",
            on_failure="미귀속 판정 OrderTracker 조회 실패 — 외부 매수 분류 유지",
        )
        return open_orders is not None and not open_orders

    async def _counted_orders(
        self, account_id: str, bot_id: str, symbol: str, side: str, *, on_failure: str
    ) -> list[OrderTrackerRecord] | None:
        """분류가 세는 열린 주문. 추적기가 없거나 읽지 못하면 ``None``."""
        if self._order_tracker is None:
            return None
        try:
            return await self._order_tracker.get_open_orders_for(
                account_id=account_id,
                bot_id=bot_id,
                symbol=symbol,
                side=side,
                without_past_buys=True,
            )
        except Exception:
            logger.exception("%s [%s] %s side=%s", on_failure, bot_id, symbol, side)
            return None

    async def _sell_may_fill(
        self, *, bot_id: str, account_id: str, symbol: str
    ) -> bool:
        """체결이 더 올 수 있는 자기 매도가 있는지. 추적기를 읽지 못하면 있다고 본다."""
        if self._order_tracker is None:
            return True
        try:
            return await self._order_tracker.sell_may_fill(account_id, bot_id, symbol)
        except Exception:
            logger.exception(
                "자기 매도의 조회 실패 [%s] %s — 줄이는 보정을 쉼", bot_id, symbol
            )
            return True
