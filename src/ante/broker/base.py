"""BrokerAdapter 추상 기본 클래스."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ante.broker.exceptions import BrokerError, IncompleteListError
from ante.broker.models import CommissionInfo, StopLimitTerms

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

ORDER_SIDES: frozenset[str] = frozenset({"buy", "sell"})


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


def sent_symbol(symbol: str) -> str:
    """증권사로 보내는 종목코드. 숫자뿐이면 여섯 자리로 채운다."""
    return symbol.zfill(6) if symbol.isdigit() else symbol


def sent_quantity(quantity: float) -> int:
    """증권사로 보내는 수량. 정수로 자른다."""
    return int(quantity)


class BrokerAdapter(ABC):
    """증권사 API 어댑터 추상 기본 클래스."""

    broker_id: str = "unknown"
    broker_name: str = "Unknown Broker"
    broker_short_name: str = "UNK"
    purchasable_probe_symbol: str

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.is_connected: bool = False
        self.exchange: str = config.get("exchange", "KRX")
        self.currency: str = config.get("currency", "KRW")

    @classmethod
    def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> frozenset[str]:
        """이 설정의 계좌가 받는 주문 유형. 정의하지 않은 어댑터는 빈 집합이다."""
        return frozenset()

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
    ) -> bool:
        """주문 정정 (v1=price-only).

        v1 은 ``open`` 상태 주문의 **가격 정정**만 지원한다(수량 불변). 수량 변경
        (``quantity``)·예산 증가 buy 가격↑·부분체결/터미널·동시성은 Gateway 가
        broker 호출 **전** fail-closed 로 거부하므로 broker 까지 내려오지 않는다
        (고급 케이스는 deferred). ``quantity`` 는 forward-compat 파라미터다.
        """
        ...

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
