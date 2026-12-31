"""BrokerAdapter 추상 기본 클래스."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar

from ante.broker.exceptions import BrokerError, IncompleteListError
from ante.broker.models import (
    CommissionInfo,
    LivingAnswer,
    LivingOrder,
    StopLimitTerms,
)
from ante.core import clock
from ante.core.fill_report import sent_symbol

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)

LIVING_DEADLINE_SECONDS = 5.0
LIVING_KEPT_SECONDS, LIVING_FAILED_KEPT_SECONDS = 10.0, 60.0
"살아 있는 주문을 물은 답을 다시 묻지 않고 쓰는 시간(성공, 실패)."

ORDER_SIDES: frozenset[str] = frozenset({"buy", "sell"})


class HistoryProof(Enum):
    """체결 내역의 뜻 가운데 근거와 함께 서야 쓰는 것."""

    LOCAL_DATE = "날짜의 기준이 현지다"
    NUMBER_ONCE = "같은 현지 날짜에 주문번호가 다시 쓰이지 않는다"
    CANCEL_DONE = (
        "완료된 취소의 번호에는 산 수량이 없고, 앱에서 정정한 옛 번호에 보낸 취소는 "
        "완료로 적히지 않는다"
    )
    FILLS_FINAL = "완료된 취소가 보일 때 원주문의 행의 체결은 마지막 값이다"


def history_proved(
    broker: BrokerAdapter, needed: frozenset[HistoryProof]
) -> bool | None:
    """``needed`` 가 모두 섰는지. 그 목록을 쓰지 않는 어댑터면 ``None`` 이다.

    목록은 실전에서만 채우므로 모의투자는 언제나 거짓이다.
    """
    if broker.history_proofs is None:
        return None
    return not getattr(broker, "is_paper", True) and needed <= broker.history_proofs


def ensure_order_side(side: object) -> None:
    """``side``가 ``ORDER_SIDES``의 문자열이 아니면 ``BrokerError``를 낸다."""
    if not isinstance(side, str) or side not in ORDER_SIDES:
        raise BrokerError(f"지원하지 않는 주문 side: {side!r}")


def ensure_order_type(order_type: object, accepted: frozenset[str]) -> None:
    """``order_type``이 ``accepted``의 문자열이 아니면 ``BrokerError``를 낸다."""
    if not isinstance(order_type, str) or order_type not in accepted:
        raise BrokerError(f"지원하지 않는 주문 유형: {order_type!r}")


def ensure_stop_limit_prices(
    price: float | None, stop_price: float | None
) -> tuple[int, int]:
    """정수로 자른 지정가와 조건 가격. 쓸 수 없는 값이면 ``BrokerError``를 낸다."""
    prices = StopLimitTerms(price, stop_price).truncated()
    if prices is None:
        raise BrokerError(
            "스톱지정가의 지정가와 조건 가격은 1 이상의 유한한 수여야 함: "
            f"지정가 {price!r}, 조건 가격 {stop_price!r}"
        )
    return prices


def _failed(task: asyncio.Task[LivingAnswer]) -> bool:
    """끝난 물음이 답 없이 끝났는지. 예외의 종류를 가리지 않는다."""
    return task.cancelled() or task.exception() is not None


def _log_living_failure(task: asyncio.Task[LivingAnswer]) -> None:
    """실패한 물음을 한 번 로그로 남긴다."""
    if _failed(task):
        error = None if task.cancelled() else task.exception()
        logger.warning("살아 있는 주문을 묻지 못함: %r", error)


class BrokerAdapter(ABC):
    """증권사 API 어댑터 추상 기본 클래스."""

    broker_id: str = "unknown"
    broker_name: str = "Unknown Broker"
    broker_short_name: str = "UNK"
    purchasable_probe_symbol: str
    history_proofs: ClassVar[frozenset[HistoryProof] | None] = None
    "실전의 체결 내역에서 근거가 선 것. ``None`` 이면 이 목록을 쓰지 않는다."
    answer_limit: float = 35.0
    "토큰 둘(앱 키가 같은 다른 계좌의 것과 제 것), 주문, 조회의 제한의 합(초)."

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.is_connected: bool = False
        self.exchange: str = config.get("exchange", "KRX")
        self.currency: str = config.get("currency", "KRW")
        self._living: asyncio.Task[LivingAnswer] | None = None
        self._living_asked_at = 0.0
        self._living_answered_at: float | None = None

    @classmethod
    def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> frozenset[str]:
        """이 설정의 계좌가 받는 주문 유형. 정의하지 않은 어댑터는 빈 집합이다."""
        return frozenset()

    def backfills_from_holdings(self) -> bool:
        """체결 내역이 늦을 때 보유로 체결을 메우는지. 기본은 메우지 않는다."""
        return False

    def bind_account(self, account_id: str, eventbus: EventBus) -> None:
        """어댑터가 맡은 계좌와 알림을 낼 버스를 묶는다. 기본은 하지 않는다."""
        return None

    async def tell_incomplete_list(self, error: IncompleteListError) -> None:
        """끝까지 오지 않은 목록을 바로 알린다. 기본은 하지 않는다."""
        return None

    @abstractmethod
    async def connect(self) -> None:
        """API 연결 및 인증."""
        ...

    @abstractmethod
    async def disconnect(self) -> None:
        """연결 해제."""
        ...

    @abstractmethod
    async def get_account_balance(self) -> dict[str, Any]:
        """계좌 잔고 조회.

        Returns:
            {"cash": float, "total_assets": float, ...}
            금액이 원화가 아닌 실제 증권사의 어댑터는 ``currency`` 를 싣는다.
        """
        ...

    @abstractmethod
    async def get_positions(self) -> list[dict[str, Any]]:
        """보유 포지션 조회.

        Returns:
            [{"symbol": str, "quantity": float, "avg_price": float, ...}, ...]
        """
        ...

    @abstractmethod
    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회."""
        ...

    @abstractmethod
    async def get_buyable(
        self,
        symbol: str,
        price: float | None = None,
        order_type: str = "market",
    ) -> dict[str, float]:
        """매수가능 조회 (KIS ``inquire-psbl-order``).

        Returns:
            {"order_buyable_amount": float, "max_buyable_amount": float,
             "order_cash": float, "order_buyable_qty": float,
             "max_buyable_qty": float}
            - ``order_buyable_amount``: 미수 미사용 매수가능금액
              (**purchasable_amount SSOT** — 보수값)
            - ``order_buyable_qty`` / ``max_buyable_qty``: 종목/단가 의존 수량
        """
        ...

    async def prepare_order(self, symbol: str, side: str) -> bool:
        """새 주문을 적고 보내기 전에 할 일. 기다렸으면 참이다. 기본은 하지 않는다."""
        return False

    @abstractmethod
    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        stop_price: float | None = None,
    ) -> str:
        """주문 접수.

        Args:
            side: "buy" | "sell"
            order_type: ``accepted_order_types()``가 답하는 유형
            stop_price: 스톱지정가의 조건 가격

        Returns:
            증권사 주문번호 (broker_order_id)
        """
        ...

    @abstractmethod
    async def cancel_order(
        self,
        order_id: str,
        *,
        stop_limit: StopLimitTerms | None = None,
        once: bool = False,
    ) -> bool:
        """주문 취소.

        Args:
            stop_limit: 원주문이 스톱지정가이면 그 지정가와 조건 가격
            once: 한 번만 보내고 실패를 차단기에 적지 않는다

        Returns:
            성공 여부
        """
        ...

    @abstractmethod
    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        price: float | None = None,
        order_type: str = "limit",
    ) -> str | None:
        """주문 정정 (v1=price-only). 살아 있는 주문번호나, 고치지 않았으면 ``None``.

        들어가지 않은 것이 분명하면 ``ModifyNotAppliedError`` 다. 다른 예외는 모름이다.
        v1 은 ``open`` 상태 주문의 **가격 정정**만 지원한다(수량 불변). 수량 변경
        (``quantity``)·예산 증가 buy 가격↑·부분체결/터미널·동시성은 Gateway 가
        broker 호출 **전** fail-closed 로 거부하므로 broker 까지 내려오지 않는다
        (고급 케이스는 deferred). ``quantity`` 는 forward-compat 파라미터다.
        """
        ...

    async def living_orders(self) -> list[LivingOrder] | None:
        """증권사에 살아 있는 주문. 답할 수 없으면 ``None`` 이고 그것이 기본이다."""
        return None

    def refuses_cancel(self, error: Exception) -> bool:
        """취소가 올린 오류가 증권사의 분명한 거부인지. 기본은 답하지 않아 거짓이다."""
        return False

    async def cancel_ends(self, since: str) -> list[dict[str, Any]] | None:
        """``since`` (``YYYYMMDD``)부터의 주문마다 취소로 끝났는지. 기본은 ``None``."""
        return None

    async def ask_living_orders(
        self, since: float, *, fresh: bool = False
    ) -> LivingAnswer:
        """``since`` 뒤에 묻기 시작한 답을 준다. 물음의 실패는 모름이다.

        겹친 물음은 같은 요청을 기다리고, 끝난 답은 정해진 시간 동안 다시 쓴다.
        ``fresh`` 면 끝난 답을 쓰지 않는다. 기한을 넘기면 모름이고 요청은 끊지 않는다.
        """
        task = self._living
        if task is None or self._living_asked_at < since or self._stale(fresh=fresh):
            self._living_asked_at = clock.monotonic()
            self._living_answered_at = None
            task = self._living = asyncio.create_task(self._ask_living())
            task.add_done_callback(_log_living_failure)
        asked_at = self._living_asked_at
        left = asked_at + LIVING_DEADLINE_SECONDS - clock.monotonic()
        if not task.done() and left > 0:
            await asyncio.wait({task}, timeout=left)
        answered = task.done() and not _failed(task)
        return task.result() if answered else LivingAnswer(None, asked_at)

    def _stale(self, *, fresh: bool) -> bool:
        """앞의 답을 더 쓰지 않는지. 답을 기다리는 요청은 기한 뒤에도 실패로 센다."""
        ended = self._living_answered_at
        assert self._living is not None
        if ended is None and clock.monotonic() < self._living_asked_at + (
            LIVING_FAILED_KEPT_SECONDS
        ):
            return False
        if fresh or ended is None:
            return True
        known = not _failed(self._living) and self._living.result().orders is not None
        kept = LIVING_KEPT_SECONDS if known else LIVING_FAILED_KEPT_SECONDS
        return clock.monotonic() - ended >= kept

    async def _ask_living(self) -> LivingAnswer:
        """한 번 묻고 답한 때를 적는다. 예외는 부르는 쪽이 모름으로 읽는다."""
        asked_at = self._living_asked_at
        try:
            return LivingAnswer(await self.living_orders(), asked_at)
        finally:
            if self._living_asked_at == asked_at:
                self._living_answered_at = clock.monotonic()

    @abstractmethod
    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        """주문 상태 조회.

        Returns:
            {"order_id": str, "symbol": str, "side": str, "status": str, ...}
        """
        ...

    @abstractmethod
    async def get_pending_orders(self) -> list[dict[str, Any]]:
        """미체결 주문 목록 조회."""
        ...

    @abstractmethod
    async def get_account_positions(self) -> list[dict[str, Any]]:
        """증권사 실제 보유 잔고 조회 (대사용).

        Returns:
            [{"symbol": str, "quantity": float, "avg_price": float}, ...]
        """
        ...

    @abstractmethod
    async def get_order_history(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """증권사 주문/체결 이력 조회 (대사용).

        Returns:
            [{"order_id": str, "symbol": str, "side": str,
              "quantity": float, "filled_quantity": float,
              "price": float, "status": str, "timestamp": str}, ...]
            국내 어댑터와 ``mock``은 스톱지정가의 네 칸을 더한다(스펙 04).
        """
        ...

    @abstractmethod
    async def get_instruments(self, exchange: str = "KRX") -> list[dict[str, Any]]:
        """종목 마스터 데이터 조회.

        Returns:
            [{"symbol": str, "name": str, "name_en": str,
              "instrument_type": str, "listed": bool}, ...]
        """
        ...

    @abstractmethod
    def get_commission_info(self) -> CommissionInfo:
        """증권사별 수수료율 정보 반환."""
        ...

    def normalize_symbol(self, symbol: str) -> str:
        """종목코드 표준화 (예: '5930' → '005930')."""
        return sent_symbol(symbol)

    async def health_check(self) -> bool:
        """API 연결 상태 확인 — ``get_account_balance()``가 예외면 False."""
        try:
            await self.get_account_balance()
            return True
        except Exception:
            return False
