"""Strategy ABC, Signal, StrategyMeta, OrderAction, Provider ABCs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import polars as pl


class StrategyMeta:
    """전략 메타데이터. 모든 전략이 클래스 변수로 선언해야 함.

    하위 호환: ``author`` 키워드 인자는 ``author_name``/``author_id``로 자동 매핑된다.
    """

    __slots__ = (
        "name",
        "version",
        "description",
        "author_name",
        "author_id",
        "symbols",
        "timeframe",
        "exchange",
        "accepts_external_signals",
    )

    name: str
    version: str
    description: str
    author_name: str
    author_id: str
    symbols: list[str] | None
    timeframe: str
    exchange: str
    accepts_external_signals: bool

    def __init__(
        self,
        name: str,
        version: str,
        description: str,
        *,
        author_name: str = "agent",
        author_id: str = "agent",
        author: str | None = None,
        symbols: list[str] | None = None,
        timeframe: str = "1d",
        exchange: str = "KRX",
        accepts_external_signals: bool = False,
    ) -> None:
        if author is not None:
            if author_name == "agent":
                author_name = author
            if author_id == "agent":
                author_id = author

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "author_name", author_name)
        object.__setattr__(self, "author_id", author_id)
        object.__setattr__(self, "symbols", symbols)
        object.__setattr__(self, "timeframe", timeframe)
        object.__setattr__(self, "exchange", exchange)
        object.__setattr__(self, "accepts_external_signals", accepts_external_signals)

    def __setattr__(self, _name: str, _value: object) -> None:
        raise AttributeError("StrategyMeta is immutable")

    def __delattr__(self, _name: str) -> None:
        raise AttributeError("StrategyMeta is immutable")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, StrategyMeta):
            return NotImplemented
        return all(
            getattr(self, attr) == getattr(other, attr) for attr in self.__slots__
        )

    def __hash__(self) -> int:
        return hash(
            tuple(
                tuple(v) if isinstance(v, list) else v
                for v in (getattr(self, attr) for attr in self.__slots__)
            )
        )

    def __repr__(self) -> str:
        fields = ", ".join(f"{a}={getattr(self, a)!r}" for a in self.__slots__)
        return f"StrategyMeta({fields})"


@dataclass(frozen=True)
class Signal:
    """전략이 생성하는 매매 시그널."""

    symbol: str
    side: str
    """`"buy"` 또는 `"sell"`. 그 밖의 값은 주문이 되지 않는다."""
    quantity: float
    order_type: str = "market"
    """`"market"`·`"limit"`·`"stop_limit"` 가운데 계좌가 받는 유형.
    그 밖의 값은 체결되지 않는다."""
    price: float | None = None
    """`limit`·`stop_limit`의 지정가. 없으면 그 주문은 체결되지 않는다."""
    stop_price: float | None = None
    """`stop_limit`의 트리거 가격. 없으면 그 주문은 체결되지 않는다."""
    reason: str = ""
    trading_session: str = "regular"
    """봇은 이 값을 주문 요청에 옮기지 않는다."""


@dataclass(frozen=True)
class OrderAction:
    """전략이 요청하는 주문 관리 액션 (취소/정정)."""

    action: str
    """`"cancel"` 또는 `"modify"`. 실전에서 정정은 가격만 바꾼다."""
    order_id: str
    quantity: float | None = None
    """실전에서 `None`·`0`·원주문의 수량이 아니면 정정이 거부된다."""
    price: float | None = None
    """실전에서 정정의 새 가격. 유한한 양수가 아니거나 매수에서 원주문가보다
    높으면 정정이 거부된다."""
    reason: str = ""


class DataProvider(ABC):
    """데이터 조회 인터페이스."""

    @abstractmethod
    async def get_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1d",
        limit: int = 100,
    ) -> pl.DataFrame:
        """OHLCV 데이터 조회.

        Returns:
            Polars DataFrame with columns: timestamp, open, high, low, close, volume.
        """
        ...

    @abstractmethod
    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회."""
        ...

    @abstractmethod
    async def get_indicator(
        self,
        symbol: str,
        indicator: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """기술 지표 데이터 조회."""
        ...


class PortfolioView(ABC):
    """포트폴리오 읽기 전용 인터페이스."""

    @abstractmethod
    def get_positions(self, bot_id: str) -> dict[str, Any]:
        """현재 보유 포지션 조회."""
        ...

    @abstractmethod
    def get_balance(self, bot_id: str) -> dict[str, float]:
        """봇 할당 자금 현황 조회."""
        ...


class OrderView(ABC):
    """주문 조회 인터페이스."""

    @abstractmethod
    def get_open_orders(self, bot_id: str) -> list[dict[str, Any]]:
        """미체결 주문 목록 조회."""
        ...


class TradeHistoryView(ABC):
    """거래 이력 읽기 전용 인터페이스."""

    @abstractmethod
    async def get_trade_history(
        self,
        bot_id: str,
        symbol: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """봇의 거래 이력 조회. 최신순 반환."""
        ...


class Strategy(ABC):
    """모든 전략의 기본 클래스. ``on_step`` 만 반드시 구현하고 나머지는 선택이다."""

    meta: StrategyMeta

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def on_start(self) -> None:
        """봇 시작 시 1회 호출."""

    def on_stop(self) -> None:
        """실행의 끝(정지, 실패, 시작의 실패)이나 버릴 때 인스턴스마다 많아야 1회."""

    @abstractmethod
    async def on_step(self, context: dict[str, Any]) -> list[Signal]:
        """주기적으로 호출되어 매매 시그널을 반환."""
        ...

    async def on_fill(self, fill: dict[str, Any]) -> list[Signal]:
        """주문 체결 통보. ``quantity`` 와 ``price`` 는 그 체결분의 수량과 단가다.

        취소·만료를 통보받은 주문도 그 뒤에 관측된 체결로 불릴 수 있다.
        """
        return []

    async def on_order_update(self, update: dict[str, Any]) -> None:
        """주문 상태 변경 통보."""

    async def on_data(self, data: dict[str, Any]) -> list[Signal]:
        """외부 데이터 수신."""
        return []

    async def on_position_corrected(self, correction: dict[str, Any]) -> None:
        """대사에 의한 포지션 보정 통보."""

    def get_rules(self) -> dict[str, Any]:
        """전략별 거래 룰 반환."""
        return {}

    def get_params(self) -> dict[str, Any]:
        """백테스트 최적화 파라미터 반환."""
        return {}

    def get_param_schema(self) -> dict[str, str]:
        """파라미터 설명 반환. {파라미터명: 설명} 형식.

        ``ante strategy info`` 가 파라미터 설명으로 표시한다.
        """
        return {}

    def get_rationale(self) -> str:
        """투자 근거 반환."""
        return ""

    def get_risks(self) -> list[str]:
        """리스크 항목 반환."""
        return []
