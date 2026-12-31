"""APIGateway — 증권사 API 호출 중앙 관리."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Protocol

from ante.account.gate import (
    ACCOUNT_NOT_READY_REASON,
    ACCOUNT_STATUS_UNAVAILABLE_REASON,
    ACCOUNT_SUSPENDED_REASON,
)
from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    BrokerError,
    CancelUnconfirmedError,
    ModifyNotAppliedError,
    ModifyOrgnoUnavailableError,
)
from ante.broker.models import StopLimitTerms
from ante.broker.order_types import cancels_past_breaker
from ante.core.notice_interval import NOTICE_INTERVAL_HOURS, NoticeInterval
from ante.core.request_line import order_place
from ante.core.uncancelled import run_to_end
from ante.eventbus.ending import Ending, always_ends
from ante.eventbus.events import (
    NotificationEvent,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
    OrderSubmittedEvent,
)
from ante.gateway.cache import ResponseCache
from ante.gateway.cancel_confirm import UNCONFIRMED, CancelConfirm
from ante.gateway.rate_limiter import RateLimitConfig, RateLimiter

if TYPE_CHECKING:
    from ante.account.readiness import RuntimeReadinessRegistry
    from ante.account.service import AccountService
    from ante.broker.base import BrokerAdapter
    from ante.eventbus.bus import EventBus
    from ante.trade.order_tracker import OrderTrackerRecord

logger = logging.getLogger(__name__)

_NOTIFY_REASON_MAX = 200
_BOT_DELETED_REASON = "bot_deleted"
_BOT_STOPPED_REASON = "bot_stopped"
_NOT_PREPARED = "order_not_prepared"
_NOT_RECORDED = "submission_not_recorded"
_NOT_RECORDED_REASON = "보내기 전에 제출을 적지 못해 매수를 내지 않았습니다"
_TOLD_REASONS = frozenset(
    {
        ACCOUNT_NOT_READY_REASON,
        ACCOUNT_STATUS_UNAVAILABLE_REASON,
        ACCOUNT_SUSPENDED_REASON,
        ORDER_OUTCOME_UNKNOWN,
        _BOT_DELETED_REASON,
        _NOT_RECORDED,
    }
)
"제 알림이 따로 있는 주문 실패의 오류 코드."
_SUBMIT_TOLD_PRIORITY = 1
_SUBMIT_CANCELLED_REASON = (
    "증권사 주문 제출 도중에 처리가 취소되었습니다(봇 정지·서버 종료 등)"
)
_UNSENT_CANCELLED_REASON = (
    "증권사로 보내기 전에 처리가 취소되었습니다(봇 정지·서버 종료 등)"
)
_CANCEL_CUT_REASON = (
    "취소 요청의 처리가 도중에 끊겼습니다(봇 정지·서버 종료 등) — 취소됐을 수도, "
    "아닐 수도 있습니다. 열린 주문을 확인하세요"
)
_MODIFY_CUT_REASON = "modify_interrupted"
_MODIFY_UNKNOWN_REASON = "modify_outcome_unknown"
_VIRTUAL_NOT_HANDLED_REASON = "virtual_order_not_handled"


class BotGate(Protocol):
    """봇의 것이 증권사로 나가기 직전에 묻는 관문."""

    def refuses(
        self, bot_id: str, departure: Literal["submit", "modify"], run: object = None
    ) -> bool:
        """그 봇의 것을 내지 않아야 하면 참. ``run`` 을 주면 그 뒤에 멈췄는지도 본다."""
        ...

    def running(self, bot_id: str) -> object:
        """그 봇의 멈추지 않은 실행."""
        ...

    def moment(self, bot_id: str) -> object:
        """그 봇의 지금의 때. ``run`` 으로 주면 그때와 지금이 같은지 본다."""
        ...


@dataclass(eq=False, slots=True)
class _Submit:
    """제출의 호출 하나.

    ``told`` 는 그 호출이 끝을 알리려고 낸 이벤트다. ``handed`` 는 증권사에 넘겼고
    ``answered`` 는 증권사가 답했다는 표지다. ``refused`` 는 증권사의 분명한 거부이고
    ``number`` 는 받은 주문번호, ``recorded`` 는 보내기 전에 적었다는 표지, ``closing``
    은 제출의 기록을 끝내는 태스크, ``run`` 은 매수가 기다리기 앞에 돌던 실행이다.
    ``moment`` 는 그때의 봇의 때이고, 준비가 기다렸으면 ``run`` 의 자리에 넘긴다.
    """

    bot_id: str
    order_id: str = ""
    told: object = None
    handed: bool = False
    answered: bool = False
    refused: bool = False
    number: str | None = None
    recorded: bool = False
    closing: asyncio.Task[None] | None = None
    run: object = None
    moment: object = None

    @property
    def alive(self) -> bool:
        """증권사에 있을 수 있는가. 넘긴 뒤에는 분명한 거부만 아니다."""
        return self.handed and not self.refused


@dataclass(slots=True)
class _Modify:
    """정정 하나. ``number`` 는 적기를 마친 정정이 보낼 번호이고, ``doubtful`` 은
    증권사에 넘겨 정정이 들어갔는지 모른다는 표지다."""

    number: str | None = None
    doubtful: bool = False

    def departing(self) -> str:
        """증권사에 넘기는 번호. 이때부터 들어갔는지 모른다."""
        assert self.number is not None
        self.doubtful = True
        return self.number


def _code_span(value: object, limit: int = _NOTIFY_REASON_MAX) -> str:
    """값을 백틱을 지우고 길이를 줄여 Markdown 코드 스팬으로 감싼다."""
    text = str(value).replace("`", "")
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"`{text}`"


def _api_error(reason: str, error_code: str) -> APIError:
    """사유와 오류 코드를 담은 게이트웨이의 거부."""
    return APIError(reason, error_code=error_code)


def _error_code(error: BaseException) -> str:
    """증권사와 게이트웨이의 거부가 담은 오류 코드(다른 예외는 빈 글)."""
    return error.error_code if isinstance(error, APIError) else ""


def _order_number(answer: object) -> str:
    """증권사가 답한 주문번호. 글이 아니거나 비었으면 접수 여부 미상이다."""
    if not isinstance(answer, str) or not answer.strip():
        raise _api_error(
            "증권사의 답에서 주문번호를 읽지 못했습니다", ORDER_OUTCOME_UNKNOWN
        )
    return answer


def _clearly_refused(error: Exception) -> bool:
    """증권사를 부른 뒤의 예외가 분명한 거부인가. 모르는 예외는 거부가 아니다."""
    return isinstance(error, BrokerError) and (
        _error_code(error) != ORDER_OUTCOME_UNKNOWN
    )


def _refused(error: Exception) -> bool:
    """봇의 관문의 거부이면 참이다."""
    code = getattr(error, "error_code", "")
    return code in (_BOT_DELETED_REASON, _BOT_STOPPED_REASON)


def _drop_refused(ledger: ExitStack[bool | None], error: Exception) -> None:
    """봇의 관문이 거부한 주문은 제출 중이 아니므로 장부에서 바로 뺀다."""
    if _refused(error):
        ledger.close()


def _log_failure(what: str, order_id: str, error: Exception) -> None:
    """실패를 오류 로그로 남긴다 — 봇의 관문의 거부와 준비의 실패는 경고다."""
    expected = _refused(error) or _error_code(error) == _NOT_PREPARED
    level = logging.WARNING if expected else logging.ERROR
    logger.log(level, "%s: %s — %s", what, order_id, error)


@contextmanager
def _logging_failure(what: str, order_id: str) -> Iterator[None]:
    """안의 예외를 오류 로그로만 남긴다(취소는 그대로 올린다)."""
    try:
        yield
    except Exception:
        logger.exception("%s: %s", what, order_id)


def _refused_order_message(event: OrderApprovedEvent) -> str:
    """봇의 관문이 막은 주문의 알림의 본문 — 매도이면 포지션이 남았음을 적는다."""
    side = "매수" if event.side == "buy" else "매도"
    lines = [
        f"봇 {_code_span(event.bot_id)}",
        f"{side} {_code_span(event.symbol)} {event.quantity:g}주",
    ]
    if event.side != "buy":
        lines.append("포지션이 남아 있습니다 — 직접 확인하세요")
    return "\n".join(lines)


def _stop_limit_failed_message(event: OrderApprovedEvent, reason: str) -> str:
    """내지 못한 스톱지정가의 알림의 본문 — 매도이면 손절이 없음을 적는다."""
    selling = event.side != "buy"
    lines = [
        f"계좌 {_code_span(event.account_id)} · 봇 {_code_span(event.bot_id)}",
        f"{'매도' if selling else '매수'} {_code_span(event.symbol)} "
        f"{event.quantity:g}주",
    ]
    if selling:
        lines.append("손절이 걸리지 않았습니다 — 직접 확인하세요")
    lines.append(f"사유: {_code_span(reason)}")
    lines.append(
        f"같은 주문의 실패는 {NOTICE_INTERVAL_HOURS}시간 동안 다시 알리지 않습니다."
    )
    return "\n".join(lines)


def _outcome_unknown_message(event: OrderApprovedEvent, reason: str) -> str:
    """접수 여부를 모르는 주문의 알림의 본문 — 스톱지정가면 발동할 수 있음을 더한다."""
    lines = [
        f"계좌 {_code_span(event.account_id)} · 봇 {_code_span(event.bot_id)} · "
        f"주문 {_code_span(event.order_id)}",
        f"{'매수' if event.side == 'buy' else '매도'} {_code_span(event.symbol)} "
        f"{event.quantity:g}주",
        "증권사 응답으로 접수 여부를 확인하지 못해 다시 보내지 않았습니다. "
        "증권사의 미체결·당일 주문 내역에서 접수 여부를 확인하세요.",
    ]
    if event.order_type == "stop_limit":
        lines.append("접수됐으면 장이 끝날 때까지 발동할 수 있습니다.")
    if event.side == "buy":
        lines.append("이 주문의 예약은 끝이 정해질 때까지 묶입니다.")
    lines.append(f"사유: {_code_span(reason)}")
    return "\n".join(lines)


def _untracked_message(submitted: OrderSubmittedEvent) -> str:
    """추적 기록을 확인하지 못한 주문의 알림의 본문."""
    side = "매수" if submitted.side == "buy" else "매도"
    return "\n".join(
        [
            f"계좌 {_code_span(submitted.account_id)} · "
            f"봇 {_code_span(submitted.bot_id)} · "
            f"주문 {_code_span(submitted.order_id)} · "
            f"주문번호 {_code_span(submitted.broker_order_id)}",
            f"{side} {_code_span(submitted.symbol)} {submitted.quantity:g}주",
            "증권사에 접수됐지만 추적 기록을 확인하지 못했습니다. 봇을 멈춰도 "
            "취소되지 않을 수 있습니다 — 증권사에서 직접 확인하세요.",
        ]
    )


def _unrecorded_message(event: OrderApprovedEvent) -> str:
    """보내기 전에 적지 못한 주문의 알림의 본문 — 매수는 내지 않았고 매도는 냈다."""
    lines = [
        f"계좌 {_code_span(event.account_id)} · 봇 {_code_span(event.bot_id)} · "
        f"주문 {_code_span(event.order_id)}",
        f"{'매수' if event.side == 'buy' else '매도'} {_code_span(event.symbol)} "
        f"{event.quantity:g}주",
    ]
    if event.side == "buy":
        lines.append("제출을 저장하지 못해 매수를 내지 않았습니다.")
    else:
        lines.append(
            "제출을 저장하지 못한 채 매도를 증권사로 보냈습니다. 증권사의 주문 "
            "내역에서 확인하세요."
        )
    return "\n".join(lines)


def _log_submitted(
    bot_id: str,
    side: str,
    symbol: str,
    quantity: float,
    broker_order_id: str,
    account_id: str,
) -> None:
    """증권사가 주문번호를 돌려준 주문을 정보 로그로 남긴다."""
    logger.info(
        "주문 제출: %s %s %s %.0f주 → %s (account=%s)",
        bot_id,
        side,
        symbol,
        quantity,
        broker_order_id,
        account_id,
    )


class APIGateway:
    """증권사 API 호출 중앙 관리.

    AccountService를 통해 계좌별 BrokerAdapter를 라우팅한다.
    - 계좌별 독립 Rate limit 준수
    - 계좌별 네임스페이스 캐시 (시세, 잔고 등)
    - EventBus 이벤트 기반 주문 처리
    """

    def __init__(
        self,
        account_service: AccountService,
        eventbus: EventBus,
        rate_config: RateLimitConfig | None = None,
        order_tracker: Any | None = None,
        runtime_readiness: RuntimeReadinessRegistry | None = None,
        bot_gate: BotGate | None = None,
    ) -> None:
        self._account_service = account_service
        self._eventbus = eventbus
        self._default_rate_config = rate_config or RateLimitConfig(
            max_requests=3, window_seconds=1
        )
        self._rate_limiters: dict[str, RateLimiter] = {}
        self._cache = ResponseCache()
        self._running = False
        self._order_tracker = order_tracker
        self._runtime_readiness = runtime_readiness
        self._bot_gate = bot_gate
        self._submits: set[_Submit] = set()
        self._modifies: dict[str, _Modify] = {}
        self._stop_failures_told = NoticeInterval()
        self._confirm = CancelConfirm(order_tracker, self._get_broker)

    @property
    def cancel_confirm(self) -> CancelConfirm:
        """보낸 취소의 확인."""
        return self._confirm

    async def _get_broker(self, account_id: str) -> BrokerAdapter:
        """AccountService에서 브로커 인스턴스를 획득한다."""
        return await self._account_service.get_broker(account_id)

    async def _get_account(self, account_id: str) -> tuple[Any | None, bool]:
        """account_id 의 Account 메타 조회 — ``(account, fetch_failed)`` 반환."""
        get = getattr(self._account_service, "get", None)
        if get is None:
            return None, False
        try:
            return await get(account_id), False
        except Exception:
            return None, True

    def _ask_bot_gate(
        self, bot_id: str, departure: Literal["submit", "modify"], run: object = None
    ) -> None:
        """그 봇의 것을 내지 않아야 하면 예외를 올린다 — 뒤에 기다림 없이 바로 낸다."""
        gate = self._bot_gate
        if gate is not None and gate.refuses(bot_id, departure, run):
            stopped = run is not None and not gate.refuses(bot_id, departure)
            reason = _BOT_STOPPED_REASON if stopped else _BOT_DELETED_REASON
            raise _api_error(reason, reason)

    @contextmanager
    def _submitting(self, submit: _Submit) -> Iterator[None]:
        """제출 하나를 장부에 적고 나갈 때 지운다 — 곧바로 ``_place`` 를 부른다."""
        self._submits.add(submit)
        try:
            yield
        finally:
            self._submits.discard(submit)

    def _on_submit_told(self, event: object) -> None:
        """추적기와 자금이 그 이벤트를 처리한 뒤, 그것을 낸 호출을 장부에서 뺀다."""
        for submit in [s for s in self._submits if s.told is event]:
            self._finish_sending(submit, told=True)
            self._submits.discard(submit)

    def _finish_sending(self, submit: _Submit, *, told: bool = False) -> None:
        """보내기를 마친 주문을 통보가 전략에 닿기 앞에 모름이나 끝으로 옮긴다."""
        if self._order_tracker is not None:
            self._order_tracker.submissions.finish(
                submit.order_id, alive=submit.alive, number=submit.number, told=told
            )

    def pending_submits(self, bot_id: str) -> list[str]:
        """제출을 시작해 추적 기록이나 실패의 처리가 끝나지 않은 그 봇의 주문 ID.

        호출마다 하나이다. 그 처리가 끝나 전략에 알리는 동안은 들지 않는다.
        """
        return [s.order_id for s in self._submits if s.bot_id == bot_id]

    async def _account_status_block(
        self, account_id: str, *, side: str
    ) -> tuple[str, NotificationEvent] | None:
        """정정의 직전 계좌 상태 재확인 — 막으면 사유와 알림."""
        from ante.account.gate import (
            account_status_block_reason,
            build_not_ready_notification,
            derive_account_status,
        )

        account, fetch_failed = await self._get_account(account_id)
        reason = account_status_block_reason(
            derive_account_status(
                self._account_service, account, fetch_failed=fetch_failed
            )
        )
        if reason is None:
            return None
        return reason, build_not_ready_notification(
            account_id=account_id, reason=reason, side=side
        )

    async def _readiness_gate(self, account_id: str, *, side: object) -> None:
        """계층3 active-order gate — ``broker.place_order`` **직전** 단일 재확인."""
        from ante.account.gate import (
            ACCOUNT_NOT_READY_REASON,
            ACCOUNT_STATUS_UNAVAILABLE_REASON,
            ACCOUNT_SUSPENDED_REASON,
            account_status_block_reason,
            active_trading_blocked,
            build_not_ready_notification,
            derive_account_status,
            not_ready_reason,
        )
        from ante.account.models import TradingMode

        account, fetch_failed = await self._get_account(account_id)

        reason = account_status_block_reason(
            derive_account_status(
                self._account_service, account, fetch_failed=fetch_failed
            )
        )

        if reason is None:
            broker_type = getattr(account, "broker_type", "")
            trading_mode = getattr(account, "trading_mode", None)
            if not isinstance(broker_type, str) or trading_mode is None:
                reason = f"{ACCOUNT_NOT_READY_REASON}: account_metadata_unavailable"
            elif trading_mode != TradingMode.LIVE:
                reason = f"{ACCOUNT_NOT_READY_REASON}: non_live_broker_call_blocked"
            elif active_trading_blocked(
                self._runtime_readiness,
                account_id,
                broker_type=broker_type,
                trading_mode=trading_mode,
            ):
                reason = not_ready_reason(
                    self._runtime_readiness,
                    account_id,
                    broker_type=broker_type,
                    trading_mode=trading_mode,
                )

        if reason is None:
            return
        await self._eventbus.publish(
            build_not_ready_notification(
                account_id=account_id,
                reason=reason,
                side=side,
                is_liquidation=False,
            )
        )
        error_code = (
            reason
            if reason in (ACCOUNT_SUSPENDED_REASON, ACCOUNT_STATUS_UNAVAILABLE_REASON)
            else ACCOUNT_NOT_READY_REASON
        )
        raise _api_error(reason, error_code)

    def _get_rate_limiter(self, account_id: str) -> RateLimiter:
        """계좌별 독립 Rate Limiter를 반환한다."""
        if account_id not in self._rate_limiters:
            self._rate_limiters[account_id] = RateLimiter(self._default_rate_config)
        return self._rate_limiters[account_id]

    def start(self) -> None:
        """이벤트 구독 시작."""
        self._subscribe_events()
        self._running = True
        logger.info("APIGateway 시작")

    def stop(self) -> None:
        """중지."""
        self._running = False
        logger.info("APIGateway 중지")

    async def close(self) -> None:
        """확인을 기다리는 취소를 모두 끝낸다. 버스와 DB를 닫기 전에 부른다."""
        await self._confirm.close()

    def _subscribe_events(self) -> None:
        """EventBus 이벤트 구독."""
        self._eventbus.subscribe(
            OrderApprovedEvent, self._on_order_approved, priority=50
        )
        self._eventbus.subscribe(OrderCancelEvent, self._on_order_cancel, priority=50)
        self._eventbus.subscribe(OrderModifyEvent, self._on_order_modify, priority=50)
        self._eventbus.subscribe(OrderFilledEvent, self._on_order_filled)
        self._eventbus.subscribe(
            OrderSubmittedEvent, self._on_submit_told, priority=_SUBMIT_TOLD_PRIORITY
        )
        self._eventbus.subscribe(
            OrderFailedEvent, self._on_submit_told, priority=_SUBMIT_TOLD_PRIORITY
        )

    async def get_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1d",
        limit: int = 100,
        *,
        exchange: str,
        account_id: str,
    ) -> list[dict[str, Any]]:
        """과거 봉 데이터 조회 (캐시 우선).

        OHLCV 캐시 키는 exchange 기반을 유지한다 (동일 거래소 데이터 공유).
        BrokerAdapter.get_ohlcv()가 미구현이면 빈 리스트를 반환한다.

        ``account_id`` 는 broker 라우팅과 rate limiter
        bucket 결정에 사용되므로 fallback 금지 (``require_account_id``).
        """
        from ante.account.scoping import require_account_id

        require_account_id(account_id, context="gateway.get_ohlcv")

        cache_key = f"ohlcv:{exchange}:{symbol}:{timeframe}:{limit}"
        cached: list[dict[str, Any]] | None = self._cache.get(cache_key)
        if cached is not None:
            return cached

        rate_limiter = self._get_rate_limiter(account_id)
        await rate_limiter.acquire()
        broker = await self._get_broker(account_id)
        get_ohlcv = getattr(broker, "get_ohlcv", None)
        if get_ohlcv is None:
            return []
        data: list[dict[str, Any]] = await get_ohlcv(
            symbol, timeframe=timeframe, limit=limit
        )
        self._cache.set(cache_key, data, ttl=60)
        return data

    async def get_current_price(self, symbol: str, *, account_id: str) -> float:
        """현재가 조회 (캐시 우선). account_id로 브로커 라우팅.

        ``account_id`` required (``require_account_id``).
        """
        from ante.account.scoping import require_account_id

        require_account_id(account_id, context="gateway.get_current_price")

        cache_key = f"{account_id}:price:{symbol}"
        cached: float | None = self._cache.get(cache_key)
        if cached is not None:
            return cached

        rate_limiter = self._get_rate_limiter(account_id)
        await rate_limiter.acquire()
        broker = await self._get_broker(account_id)
        price = await broker.get_current_price(symbol)
        self._cache.set(cache_key, price, ttl=5)
        return price

    async def get_positions(self, *, account_id: str) -> list[dict[str, Any]]:
        """포지션 조회 (캐시 우선). account_id로 브로커 라우팅.

        ``account_id`` required (``require_account_id``).
        """
        from ante.account.scoping import require_account_id

        require_account_id(account_id, context="gateway.get_positions")

        cache_key = f"{account_id}:positions"
        cached: list[dict[str, Any]] | None = self._cache.get(cache_key)
        if cached is not None:
            return cached

        rate_limiter = self._get_rate_limiter(account_id)
        await rate_limiter.acquire()
        broker = await self._get_broker(account_id)
        positions = await broker.get_positions()
        self._cache.set(cache_key, positions, ttl=30)
        return positions

    async def get_account_balance(self, *, account_id: str) -> dict[str, float]:
        """잔고 조회 (캐시 우선). account_id로 브로커 라우팅.

        ``account_id`` required (``require_account_id``).
        """
        from ante.account.scoping import require_account_id

        require_account_id(account_id, context="gateway.get_account_balance")

        cache_key = f"{account_id}:balance"
        cached: dict[str, float] | None = self._cache.get(cache_key)
        if cached is not None:
            return cached

        rate_limiter = self._get_rate_limiter(account_id)
        await rate_limiter.acquire()
        broker = await self._get_broker(account_id)
        balance = await broker.get_account_balance()
        self._cache.set(cache_key, balance, ttl=30)
        return balance

    async def _place(
        self,
        broker: BrokerAdapter,
        submit: _Submit,
        *,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str,
        price: float | None,
        stop_price: float | None,
    ) -> str:
        """봇의 관문에 묻고 곧바로 증권사에 넘기는 하나뿐인 자리."""
        stop = {"stop_price": stop_price} if order_type == "stop_limit" else {}
        self._ask_bot_gate(submit.bot_id, "submit", submit.run)
        submit.handed = True
        return await broker.place_order(
            symbol=symbol,
            side=side,
            quantity=quantity,
            order_type=order_type,
            price=price,
            **stop,
        )

    async def _prepare_submit(
        self, event: OrderApprovedEvent, submit: _Submit
    ) -> BrokerAdapter:
        """한도 대기·브로커 획득·보낼 준비·적기·계좌 관문을 거친 브로커를 준다."""
        from ante.account.scoping import require_account_id

        account_id = event.account_id
        require_account_id(account_id, context="gateway.submit_order")

        rate_limiter = self._get_rate_limiter(account_id)
        with order_place():
            await rate_limiter.acquire()
        broker = await self._get_broker(account_id)
        try:
            waited = await broker.prepare_order(event.symbol, event.side)
        except BrokerError as error:
            raise _api_error(str(error), _NOT_PREPARED) from error
        if waited is True and submit.moment is not None:
            submit.run = submit.moment
        submit.recorded = await self._record_submission(event)
        if not submit.recorded and event.side == "buy":
            raise _api_error(_NOT_RECORDED_REASON, _NOT_RECORDED)
        await self._readiness_gate(account_id, side=event.side)
        return broker

    async def _record_submission(self, event: OrderApprovedEvent) -> bool:
        """보내기 전에 제출을 적는다. 추적기가 없거나 적지 못하면 거짓이다."""
        with _logging_failure("제출을 적지 못함", event.order_id):
            if self._order_tracker is not None:
                return await self._order_tracker.record_submission(event) is True
        return False

    def _start_closing(self, event: OrderApprovedEvent, submit: _Submit) -> None:
        """제출의 기록의 지움이나 남김을 한 번 띄운다. 주문의 끝이 기다리지 않는다."""
        if submit.closing is None and self._order_tracker is not None:
            submit.closing = asyncio.create_task(
                self._order_tracker.submissions.close(
                    event.order_id, alive=submit.alive, number=submit.number
                )
            )

    async def _finish_closing(self, event: OrderApprovedEvent, submit: _Submit) -> None:
        """띄운 것을 끝까지 기다리고, 적지 못한 채 보낸 주문을 알린다."""
        try:
            if submit.closing is not None:
                await run_to_end(asyncio.wait({submit.closing}))
        finally:
            self._finish_sending(submit, told=True)
            if submit.handed and not submit.recorded:
                await self._tell_unrecorded(event)

    async def _tell_unrecorded(self, event: OrderApprovedEvent) -> None:
        """보내기 전에 적지 못한 주문을 알린다. 예외는 로그만."""
        with _logging_failure("적지 못한 제출의 알림 발행 실패", event.order_id):
            await self._eventbus.publish(
                NotificationEvent(
                    level="warning" if event.side == "buy" else "error",
                    title="보내기 전에 주문을 적지 못함 — 직접 확인 필요",
                    message=_unrecorded_message(event),
                    category="trade",
                )
            )

    async def cancel_order(
        self, order_id: str, *, account_id: str, retry: bool = False
    ) -> bool:
        """주문 취소. account_id로 브로커 라우팅. ``retry``면 한 번만 보내게 한다.

        취소 대상은 **내부 order_id** 로 들어오지만 BrokerAdapter 는
        broker_order_id(증권사 주문번호, KIS ``odno`` 등)를 요구한다.
        OrderTracker 로 ``order_id → broker_order_id`` 를 변환한 뒤 broker 에
        전달한다. 변환 불가/검증 실패 시 **fail-closed** 로 ``False`` 를 반환하고
        broker 를 호출하지 않는다. 지난 날의 주문이면 보내지 않고, 살아 있는 번호를
        모르는 채 보낸 취소가 성공했으면 취소됨으로 답하지 않고 ``APIError`` 다.
        """
        from ante.account.scoping import require_account_id

        require_account_id(account_id, context="gateway.cancel_order")

        if self._order_tracker is None:
            logger.error(
                "order_tracker 미주입 — broker_order_id 변환 불가, 취소 차단 "
                "(order_id=%s, account=%s)",
                order_id,
                account_id,
            )
            return False

        record = await self._order_tracker.get(order_id)
        if record is None:
            logger.warning(
                "취소 대상 주문 미발견 — broker_order_id 변환 불가, 취소 차단 "
                "(order_id=%s, account=%s)",
                order_id,
                account_id,
            )
            return False

        if record.account_id != account_id:
            logger.warning(
                "cross-account 취소 시도 차단 "
                "(order_id=%s, record.account=%s, 요청 account=%s)",
                order_id,
                record.account_id,
                account_id,
            )
            return False

        if self._order_tracker.is_past_day(record):
            logger.warning(
                "지난 날의 주문의 취소를 증권사에 보내지 않음 "
                "(order_id=%s, account=%s, submitted_date=%s)",
                order_id,
                account_id,
                record.submitted_date,
            )
            raise _api_error(
                "지난 날의 주문이라 증권사에 보내지 않았다 "
                f"(제출일 {record.submitted_date})",
                "",
            )

        if await self._skips_broker_submit(account_id):
            logger.warning(
                "실전이 아닌 계좌의 취소를 증권사에 보내지 않음 "
                "(order_id=%s, account=%s)",
                order_id,
                account_id,
            )
            return False

        alive = ""
        if self._unsure(record):
            record, alive = await self._ask_number(record)
        rate_limiter = self._get_rate_limiter(account_id)
        with order_place():
            await rate_limiter.acquire()
        broker = await self._get_broker(account_id)
        record = self._order_tracker.current(record)
        terms: dict[str, Any] = {"once": True} if retry else {}
        if cancels_past_breaker(record.order_type):
            terms["stop_limit"] = StopLimitTerms(record.order_price, record.stop_price)
        unsure = self._unsure(record) and record.broker_order_id != alive
        done = await broker.cancel_order(record.broker_order_id, **terms)
        if done is True and unsure:
            raise _api_error(
                "정정한 주문의 살아 있는 번호를 모르는 채 보낸 취소라 취소됨으로 적지 "
                f"않았다 (보낸 번호 {record.broker_order_id})",
                "",
            )
        return done

    def _unsure(self, record: OrderTrackerRecord) -> bool:
        """살아 있는 번호를 모르는지. 적기만 하고 아직 넘기지 않은 정정이면 안다."""
        modify = self._modifies.get(record.order_id)
        return record.number_unknown and (modify is None or modify.doubtful)

    async def _ask_number(
        self, record: OrderTrackerRecord
    ) -> tuple[OrderTrackerRecord, str]:
        """증권사에 물어 적은 뒤의 기록과, 살아 있다고 답한 번호(실패는 로그만)."""
        tracker = self._order_tracker
        assert tracker is not None
        with _logging_failure("정정한 주문의 번호를 묻지 못함", record.order_id):
            broker = await self._get_broker(record.account_id)
            since = tracker.unknown_since(record.order_id)
            answer = await broker.ask_living_orders(since)
            alive = await tracker.settle_numbers(
                record.account_id, answer, polled=False
            )
            now = await tracker.get(record.order_id) or record
            return now, alive.get(record.order_id, "")
        return record, ""

    async def _skips_broker_submit(self, account_id: str) -> bool:
        """실전이 아닌 것으로 확인된 계좌면 참이다. 새 주문과 취소와 정정이 묻는다."""
        from ante.account.models import TradingMode

        account, _ = await self._get_account(account_id)
        trading_mode = getattr(account, "trading_mode", None)
        return (
            isinstance(trading_mode, TradingMode) and trading_mode != TradingMode.LIVE
        )

    async def _check_tracked(self, submitted: OrderSubmittedEvent) -> None:
        """접수된 주문의 추적 기록을 한 번 읽고 없으면 알린다. 예외는 로그만."""
        record = None
        with _logging_failure("주문의 추적 기록 읽기 실패", submitted.order_id):
            if self._order_tracker is not None:
                record = await self._order_tracker.get(submitted.order_id)
        if record is not None:
            return
        logger.error("주문의 추적 기록이 없음: %s", submitted.order_id)
        with _logging_failure("추적 기록의 알림 발행 실패", submitted.order_id):
            await self._eventbus.publish(
                NotificationEvent(
                    level="error",
                    title="주문의 추적 기록이 없음 — 직접 확인 필요",
                    message=_untracked_message(submitted),
                    category="trade",
                )
            )
            self._told_unanswered(submitted.order_id)

    def _told_unanswered(self, order_id: str) -> None:
        """끝을 모르게 된 주문의 알림의 발행을 마쳤다. 폴이 6시간 뒤에 다시 알린다."""
        if self._order_tracker is not None:
            self._order_tracker.submissions.told(order_id)

    async def _tell_stop_limit_failed(
        self, event: OrderApprovedEvent, error_code: str, reason: str, *, lane: str
    ) -> None:
        """제 알림이 없는 실패의 스톱지정가를 알린다. 같은 것은 간격마다 한 번."""
        if event.order_type != "stop_limit" or error_code in _TOLD_REASONS:
            return
        if reason == _VIRTUAL_NOT_HANDLED_REASON:
            return
        key = (
            event.bot_id,
            event.strategy_id,
            event.symbol,
            event.side,
            error_code,
            lane,
        )
        with self._stop_failures_told.claim(key) as due:
            if due:
                await self._eventbus.publish(
                    NotificationEvent(
                        level="warning" if event.side == "buy" else "error",
                        title="스톱지정가를 내지 못함 — 직접 확인 필요",
                        message=_stop_limit_failed_message(event, reason),
                        category="trade",
                    )
                )

    async def _fail_order(
        self,
        event: OrderApprovedEvent,
        ending: Ending,
        error_code: str,
        reason: str,
        *,
        lane: str = "",
    ) -> None:
        """실패로 끝내고 까닭의 알림을 낸다. 알림의 간격은 ``lane`` 마다 잰다."""
        failed = OrderFailedEvent(
            account_id=event.account_id,
            order_id=event.order_id,
            bot_id=event.bot_id,
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            side=event.side,
            quantity=event.quantity,
            price=event.price or 0.0,
            order_type=event.order_type,
            error_message=reason,
            error_code=error_code,
            exchange=event.exchange,
        )
        submit = ending.work or _Submit(event.bot_id, event.order_id)
        self._finish_sending(submit)
        submit.told = submit.told or failed
        if not await ending.tell(failed):
            return
        if error_code == ORDER_OUTCOME_UNKNOWN:
            await self._eventbus.publish(
                NotificationEvent(
                    level="error",
                    title="주문 접수 여부 미상",
                    message=_outcome_unknown_message(event, reason),
                    category="trade",
                )
            )
            self._told_unanswered(event.order_id)
        if error_code == _BOT_DELETED_REASON:
            await self._eventbus.publish(
                NotificationEvent(
                    level="warning",
                    title="삭제 중이거나 삭제된 봇의 주문을 내지 않음",
                    message=_refused_order_message(event),
                    category="trade",
                )
            )
        if error_code == _NOT_RECORDED:
            await self._tell_unrecorded(event)
        await self._tell_stop_limit_failed(event, error_code, reason, lane=lane)

    async def _refuse_order(
        self, event: OrderApprovedEvent, ending: Ending, error: BaseException
    ) -> None:
        """끝 없이 나온 새 주문을 끝낸다 — 증권사에 넘겼으면 접수 여부 미상이다."""
        submit = ending.work or _Submit(event.bot_id, event.order_id)
        handed = submit.handed
        reason, lane = str(error), "unforeseen"
        if isinstance(error, asyncio.CancelledError):
            lane = "cut"
            reason = _SUBMIT_CANCELLED_REASON if handed else _UNSENT_CANCELLED_REASON
        code = ORDER_OUTCOME_UNKNOWN if handed else _error_code(error)
        try:
            await self._fail_order(event, ending, code, reason, lane=lane)
        finally:
            await self._finish_closing(event, submit)

    @always_ends(OrderApprovedEvent, _refuse_order)
    async def _on_order_approved(
        self, event: OrderApprovedEvent, ending: Ending
    ) -> None:
        """가상 실행기의 것이 아니면 증권사로 제출한다. 가상 계좌의 것은 실패다."""
        submit = ending.work = _Submit(event.bot_id, event.order_id)
        if getattr(event, "_virtual_handled", False):
            ending.leave()
            return
        if event.side == "buy" and self._bot_gate is not None:
            submit.run = self._bot_gate.running(event.bot_id)
            submit.moment = self._bot_gate.moment(event.bot_id)
        if await self._skips_broker_submit(event.account_id):
            logger.warning(
                "가상 실행기가 받지 않은 가상 계좌의 주문을 내지 않음: %s "
                "(account=%s, bot=%s)",
                event.order_id,
                event.account_id,
                event.bot_id,
            )
            await self._fail_order(event, ending, "", _VIRTUAL_NOT_HANDLED_REASON)
            return

        with ExitStack() as ledger:
            try:
                broker = await self._prepare_submit(event, submit)
                ledger.enter_context(self._submitting(submit))
                try:
                    broker_order_id = await self._place(
                        broker,
                        submit,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        order_type=event.order_type,
                        price=event.price,
                        stop_price=event.stop_price,
                    )
                except asyncio.CancelledError as cancelled:
                    logger.error(
                        "주문 제출 도중 취소 — 접수 여부 미상: %s", event.order_id
                    )
                    try:
                        await self._fail_order(
                            event,
                            ending,
                            ORDER_OUTCOME_UNKNOWN,
                            _SUBMIT_CANCELLED_REASON,
                        )
                    finally:
                        raise cancelled
                submit.answered = True
                submit.number = broker_order_id = _order_number(broker_order_id)
                _log_submitted(
                    event.bot_id,
                    event.side,
                    event.symbol,
                    event.quantity,
                    broker_order_id,
                    event.account_id,
                )
                submitted = OrderSubmittedEvent(
                    account_id=event.account_id,
                    order_id=event.order_id,
                    bot_id=event.bot_id,
                    strategy_id=event.strategy_id,
                    broker_order_id=broker_order_id,
                    symbol=event.symbol,
                    side=event.side,
                    quantity=event.quantity,
                    order_type=event.order_type,
                    price=event.price,
                    exchange=event.exchange,
                    stop_price=(
                        event.stop_price if event.order_type == "stop_limit" else None
                    ),
                )
                submit.told = submitted
                await self._publish_submitted(submitted, ending)
                await self._check_tracked(submitted)
            except Exception as e:
                submit.refused = not submit.answered and _clearly_refused(e)
                self._start_closing(event, submit)
                _drop_refused(ledger, e)
                _log_failure("주문 제출 실패", event.order_id, e)
                code = ORDER_OUTCOME_UNKNOWN if submit.alive else _error_code(e)
                await self._fail_order(event, ending, code, str(e))
            finally:
                self._start_closing(event, submit)
                if ending.over:
                    await self._finish_closing(event, submit)

    async def _publish_submitted(
        self, submitted: OrderSubmittedEvent, ending: Ending
    ) -> None:
        """제출 이벤트를 발행한다 — 도중에 취소되면 추적 기록을 마쳐 확인하고 재전파."""
        try:
            await ending.tell(submitted)
        except asyncio.CancelledError as cancelled:
            try:
                await self._track_cancelled_submit(submitted)
                await self._check_tracked(submitted)
            finally:
                raise cancelled

    async def _track_cancelled_submit(self, submitted: OrderSubmittedEvent) -> None:
        """응답 뒤 발행 도중 취소된 제출의 추적 기록을 마친다 — 실패는 로그만."""
        if self._order_tracker is None:
            return
        logger.warning(
            "주문 제출 응답 뒤 취소 — 추적 기록 후 재전파: %s", submitted.order_id
        )
        with _logging_failure(
            "응답 뒤 취소된 주문의 추적 기록 실패", submitted.order_id
        ):
            await self._order_tracker.open_submitted(submitted)

    async def _fail_cancel(
        self, event: OrderCancelEvent, ending: Ending, reason: str
    ) -> None:
        """취소를 실패로 끝낸다."""
        await ending.tell(
            OrderCancelFailedEvent(
                account_id=event.account_id,
                order_id=event.order_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=ending.symbol,
                side=ending.side,
                error_message=reason,
                retry=event.retry,
            )
        )

    async def _refuse_cancel(
        self, event: OrderCancelEvent, ending: Ending, error: BaseException
    ) -> None:
        """끝 없이 나온 취소를 실패로 끝낸다."""
        cut = isinstance(error, asyncio.CancelledError)
        await self._fail_cancel(
            event, ending, _CANCEL_CUT_REASON if cut else str(error)
        )

    @always_ends(OrderCancelEvent, _refuse_cancel)
    async def _on_order_cancel(self, event: OrderCancelEvent, ending: Ending) -> None:
        """주문 취소 요청 → BrokerAdapter 전달 (룰 검증 생략)."""
        exch, record = "KRX", None
        try:
            with self._confirm.underway(event.account_id):
                if self._order_tracker is not None:
                    with _logging_failure(
                        "취소에 표시할 주문 기록 읽기 실패", event.order_id
                    ):
                        record = await self._order_tracker.get(event.order_id)
                        if record is not None and record.account_id == event.account_id:
                            ending.symbol, ending.side = record.symbol, record.side
                            exch = record.exchange or "KRX"
                ok = await self.cancel_order(
                    event.order_id, account_id=event.account_id, retry=event.retry
                )
            if ok is not True:
                logger.warning("주문 취소 실패(broker False 반환): %s", event.order_id)
                await self._fail_cancel(
                    event, ending, "브로커가 취소 실패(False)를 반환함"
                )
                return
            await self._end_cancel(event, ending, exch)
        except CancelUnconfirmedError as sent:
            logger.warning("취소를 보냄 — 확인이 끝낸다: %s — %s", event.order_id, sent)
            self._confirm.took(event.order_id, sent.number)
            if not self._hand_over(event, ending, exch, record):
                await self._fail_cancel(event, ending, f"{UNCONFIRMED}: {sent}")
        except Exception as e:
            asks = self._confirm.numbered(event.order_id) and (
                await self._get_broker(event.account_id)
            ).refuses_cancel(e)
            if asks and self._hand_over(event, ending, exch, record):
                logger.warning(
                    "취소가 거부됨 — 확인이 끝낸다: %s — %s", event.order_id, e
                )
                return
            logger.error("주문 취소 실패: %s — %s", event.order_id, e)
            await self._fail_cancel(event, ending, str(e))

    def _hand_over(
        self,
        event: OrderCancelEvent,
        ending: Ending,
        exch: str,
        record: OrderTrackerRecord | None,
    ) -> bool:
        """취소의 끝을 확인에 맡긴다. 맡기지 못하는 취소면 거짓이다."""
        if record is None or self._confirm.closed or self._blind(record):
            return False
        ending.entrust()
        self._confirm.hand(record, partial(self._end_cancel, event, ending, exch))
        return True

    def _blind(self, record: OrderTrackerRecord) -> bool:
        """살아 있는 번호를 모르는 채 보낸 취소라 맡기지 않는지."""
        assert self._order_tracker is not None
        return self._unsure(self._order_tracker.current(record))

    async def _end_cancel(
        self, event: OrderCancelEvent, ending: Ending, exch: str, refusal: str = ""
    ) -> None:
        """취소를 취소됨으로 끝낸다. 사유가 있으면 실패다."""
        if refusal:
            await self._fail_cancel(event, ending, refusal)
            return
        await ending.tell(
            OrderCancelledEvent(
                account_id=event.account_id,
                order_id=event.order_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=ending.symbol,
                side=ending.side,
                quantity=0.0,
                price=0.0,
                reason=event.reason,
                exchange=exch,
                retry=event.retry,
            )
        )

    async def _fail_modify(
        self, event: OrderModifyEvent, ending: Ending, reason: str
    ) -> None:
        """정정을 거부로 끝낸다."""
        await ending.tell(
            OrderModifyRejectedEvent(
                account_id=event.account_id,
                order_id=event.order_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=ending.symbol or event.symbol,
                side=ending.side or event.side,
                quantity=event.quantity,
                price=event.price,
                reason=reason,
            )
        )

    async def _refuse_modify(
        self, event: OrderModifyEvent, ending: Ending, error: BaseException
    ) -> None:
        """끝 없이 나온 정정을 거부로 끝낸다."""
        cut = isinstance(error, asyncio.CancelledError)
        await self._fail_modify(
            event, ending, _MODIFY_CUT_REASON if cut else str(error)
        )

    @always_ends(OrderModifyEvent, _refuse_modify)
    async def _on_order_modify(self, event: OrderModifyEvent, ending: Ending) -> None:
        """주문 정정 요청 → broker 위임 (v1=price-only)."""
        import math

        def _is_finite_number(x: object) -> bool:
            """비-bool 유한 숫자 여부 — 예외 무전파(float 범위 밖 큰 정수도 False)."""
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                return False
            try:
                return math.isfinite(x)
            except (OverflowError, TypeError, ValueError):
                return False

        def _safe_repr(x: object) -> str:
            """로그용 안전 repr — repr 실패(ValueError 등)는 타입명으로 대체."""
            try:
                r = repr(x)
            except (ValueError, OverflowError):
                return f"<{type(x).__name__}>"
            return r if len(r) <= 80 else r[:77] + "..."

        if getattr(event, "_consumed", False):
            ending.leave()
            return

        account_id = event.account_id

        if getattr(event, "_approved", False) is not True:
            logger.error(
                "주문 정정 거부(규칙의 승인 없음): %s (account=%s)",
                event.order_id,
                account_id,
            )
            await self._fail_modify(event, ending, "modify_not_approved")
            return
        object.__setattr__(event, "_approved", False)

        new_price = event.price
        if new_price is None or not _is_finite_number(new_price) or new_price <= 0:
            logger.warning(
                "주문 정정 거부(무효 가격): %s — %s",
                event.order_id,
                _safe_repr(new_price),
            )
            await self._fail_modify(event, ending, "modify_invalid_args")
            return

        new_qty = event.quantity
        if not _is_finite_number(new_qty) or new_qty < 0:
            logger.warning(
                "주문 정정 거부(무효 수량): %s — %s",
                event.order_id,
                _safe_repr(new_qty),
            )
            await self._fail_modify(event, ending, "modify_invalid_args")
            return

        if self._order_tracker is None:
            logger.error(
                "order_tracker 미주입 — 주문 정정 차단 (order_id=%s, account=%s)",
                event.order_id,
                account_id,
            )
            await self._fail_modify(
                event, ending, "modify_partial_or_terminal_unsupported"
            )
            return

        record = await self._order_tracker.get(event.order_id)
        if self._order_tracker.submissions.unseen(event.order_id):
            record = None
        if record is None or record.account_id != account_id:
            logger.warning(
                "주문 정정 거부(record 미발견/cross-account): %s (account=%s)",
                event.order_id,
                account_id,
            )
            await self._fail_modify(
                event, ending, "modify_partial_or_terminal_unsupported"
            )
            return

        ending.symbol, ending.side = record.symbol, record.side

        if record.bot_id != event.bot_id:
            logger.warning(
                "주문 정정 거부(봇 소유권 불일치): %s — record_bot=%s req_bot=%s",
                event.order_id,
                record.bot_id,
                event.bot_id,
            )
            await self._fail_modify(event, ending, "modify_not_owner")
            return

        if event.quantity > 0 and event.quantity != record.ordered_qty:
            logger.warning(
                "주문 정정 거부(수량 변경 미지원): %s — req=%s ordered=%s",
                event.order_id,
                event.quantity,
                record.ordered_qty,
            )
            await self._fail_modify(event, ending, "modify_qty_change_unsupported")
            return

        held = self._confirm.holds(event.order_id)
        if record.status != "open" or held:
            logger.warning(
                "주문 정정 거부(%s): %s — status=%s",
                "취소의 확인 중" if held else "부분체결/터미널",
                event.order_id,
                record.status,
            )
            await self._fail_modify(
                event, ending, "modify_partial_or_terminal_unsupported"
            )
            return

        if record.order_type != "limit":
            logger.warning(
                "주문 정정 거부(비지정가 주문): %s — order_type=%s",
                event.order_id,
                record.order_type,
            )
            await self._fail_modify(event, ending, "modify_unsupported_order_type")
            return

        if record.side == "buy":
            if record.order_price is None or new_price > record.order_price:
                logger.warning(
                    "주문 정정 거부(예산 증가 buy): %s — new=%s order=%s",
                    event.order_id,
                    new_price,
                    record.order_price,
                )
                await self._fail_modify(
                    event, ending, "modify_budget_increase_unsupported"
                )
                return

        if await self._skips_broker_submit(account_id):
            logger.warning(
                "주문 정정 거부(실전이 아닌 계좌): %s (account=%s)",
                event.order_id,
                account_id,
            )
            await self._fail_modify(
                event, ending, "modify_partial_or_terminal_unsupported"
            )
            return

        if record.number_unknown and not self._order_tracker.is_past_day(record):
            record, _ = await self._ask_number(record)
        if record.number_unknown:
            logger.warning("주문 정정 거부(번호 미상): %s", event.order_id)
            await self._fail_modify(event, ending, _MODIFY_UNKNOWN_REASON)
            return

        status_block: tuple[str, NotificationEvent] | None = None
        refused = ""
        modify = _Modify()
        try:
            await run_to_end(self._begin_modify(record, modify))
            if modify.number is not None:
                rate_limiter = self._get_rate_limiter(account_id)
                with order_place():
                    await rate_limiter.acquire()
                broker = await self._get_broker(account_id)
                status_block = await self._account_status_block(
                    account_id, side=ending.side
                )
                if status_block is None and self._confirm.holds(event.order_id):
                    logger.warning("주문 정정 거부(취소의 확인 중): %s", event.order_id)
                    refused = "modify_partial_or_terminal_unsupported"
                elif status_block is None:
                    self._ask_bot_gate(event.bot_id, "modify")
                    answer = await broker.modify_order(
                        modify.departing(),
                        quantity=record.ordered_qty,
                        price=new_price,
                        order_type="limit",
                    )
                    if answer is None:
                        modify.doubtful = False
                        refused = "modify_failed"
                    else:
                        number = _order_number(answer)
                        await run_to_end(self._finish_modify(event.order_id, number))
        except ModifyOrgnoUnavailableError as e:
            modify.doubtful = False
            logger.warning("주문 정정 거부(orgno 미상): %s — %s", event.order_id, e)
            refused = "modify_orgno_unavailable"
        except Exception as e:
            modify.doubtful &= not isinstance(e, ModifyNotAppliedError)
            _log_failure("주문 정정 실패", event.order_id, e)
            refused = str(e) or type(e).__name__
            if modify.doubtful:
                refused = _MODIFY_UNKNOWN_REASON
        finally:
            await self._end_modify(event.order_id, modify)

        if status_block is not None:
            refused, notification = status_block
            logger.warning(
                "주문 정정 거부(계좌 상태): %s — %s", event.order_id, refused
            )
            await self._eventbus.publish(notification)
        elif modify.number is None and not refused:
            logger.warning("주문 정정 거부(그 사이에 바뀐 주문): %s", event.order_id)
            refused = "modify_partial_or_terminal_unsupported"
            if self._order_tracker.current(record).number_unknown:
                refused = _MODIFY_UNKNOWN_REASON
        if refused:
            await self._fail_modify(event, ending, refused)
            return

        logger.info("주문 정정 완료: %s → 신규가격 %s", event.order_id, new_price)
        await ending.tell(
            OrderModifyExecutedEvent(
                account_id=account_id,
                order_id=event.order_id,
                bot_id=event.bot_id,
                strategy_id=event.strategy_id,
                symbol=ending.symbol,
                side=ending.side,
                quantity=record.ordered_qty,
                price=new_price,
                reason=event.reason,
                exchange=record.exchange or "KRX",
            )
        )

    async def _begin_modify(self, record: OrderTrackerRecord, modify: _Modify) -> None:
        """보내기 전에 번호를 모르는 정정을 적고, 적었으면 보낼 번호를 둔다."""
        assert self._order_tracker is not None
        modify.number = await self._order_tracker.begin_modify(record.order_id)
        if modify.number is not None:
            self._modifies[record.order_id] = modify

    async def _finish_modify(self, order_id: str, number: str) -> None:
        """받은 번호를 적는다. 적지 못하면 로그를 남기고 번호를 모르는 채로 둔다."""
        assert self._order_tracker is not None
        with _logging_failure("정정한 주문의 새 번호를 적지 못함", order_id):
            await self._order_tracker.finish_modify(order_id, number)

    async def _end_modify(self, order_id: str, modify: _Modify) -> None:
        """적은 정정을 닫는다. 나가지 않은 것이 분명할 때만 모름의 행을 지운다."""
        if modify.number is None or self._order_tracker is None:
            return
        self._modifies.pop(order_id, None)
        self._order_tracker.end_modify(order_id)
        if not modify.doubtful:
            with _logging_failure("나가지 않은 정정의 기록을 지우지 못함", order_id):
                await run_to_end(self._order_tracker.drop_modify(order_id))

    async def _on_order_filled(self, event: object) -> None:
        """체결 시 해당 account_id 범위 내 캐시 무효화."""
        if not isinstance(event, OrderFilledEvent):
            return
        account_id = event.account_id
        self._cache.invalidate(f"{account_id}:balance")
        self._cache.invalidate(f"{account_id}:positions")
        self._cache.invalidate(f"{account_id}:price:{event.symbol}")
