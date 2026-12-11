"""결재 요청 매개변수의 유형별 모델과 그 parse 입구."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError

from ante.core.account_id import InvalidAccountIdError, require_account_id

NOT_AN_OBJECT_MESSAGE = "결재 params는 객체여야 합니다"
_BUDGET_AMOUNT_FORMAT = "불리언이 아닌 0 이상의 유한한 숫자여야 합니다"
_BUDGET_MESSAGES = {
    "bot_id": "budget_change params.bot_id는 비어 있지 않은 문자열이어야 합니다",
    "amount": f"budget_change params.amount는 {_BUDGET_AMOUNT_FORMAT}",
    "current": f"budget_change params.current는 {_BUDGET_AMOUNT_FORMAT}",
}


def _budget_change_amount(value: Any) -> float | None:
    """0 이상의 유한한 int·float 금액을 float 로, 그 밖은 None 으로 돌려준다."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        amount = float(value)
    except OverflowError:
        return None
    if not math.isfinite(amount) or amount < 0:
        return None
    return amount


def _checked_bot_id(value: Any) -> Any:
    """비어 있지 않은 문자열이면 원값을 그대로, 아니면 ValueError."""
    if not isinstance(value, str) or not value:
        raise ValueError("budget bot_id")
    return value


def _checked_amount(value: Any) -> Any:
    """금액 판정을 원값에 적용해 지나면 원값을 그대로, 아니면 ValueError."""
    if _budget_change_amount(value) is None:
        raise ValueError("budget amount")
    return value


def _is_off_text(value: Any) -> bool:
    """null 이 아니고 문자열이 아닌가."""
    return value is not None and not isinstance(value, str)


def _checked_text_ref(value: Any) -> Any:
    """null 이 아니면 문자열이어야 한다 — 지나면 원값을 그대로, 아니면 ValueError."""
    if _is_off_text(value):
        raise ValueError("text ref")
    return value


BudgetBotId = Annotated[Any, AfterValidator(_checked_bot_id)]
TextRef = Annotated[Any, AfterValidator(_checked_text_ref)]
BudgetAmount = Annotated[Any, AfterValidator(_checked_amount)]


class ApprovalParams(BaseModel):
    """결재 매개변수 모델의 공통 기반 — 최상위의 모르는 키는 무시한다.

    필드의 타입은 원값을 바꾸지 않고, 판정은 필드마다의 검사 함수가 한다.
    """

    model_config = ConfigDict(
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
        frozen=True,
        extra="ignore",
    )


class BudgetChangeParams(ApprovalParams):
    """예산 변경의 매개변수. 계좌는 모델 밖에서 먼저 판정한다."""

    bot_id: BudgetBotId
    amount: BudgetAmount
    current: Any = None


def _mapping(params: Any) -> Mapping[str, Any]:
    """객체이면 그대로, 아니면 고정 문장의 ValueError."""
    if not isinstance(params, Mapping):
        raise ValueError(NOT_AN_OBJECT_MESSAGE)
    return params


def account_id_of(params: Mapping[str, Any]) -> Any:
    """계좌 판정에 넘길 최상위 ``account_id``의 원값(없으면 None)."""
    return _mapping(params).get("account_id")


def approval_account_id(params: Mapping[str, Any]) -> Any:
    """결재가 먼저 보는 계좌의 원값.

    ``config``가 dict 이고 그 ``account_id``가 null 이 아니면 그것, 아니면 최상위
    ``account_id``(없으면 None). 객체가 아닌 매개변수는 고정 문장의 ``ValueError``.
    """
    config = _mapping(params).get("config")
    if isinstance(config, dict):
        candidate = config.get("account_id")
        if candidate is not None:
            return candidate
    return params.get("account_id")


def require_approval_account_id(value: Any, *, context: str) -> str:
    """계좌의 원값을 판정한다.

    null 이 아니고 문자열이 아니면 값을 되비추지 않는 고정 문장의
    ``InvalidAccountIdError``, 그 밖은 ``require_account_id``와 같다.
    """
    if value is not None and not isinstance(value, str):
        raise InvalidAccountIdError(f"({context}) account_id는 문자열이어야 합니다")
    return require_account_id(value, context=context)


def parse_budget_change(
    params: Mapping[str, Any], *, check_current: bool
) -> BudgetChangeParams:
    """예산 변경의 매개변수를 모델로 읽는다.

    형식 위반은 필드 선언 순서의 첫 오류 하나의 고정 문장으로
    ``ValueError``를 낸다. ``check_current``면 키가 있는
    ``current``도 금액과 같은 판정으로 본다. 판정은 원값에 적용하고
    모델은 원값을 그대로 담는다.
    """
    try:
        parsed = BudgetChangeParams.model_validate(dict(_mapping(params)))
    except ValidationError as exc:
        field = str(exc.errors()[0]["loc"][0])
        raise ValueError(_BUDGET_MESSAGES[field]) from None
    if check_current and "current" in parsed.model_fields_set:
        if _budget_change_amount(parsed.current) is None:
            raise ValueError(_BUDGET_MESSAGES["current"])
    return parsed


