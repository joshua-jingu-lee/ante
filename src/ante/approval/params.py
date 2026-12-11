"""결재 요청 매개변수의 유형별 모델과 그 parse 입구 (#3547)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    TypeAdapter,
    ValidationError,
)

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


def _checked_amount(value: int | float) -> int | float:
    """금액 판정을 지나면 원값을 그대로, 아니면 ValueError."""
    if _budget_change_amount(value) is None:
        raise ValueError("budget amount")
    return value


BudgetAmount = Annotated[int | float, AfterValidator(_checked_amount)]
_BUDGET_AMOUNT: TypeAdapter[int | float] = TypeAdapter(
    BudgetAmount, config=ConfigDict(strict=True, allow_inf_nan=False)
)


class ApprovalParams(BaseModel):
    """결재 매개변수 모델의 엄격한 기반 — 최상위의 모르는 키는 무시한다."""

    model_config = ConfigDict(
        strict=True,
        allow_inf_nan=False,
        hide_input_in_errors=True,
        frozen=True,
        extra="ignore",
    )


class BudgetChangeParams(ApprovalParams):
    """예산 변경의 매개변수. 계좌는 모델 밖에서 먼저 판정한다."""

    bot_id: Annotated[StrictStr, Field(min_length=1)]
    amount: BudgetAmount
    current: Any = None


def account_id_of(params: Mapping[str, Any]) -> Any:
    """계좌 판정에 넘길 ``account_id``의 원값(없으면 None)."""
    return params.get("account_id")


def parse_budget_change(
    params: Mapping[str, Any], *, check_current: bool
) -> BudgetChangeParams:
    """예산 변경의 매개변수를 모델로 읽는다.

    형식 위반은 필드 선언 순서의 첫 오류 하나의 고정 문장으로
    ``ValueError``를 낸다. ``check_current``면 키가 있는
    ``current``도 금액과 같은 판정으로 본다.
    """
    try:
        parsed = BudgetChangeParams.model_validate(params)
    except ValidationError as exc:
        field = str(exc.errors()[0]["loc"][0])
        raise ValueError(_BUDGET_MESSAGES[field]) from None
    if check_current and "current" in parsed.model_fields_set:
        try:
            _BUDGET_AMOUNT.validate_python(parsed.current)
        except ValidationError:
            raise ValueError(_BUDGET_MESSAGES["current"]) from None
    return parsed
