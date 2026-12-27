"""Virtual 계좌 봇용 Provider 구현체 + VirtualExecutor."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import replace
from datetime import UTC
from typing import TYPE_CHECKING, Any

from ante.account.gate import ACCOUNT_NOT_READY_REASON
from ante.account.models import TradingMode, is_usable_rate
from ante.bot.providers.live import LivePortfolioView
from ante.broker.models import CommissionInfo
from ante.broker.order_types import account_order_types
from ante.core import clock
from ante.eventbus.ending import Ending, always_ends
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
)
from ante.strategy.base import OrderView

if TYPE_CHECKING:
    from ante.account.readiness import RuntimeReadinessRegistry
    from ante.account.service import AccountService
    from ante.eventbus.bus import EventBus
    from ante.gateway.gateway import APIGateway
    from ante.trade.fill_applier import FillApplier

logger = logging.getLogger(__name__)

_INSUFFICIENT_HOLDINGS_REASON = "virtual_insufficient_holdings"
_RECORD_FAILED_REASON = "virtual_fill_record_failed"
_EXECUTION_FAILED_REASON = "virtual_execution_failed"
_EXECUTION_CUT_REASON = "virtual_execution_interrupted"


def _is_valid_market_price(x: object) -> bool:
    """불리언이 아닌 유한한 수이고 0보다 큰지 — 예외 무전파."""
    if isinstance(x, bool) or not isinstance(x, int | float):
        return False
    try:
        return math.isfinite(x) and x > 0
    except (OverflowError, TypeError, ValueError):
        return False


def _account_fees(account: Any) -> CommissionInfo | None:
    """그 계좌의 두 수수료율. 하나라도 셈할 수 없는 값이면 None."""
    for name in ("buy_commission_rate", "sell_commission_rate"):
        if not is_usable_rate(getattr(account, name, None)):
            return None
    return CommissionInfo(
        buy_commission_rate=float(account.buy_commission_rate),
        sell_commission_rate=float(account.sell_commission_rate),
    )


class VirtualPortfolioView(LivePortfolioView):
    """Virtual 계좌 봇용 PortfolioView. live 와 같이 Treasury + Trade 경유.

    가상 체결도 ``FillApplier.apply_direct_fill`` 이 positions 표에, Treasury 가
    봇 예산에 정산하므로 재시작·재조립 뒤에도 같은 값을 본다.
    """


class VirtualOrderView(OrderView):
    """Virtual 계좌 봇용 OrderView. 가상 주문은 즉시 체결되므로 늘 빈 목록."""

    def get_open_orders(self, bot_id: str) -> list[dict[str, Any]]:
        """미체결 주문 목록 조회 (즉시 체결이라 늘 빈 목록)."""
        return []


class VirtualExecutor:
    """Virtual 계좌 봇의 주문을 가상 체결하는 실행기.

    EventBus에서 OrderApprovedEvent를 구독하여 virtual 계좌 봇의 주문만 처리한다.
    RuleEngine → Treasury 파이프라인을 거친 승인된 주문만 체결한다.
    """

    def __init__(
        self,
        eventbus: EventBus,
        gateway: APIGateway | None = None,
        slippage_rate: float = 0.0,
        runtime_readiness: RuntimeReadinessRegistry | None = None,
        account_service: AccountService | None = None,
        fill_applier: FillApplier | None = None,
    ) -> None:
        self._eventbus = eventbus
        self._gateway = gateway
        self._slippage_rate = slippage_rate
        self._bot_ids: set[str] = set()
        self._bot_configs: dict[str, Any] = {}
        self._runtime_readiness = runtime_readiness
        self._account_service = account_service
        self._fill_applier = fill_applier

    def register_bot(self, bot_id: str) -> None:
        """Virtual 계좌 봇을 체결 대상으로 등록."""
        self._bot_ids.add(bot_id)
        logger.info("VirtualExecutor: 봇 등록 %s", bot_id)

    def unregister_bot(self, bot_id: str) -> None:
        """Virtual 계좌 봇 등록 해제."""
        self._bot_ids.discard(bot_id)
        logger.info("VirtualExecutor: 봇 해제 %s", bot_id)

    _ORDER_APPROVED_PRIORITY = 60

    def subscribe(self) -> None:
        """EventBus에 OrderApprovedEvent 구독.

        priority 는 ``_ORDER_APPROVED_PRIORITY``(=60)로 APIGateway(=50)보다
        높게 둔다 — 구독 삽입 순서와 무관하게 gateway 보다 먼저 실행돼
        ``_virtual_handled`` 마커를 set 한다(위 invariant 주석 참조).
        """
        self._eventbus.subscribe(
            OrderApprovedEvent,
            self._on_order_approved,
            priority=self._ORDER_APPROVED_PRIORITY,
        )
        logger.info("VirtualExecutor 구독 완료")

    async def _fetch_account(self, account_id: str) -> tuple[Any | None, bool]:
        """계좌 메타 조회 — ``(account, fetch_failed)``(서비스 미주입은 미조회)."""
        if self._account_service is None:
            return None, False
        try:
            return await self._account_service.get(account_id), False
        except Exception:
            return None, True

    async def _gate_blocked_reason(
        self, account_id: str, fetched: Any | None, *, fetch_failed: bool
    ) -> str | None:
        """G9 + G7 backstop — virtual 경로 최종 차단 사유 토큰(fail-closed)."""
        from ante.account.gate import (
            account_status_block_reason,
            active_trading_blocked,
            derive_account_status,
        )

        if self._runtime_readiness is None or self._account_service is None:
            return ACCOUNT_NOT_READY_REASON

        status_reason = account_status_block_reason(
            derive_account_status(
                self._account_service, fetched, fetch_failed=fetch_failed
            )
        )
        if status_reason is not None:
            return status_reason

        broker_type = getattr(fetched, "broker_type", None)
        trading_mode = getattr(fetched, "trading_mode", None)
        if not isinstance(broker_type, str) or trading_mode is None:
            return ACCOUNT_NOT_READY_REASON
        if active_trading_blocked(
            self._runtime_readiness,
            account_id,
            broker_type=broker_type,
            trading_mode=trading_mode,
        ):
            return ACCOUNT_NOT_READY_REASON
        return None

    async def _fail_order(
        self, event: OrderApprovedEvent, ending: Ending, *, error_message: str
    ) -> None:
        """virtual 주문을 OrderFailedEvent 로 종결한다(fill 금지)."""
        from ante.account.gate import (
            ACCOUNT_STATUS_UNAVAILABLE_REASON,
            ACCOUNT_SUSPENDED_REASON,
            build_not_ready_notification,
            is_liquidation_reason,
        )

        gate_reasons = (
            ACCOUNT_NOT_READY_REASON,
            ACCOUNT_SUSPENDED_REASON,
            ACCOUNT_STATUS_UNAVAILABLE_REASON,
        )
        is_gate_block = error_message in gate_reasons
        told = await ending.tell(
            OrderFailedEvent(
                account_id=event.account_id,
                order_id=event.order_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                side=event.side,
                quantity=event.quantity,
                price=event.price or 0.0,
                order_type=event.order_type,
                error_message=error_message,
                error_code=(error_message if is_gate_block else ""),
                exchange=event.exchange,
            )
        )
        if told and is_gate_block:
            await self._eventbus.publish(
                build_not_ready_notification(
                    account_id=event.account_id,
                    reason=error_message,
                    side=getattr(event, "side", ""),
                    is_liquidation=is_liquidation_reason(getattr(event, "reason", "")),
                )
            )

    async def _refuse_order(
        self, event: OrderApprovedEvent, ending: Ending, error: BaseException
    ) -> None:
        """끝 없이 나온 주문을 끝낸다 — 제 것임을 확인하기 전의 예외면 돌려준다."""
        reason = _EXECUTION_FAILED_REASON
        if isinstance(error, asyncio.CancelledError):
            reason = ending.work or _EXECUTION_CUT_REASON
        elif not getattr(event, "_virtual_handled", False):
            ending.leave()
            return
        await self._fail_order(event, ending, error_message=reason)

    @always_ends(OrderApprovedEvent, _refuse_order)
    async def _on_order_approved(
        self, event: OrderApprovedEvent, ending: Ending
    ) -> None:
        """OrderApprovedEvent 처리. virtual 계좌 봇의 주문만 처리."""
        if event.bot_id not in self._bot_ids:
            ending.leave()
            return

        fetched, fetch_failed = await self._fetch_account(event.account_id)
        if getattr(fetched, "trading_mode", None) == TradingMode.LIVE:
            logger.warning(
                "VirtualExecutor: 실전 계좌의 주문은 가상 체결하지 않는다 — "
                "게이트웨이가 처리 (account=%s, bot=%s, order_id=%s)",
                event.account_id,
                event.bot_id,
                event.order_id,
            )
            ending.leave()
            return

        object.__setattr__(event, "_virtual_handled", True)

        order_id = event.order_id
        account_id = event.account_id
        symbol = event.symbol
        side = event.side
        quantity = event.quantity
        order_type = event.order_type

        broker_type = getattr(fetched, "broker_type", None)
        virtual = getattr(fetched, "trading_mode", None) == TradingMode.VIRTUAL
        accepted: frozenset[str] | None = None
        if virtual and isinstance(broker_type, str):
            try:
                accepted = account_order_types(
                    broker_type,
                    getattr(fetched, "broker_config", None),
                    TradingMode.VIRTUAL,
                )
            except Exception:
                logger.exception(
                    "Virtual 받는 주문 유형 미상 — 주문 실패 종결 "
                    "(account=%s, order_id=%s)",
                    account_id,
                    order_id,
                )
        if accepted is not None and not (
            isinstance(order_type, str) and order_type in accepted
        ):
            await self._fail_order(
                event, ending, error_message="virtual_order_type_not_accepted"
            )
            return

        blocked_reason = await self._gate_blocked_reason(
            account_id, fetched, fetch_failed=fetch_failed
        )
        if blocked_reason is None and accepted is None:
            blocked_reason = ACCOUNT_NOT_READY_REASON
        if blocked_reason is not None:
            await self._fail_order(event, ending, error_message=blocked_reason)
            return

        fees = _account_fees(fetched)
        if fees is None:
            logger.warning(
                "Virtual 수수료율이 유한한 0 이상의 수가 아님 — 주문 실패 종결 "
                "(account=%s, order_id=%s, buy=%r, sell=%r)",
                account_id,
                order_id,
                getattr(fetched, "buy_commission_rate", None),
                getattr(fetched, "sell_commission_rate", None),
            )
            await self._fail_order(
                event, ending, error_message="virtual_commission_rate_invalid"
            )
            return

        if order_type == "limit" and event.price is not None:
            fill_price = event.price
        else:
            current_price: float | None = None
            if self._gateway:
                try:
                    current_price = await self._gateway.get_current_price(
                        symbol, account_id=account_id
                    )
                except Exception:
                    logger.warning("현재가 조회 실패: %s — 주문 실패 종결", symbol)
                    current_price = None
            elif event.price is not None:
                current_price = event.price

            if current_price is None or not _is_valid_market_price(current_price):
                logger.error(
                    "Virtual 시장가 체결가 미상 — 0원 체결 금지, 주문 실패 종결 "
                    "(order_id=%s, symbol=%s)",
                    order_id,
                    symbol,
                )
                await self._fail_order(
                    event, ending, error_message="virtual_market_price_unavailable"
                )
                return

            if self._slippage_rate > 0:
                if side == "buy":
                    fill_price = current_price * (1 + self._slippage_rate)
                else:
                    fill_price = current_price * (1 - self._slippage_rate)
            else:
                fill_price = current_price

        trade_amount = fill_price * quantity
        commission = fees.calculate(side, trade_amount)
        filled = OrderFilledEvent(
            order_id=order_id,
            broker_order_id=f"virtual-{order_id[:8]}",
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            account_id=account_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=fill_price,
            commission=commission,
            order_type=order_type,
            timestamp=clock.now(UTC),
            exchange=event.exchange,
        )
        if self._fill_applier is None:
            logger.warning(
                "VirtualExecutor: fill_applier 미주입 — 가상 체결을 trades·positions에 "
                "기록하지 않는다 (order_id=%s)",
                order_id,
            )
            await ending.tell(filled)
        elif not await self._deliver(self._fill_applier, event, filled, ending):
            return
        logger.info(
            "Virtual 체결: %s %s %s qty=%s price=%s commission=%s",
            event.bot_id,
            side,
            symbol,
            quantity,
            fill_price,
            commission,
        )

    async def _deliver(
        self,
        applier: FillApplier,
        event: OrderApprovedEvent,
        filled: OrderFilledEvent,
        ending: Ending,
    ) -> bool:
        """체결을 기록하고 그 자리에서 발행한다. 기록하지 못하면 종결하고 거짓."""
        order_id = filled.order_id
        with applier.direct_delivery(order_id, filled.quantity) as key:
            try:
                recorded = await applier.apply_direct_fill(
                    account_id=filled.account_id,
                    order_id=order_id,
                    bot_id=filled.bot_id,
                    strategy_id=filled.strategy_id,
                    symbol=filled.symbol,
                    side=filled.side,
                    quantity=filled.quantity,
                    price=filled.price,
                    commission=filled.commission,
                    order_type=filled.order_type,
                    exchange=filled.exchange,
                    timestamp=filled.timestamp,
                )
            except applier.InsufficientHoldingsError:
                logger.warning(
                    "Virtual 매도 보유 초과 — 주문 실패 종결 (order_id=%s)", order_id
                )
                await self._fail_order(
                    event, ending, error_message=_INSUFFICIENT_HOLDINGS_REASON
                )
                return False
            except Exception:
                logger.exception(
                    "Virtual 체결 기록 실패 — 주문 실패 종결 (order_id=%s)", order_id
                )
                await self._fail_order(
                    event, ending, error_message=_RECORD_FAILED_REASON
                )
                return False
            except asyncio.CancelledError as cut:
                if cut.__cause__ is None:
                    ending.settled()
                elif isinstance(cut.__cause__, applier.InsufficientHoldingsError):
                    ending.work = _INSUFFICIENT_HOLDINGS_REASON
                else:
                    ending.work = _RECORD_FAILED_REASON
                raise
            ending.settled()
            if not recorded:
                logger.warning(
                    "Virtual 체결 중복 — 발행 생략 (order_id=%s)",
                    order_id,
                )
                return False
            await applier.publish_direct(replace(filled, fill_dedup_key=key))
        return True
