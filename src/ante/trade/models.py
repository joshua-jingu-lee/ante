"""Trade 모듈 데이터 모델."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from ante.account.scoping import require_account_id


class TradeType(StrEnum):
    """거래 유형."""

    BUY = "buy"
    SELL = "sell"
    ADJUSTMENT = "adjustment"


class TradeStatus(StrEnum):
    """거래 상태."""

    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    FAILED = "failed"
    ADJUSTED = "adjusted"
    MODIFIED = "modified"


TRADE_STATUS_TRANSITIONS: dict[TradeStatus, set[TradeStatus]] = {
    TradeStatus.FILLED: set(),
    TradeStatus.CANCELLED: set(),
    TradeStatus.REJECTED: set(),
    TradeStatus.FAILED: set(),
    TradeStatus.ADJUSTED: set(),
    TradeStatus.MODIFIED: set(),
}


@dataclass
class TradeRecord:
    """개별 거래 기록.

    ``account_id`` 는 dataclass field ordering 때문에 default를 유지하지만,
    ``__post_init__`` 에서 :func:`require_account_id` 로 runtime 검증된다.
    """

    trade_id: UUID | str
    """행의 고유 ID. 증권사 체결과 대사 보정의 행은 새 UUID4, 가상 체결의 행은 내부
    주문 ID에서 만든 UUID5, 거부·실패·취소·정정의 행은 그 이벤트의 `event_id`.
    DB에서 UUID로 파싱하지 못하면 저장된 문자열 그대로."""
    bot_id: str
    strategy_id: str
    symbol: str
    side: str
    """`"buy"` 또는 `"sell"`. 대사 보정의 행은 `"adjustment"`."""
    quantity: float
    """체결의 행은 그 체결의 수량(증권사 체결은 누적 체결 수량의 증분), 거부·실패의
    행은 요청 수량, 취소의 행은 0.0, 정정의 행은 원주문 수량, 대사 보정의 행은
    보정 전후 수량의 차의 절댓값."""
    price: float
    """체결의 행은 체결 평균가, 거부의 행은 요청 가격(없으면 0.0), 정정의 행은 정정한
    새 가격, 실패·취소·대사 보정의 행은 0.0."""
    status: TradeStatus
    order_type: str = ""
    """거부·실패의 행은 요청의 종류(없어진 `stop` 포함), 체결의 행은 제출된 종류
    (스톱지정가의 체결은 `stop_limit`), 취소·정정·대사 보정의 행은 `""`."""
    reason: str = ""
    """거부·실패·취소·정정의 행에는 그 사건의 사유, 대사 보정의 행에는 그 표지, 체결의
    행에는 비어 있다. 시그널의 사유의 원문은 이벤트 로그의 주문 요청 이벤트에 있다."""
    commission: float = 0.0
    """체결의 행은 계좌의 요율로 셈한 수수료. 대사 보정의 행은 0이다."""
    timestamp: datetime | None = None
    """증권사 체결의 행은 체결을 적용한 시각, 가상 체결의 행은 가상 체결의 시각,
    거부·실패·취소·정정의 행은 그 이벤트를 만든 시각, 대사 보정의 행은 보정을
    기록한 시각."""
    order_id: str | None = None
    """내부 주문 ID. 증권사 주문 번호는 저장되지 않는다. v0.13.0까지 저장된
    거부·실패의 행은 None이고, 대사 보정의 행은 None일 수 있다."""
    exchange: str = "KRX"
    """거부·실패·취소·정정의 행은 그 이벤트의 거래소, 체결의 행은 그 주문의 거래소,
    대사 보정의 행은 계좌의 시장의 거래소."""
    account_id: str = ""
    currency: str = "KRW"
    """`price`와 `commission`의 통화. 실제 시장의 증권사 타입이면 프리셋의 통화, 그
    밖이면 계좌에 저장된 통화다."""

    def __post_init__(self) -> None:
        self.account_id = require_account_id(
            self.account_id, context="trade_record.__post_init__"
        )


@dataclass
class PositionSnapshot:
    """특정 시점의 포지션 상태.

    ``account_id`` 는 dataclass field ordering 때문에 default를 유지하지만,
    ``__post_init__`` 에서 :func:`require_account_id` 로 runtime 검증된다.
    """

    bot_id: str
    symbol: str
    quantity: float
    """`0`이면 청산된 포지션이고, 기본 조회에서 빠진다."""
    avg_entry_price: float
    realized_pnl: float = 0.0
    updated_at: str = ""
    exchange: str = "KRX"
    account_id: str = ""
    """`""`·`"default"`·형식에 맞지 않는 값은 `__post_init__`이 거부한다."""

    def __post_init__(self) -> None:
        self.account_id = require_account_id(
            self.account_id, context="position_snapshot.__post_init__"
        )


@dataclass(frozen=True)
class DailySummary:
    """일별 성과 집계."""

    date: str
    """계좌의 하루의 날짜(`YYYY-MM-DD`)."""
    realized_pnl: float
    trade_count: int
    """체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다."""
    win_rate: float
    """`trade_count` 가운데 손익이 0보다 큰 매도의 비율(0~1)."""
    currency: str = "KRW"
    """`realized_pnl`의 통화. 같은 기간이라도 통화마다 따로 센다."""


@dataclass(frozen=True)
class WeeklySummary:
    """주별 성과 집계."""

    week_start: str
    """그 주의 월요일의 날짜(`YYYY-MM-DD`)."""
    week_end: str
    """그 주의 일요일의 날짜(`YYYY-MM-DD`)."""
    realized_pnl: float
    trade_count: int
    """체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다."""
    win_rate: float
    """`trade_count` 가운데 손익이 0보다 큰 매도의 비율(0~1)."""
    currency: str = "KRW"
    """`realized_pnl`의 통화. 같은 기간이라도 통화마다 따로 센다."""

    @property
    def week_label(self) -> str:
        """주간 라벨 (MM-DD ~ MM-DD 형식)."""
        return f"{self.week_start[5:]} ~ {self.week_end[5:]}"


@dataclass(frozen=True)
class MonthlySummary:
    """월별 성과 집계."""

    year: int
    """계좌의 하루의 연도."""
    month: int
    """계좌의 하루의 월(1~12)."""
    realized_pnl: float
    trade_count: int
    """체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다."""
    win_rate: float
    """`trade_count` 가운데 손익이 0보다 큰 매도의 비율(0~1)."""
    currency: str = "KRW"
    """`realized_pnl`의 통화. 같은 기간이라도 통화마다 따로 센다."""


@dataclass
class PerformanceMetrics:
    """봇/전략 성과 지표."""

    total_trades: int = 0
    """체결된 매도의 수. 매수는 세지 않고, 포지션 이력 행이 없는 매도도 센다."""
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    """`winning_trades / total_trades`(0.0에서 1.0의 비율). 매도가 없으면 0.0."""
    total_pnl: float = 0.0
    """실현 손익(포지션 이력 행의 `pnl`)의 합."""
    total_commission: float = 0.0
    net_pnl: float = 0.0
    """수수료를 거래마다 한 번 뺀
    값(`total_pnl - (total_commission - 이력 행이 있는 매도의 수수료의 합)`). 이력
    행이 있는 매도의 수수료는 그 `pnl`에 이미 빠져 있으므로 다시 빼지 않는다."""
    avg_profit: float = 0.0
    """수익 매도만의 평균 수익. 수익 매도가 없으면 0.0."""
    avg_loss: float = 0.0
    """손실 매도만의 평균 손실(양수). 손실 매도가 없으면 0.0."""
    profit_factor: float = 0.0
    """총 수익 / 총 손실. 손실이 0이면 `inf`이고, 체결 거래가 없으면 기본값 0.0."""
    max_drawdown: float | None = 0.0
    """실현 손익 곡선의 고점 대비 최대 하락의 비율(1.0이 100%, 시작 자본보다 크게
    잃으면 1을 넘는다). 매도가 없으면 0.0이고, 그 밖에 시작 자본을 알 수 없으면
    `None`."""
    max_drawdown_amount: float = 0.0
    sharpe_ratio: float | None = None
    """샤프 비율 — 백테스트와 같은 정의(일간 수익률, `√252` 연환산, 무위험 이자율 0).
    값을 내지 않는 경우는 성과 추적 스펙의 「샤프 비율」."""
    first_trade_at: datetime | None = None
    last_trade_at: datetime | None = None
    active_days: int = 0
    """체결 거래(매수 포함)가 있는 계좌의 하루의 수."""