class KeyedParams(ApprovalParams):
    """키의 유무를 그대로 돌려주는 결재 매개변수 모델의 기반."""

    def lookup(self, key: str) -> Any:
        """키가 있으면 원값, 없으면 빈 문자열."""
        return getattr(self, key) if key in self.model_fields_set else ""

    def require(self, key: str) -> Any:
        """키가 있으면 원값, 없으면 ``KeyError(key)``."""
        if key not in self.model_fields_set:
            raise KeyError(key)
        return getattr(self, key)


class BotTargetParams(KeyedParams):
    """봇 정지·재개·삭제의 매개변수. 없음·null·빈 문자열은 형식이 맞는다."""

    bot_id: TextRef = None


class BotStrategyParams(KeyedParams):
    """봇 전략 배정·교체의 매개변수. 없음·null·빈 문자열은 형식이 맞는다."""

    bot_id: TextRef = None
    strategy_id: TextRef = None


def _format_error(approval_type: str, field: Any) -> ValueError:
    """문자열이어야 하는 키의 형식 오류의 고정 문장(값을 되비추지 않는다)."""
    return ValueError(f"{approval_type} params.{field}는 문자열이어야 합니다")


def parse_bot_target(approval_type: str, params: Mapping[str, Any]) -> BotTargetParams:
    """봇 정지·재개·삭제의 매개변수를 모델로 읽는다.

    ``bot_id``가 있고 null 이 아니면 문자열이어야 하고, 아니면 값을 되비추지 않는
    고정 문장으로 ``ValueError``를 낸다. 모델은 원값을 그대로 담는다.
    객체가 아닌 매개변수도 고정 문장의 ``ValueError``다.
    """
    try:
        return BotTargetParams.model_validate(dict(_mapping(params)))
    except ValidationError as exc:
        raise _format_error(approval_type, exc.errors()[0]["loc"][0]) from None


def parse_bot_strategy(
    approval_type: str, params: Mapping[str, Any]
) -> BotStrategyParams:
    """봇 전략 배정·교체의 매개변수를 모델로 읽는다.

    ``bot_id``·``strategy_id``가 있고 null 이 아니면 문자열이어야 하고, 아니면 필드
    선언 순서의 첫 오류 하나의 고정 문장으로 ``ValueError``를 낸다. 객체가 아닌
    매개변수는 ``parse_bot_target``과 같다.
    """
    try:
        return BotStrategyParams.model_validate(dict(_mapping(params)))
    except ValidationError as exc:
        raise _format_error(approval_type, exc.errors()[0]["loc"][0]) from None


class StrategyRefParams(KeyedParams):
    """전략 채택·폐기의 매개변수. 없음·null·빈 문자열은 형식이 맞는다."""

    strategy_id: TextRef = None
    report_id: Any = None


def parse_strategy_ref(
    approval_type: str, params: Mapping[str, Any], *, check_report: bool
) -> StrategyRefParams:
    """전략 채택·폐기의 매개변수를 모델로 읽는다.

    ``strategy_id``가 있고 null 이 아니면 문자열이어야 하고, ``check_report``면
    ``report_id``도 같다. 아니면 ``strategy_id`` 먼저의 첫 오류 하나의 고정 문장으로
    ``ValueError``를 낸다. 모델은 원값을 그대로 담는다. 객체가 아닌 매개변수는
    ``parse_bot_target``과 같다.
    """
    try:
        parsed = StrategyRefParams.model_validate(dict(_mapping(params)))
    except ValidationError as exc:
        raise _format_error(approval_type, exc.errors()[0]["loc"][0]) from None
    if check_report and _is_off_text(parsed.report_id):
        raise _format_error(approval_type, "report_id")
    return parsed


class RuleChangeParams(ApprovalParams):
    """규칙 변경의 매개변수. 판정 없이 원값만 담는다(없으면 None)."""

    bot_id: Any = None
    rules: Any = None


def parse_rule_change(params: Mapping[str, Any]) -> RuleChangeParams:
    """규칙 변경의 매개변수를 모델로 읽는다.

    형식은 보지 않는다. 객체가 아닌 매개변수는 ``parse_bot_target``과 같다.
    """
    return RuleChangeParams.model_validate(dict(_mapping(params)))
