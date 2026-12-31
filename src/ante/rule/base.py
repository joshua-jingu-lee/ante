"""Rule Engine 기본 타입 — Rule ABC, 데이터 모델."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, assert_never

from ante.broker.unfit_fills import FillScope
from ante.rule.refusals import Refusal


class RuleResult(StrEnum):
    """룰 평가 결과."""

    PASS = "pass"
    WARN = "warn"
    BLOCK = "block"
    REJECT = "reject"


def refuses(result: RuleResult) -> bool:
    """그 결과가 주문이나 정정을 막는지. 그 글이 열거의 값이 아니면 예외다."""
    match RuleResult(str.__str__(result)):
        case RuleResult.PASS | RuleResult.WARN:
            return False
        case RuleResult.BLOCK | RuleResult.REJECT:
            return True
        case known:
            assert_never(known)


class RuleAction(StrEnum):
    """룰 위반 시 조치."""

    LOG = "log"
    NOTIFY = "notify"
    STOP_BOT = "stop_bot"
    HALT_ACCOUNT = "halt_account"


@dataclass(frozen=True)
class RuleEvaluation:
    """단일 룰 평가 결과."""

    rule_id: str
    rule_name: str
    result: RuleResult
    action: RuleAction
    message: str
    metadata: dict[str, Any] = field(default_factory=dict)
    refusal: Refusal | None = None
    """거부한 까닭. 내장 룰은 거부할 때 채우고, 그 밖의 결과에는 ``None``이다."""


@dataclass
class RuleContext:
    """룰 평가 컨텍스트.

    RuleEngine이 OrderRequestEvent와 계좌 상태를 조합하여 생성한다.
    ``account_id`` 는 dataclass field ordering 때문에 default를 유지
    하지만, ``__post_init__`` 에서 :func:`require_account_id` 로 runtime
    검증된다.
    """

    bot_id: str = ""
    """엔진은 주문과 정정의 평가마다 채운다(기본값은 직접 만들 때만 남는다)."""
    account_id: str = ""
    """엔진은 자기 계좌의 ID를 채운다. `""`은 `__post_init__`이 거부하므로
    사실상 필수다."""
    strategy_id: str = ""
    """엔진은 주문과 정정의 평가마다 채운다(기본값은 직접 만들 때만 남는다)."""
    symbol: str = ""
    """종목 코드. 엔진은 주문과 정정의 평가마다 이벤트의 값을 넘긴다.
    정정 평가에서는 이벤트에 종목과 방향이 둘 다 비었을 때만 엔진이 같은 계좌의
    주문 기록으로 채운다."""
    side: str = ""
    """주문 방향(주문 평가에서는 매수 `"buy"`, 매도 `"sell"`). 엔진은 이벤트의
    값을 넘긴다. 정정 평가에서는 이벤트에 종목과 방향이 둘 다 비었을 때만
    엔진이 같은 계좌의 주문 기록으로 채운다."""
    quantity: float = 0.0
    """주문 수량. 엔진은 주문과 정정의 평가마다 채운다. 주문 평가에서는 엔진의
    사전 검사를 거친 유한한 양수다."""
    order_type: str = "market"
    """주문 유형. 엔진은 주문 평가에서 주문의 유형을, 정정 평가에서 `"limit"`을
    채운다(기본값은 직접 만들 때만 남는다)."""
    price: float | None = None
    """주문 가격. 엔진이 넘기는 값은 있으면 엔진의 검사를 거친 유한한 양수다.
    주문 평가에서 지정가와 `stop_limit`은 값이 있고, 시장가는 `None`일 수 있다."""
    exchange: str = "KRX"
    """엔진은 이 필드를 넘기지 않는다(직접 만들 때의 기본값만 남는다)."""
    currency: str = "KRW"
    """계좌의 통화 코드. 엔진은 읽은 계좌의 값을 채운다(못 읽으면 거부한다)."""

    current_price: float = 0.0
    current_position: float = 0.0
    available_balance: float = 0.0
    """엔진은 이 필드를 넘기지 않는다(직접 만들 때의 기본값만 남는다)."""
    bot_allocated_budget: float = 0.0
    """Treasury가 봇에 할당한 예산."""

    unrealized_pnl: float = 0.0

    account_status: str = "active"
    """계좌 상태(`Account.status`의 값). 엔진은 읽은 계좌의 값을 채운다
    (못 읽으면 거부한다)."""
    daily_pnl: float = 0.0
    """계좌의 하루(오늘)의 실현 손익의 합."""
    total_pnl: float = 0.0
    """Treasury 요약의 총 손익(`total_profit_loss`)."""
    prev_day_total_asset: float = 0.0
    """계좌의 오늘보다 앞선 가장 최근 일별 스냅샷의 `total_asset`."""
    total_asset: float = 0.0
    """총 평가 자산. 매수의 주문 평가는 Treasury의 `get_exposure_inputs`의 값,
    매도와 정정의 평가는 요약의 `total_evaluation`이다."""
    total_exposure: float = 0.0
    """총 노출. 매수의 주문 평가는 Treasury의 `get_exposure_inputs`의 값,
    매도와 정정의 평가는 요약의 `ante_eval_amount`다."""
    exposure_unavailable: str = ""
    """총 노출을 판정할 수 없는 까닭. 비면 판정할 수 있다. 엔진은 매수의 주문
    평가에서만 채운다."""

    trading_hours_start: str = "09:00"
    """계좌의 거래 시작 시각(현지 시간, `HH:MM`). 엔진은 읽은 계좌의 값을 채운다
    (못 읽으면 거부한다)."""
    trading_hours_end: str = "15:30"
    """계좌의 거래 종료 시각(현지 시간, `HH:MM`). 엔진은 읽은 계좌의 값을 채운다
    (못 읽으면 거부한다)."""
    timezone: str = "Asia/Seoul"
    """계좌의 거래소 시간대(IANA 이름). 엔진은 읽은 계좌의 값을 채운다
    (못 읽으면 거부한다)."""

    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        from ante.account.scoping import require_account_id

        self.account_id = require_account_id(
            self.account_id, context="rule_context.__post_init__"
        )


@dataclass
class EvaluationResult:
    """전체 룰 평가 종합 결과."""

    overall_result: RuleResult
    evaluations: list[RuleEvaluation] = field(default_factory=list)
    rejection_reason: str = ""
    actions: list[RuleAction] = field(default_factory=list)

    @property
    def refusal(self) -> Refusal | None:
        """거부한 룰이 적은 까닭. 평가는 거부에서 끝나므로 마지막 평가의 것이다."""
        return self.evaluations[-1].refusal if self.evaluations else None


COMMON_CONFIG_KEYS: frozenset[str] = frozenset(
    {"type", "id", "name", "description", "priority", "enabled"}
)


class Rule(ABC):
    """룰 추상 기본 클래스."""

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset()
    FILL_SCOPE: ClassVar[FillScope] = FillScope.ACCOUNT
    """읽는 값에서 빠진 체결이 있으면 막을 매수의 범위. 정하지 않으면 계좌 전체다."""

    def __init__(self, rule_id: str, config: dict[str, Any]) -> None:
        """config에서 name·description·priority·enabled를 읽는다.

        없으면 각각 ``rule_id``·``""``·``0``·``True``.
        """
        self.rule_id = rule_id
        self.config = config
        self.name: str = config.get("name", rule_id)
        self.description: str = config.get("description", "")
        self.priority: int = config.get("priority", 0)
        self.enabled: bool = config.get("enabled", True)

    @abstractmethod
    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        """룰 평가 로직."""
        ...

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        """룰 파라미터의 유효성을 검증한다.

        Args:
            params: 검증할 config 파라미터 딕셔너리.

        Returns:
            에러 메시지 리스트. 비어 있으면 유효.
        """
        return []

    @classmethod
    def config_errors(cls, cfg: dict[str, Any]) -> list[str]:
        """룰 항목 config의 오류를 정해진 순서로 돌려준다.

        모르는 key(공통 key와 ``CONFIG_KEYS`` 밖, 값은 싣지 않는다), 문자열이 아닌
        ``id``, ``validate_config`` 의 결과 순이다. 비어 있으면 유효.
        """
        rule_type = cfg.get("type")
        rule_keys = ", ".join(sorted(cls.CONFIG_KEYS))
        unknown = sorted(cfg.keys() - COMMON_CONFIG_KEYS - cls.CONFIG_KEYS, key=repr)
        errors = [
            f"{key!r} is not a config key of {rule_type} (rule keys: {rule_keys})"
            for key in unknown
        ]
        if "id" in cfg and not isinstance(cfg["id"], str):
            errors.append("id must be a string")
        return errors + cls.validate_config(cfg)

    def is_applicable(self, context: RuleContext) -> bool:
        """이 룰이 해당 상황에 적용되는지 확인. 기본은 ``self.enabled``."""
        return self.enabled
