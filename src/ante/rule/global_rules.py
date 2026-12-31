"""계좌 룰 — 계좌 레벨에서 모든 봇에 적용되는 룰."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from ante.broker.unfit_fills import FillScope
from ante.core import clock
from ante.rule.base import Rule, RuleAction, RuleContext, RuleEvaluation, RuleResult
from ante.rule.exceptions import RuleConfigError
from ante.rule.refusals import Refusal

if TYPE_CHECKING:
    from datetime import time


def _is_finite_numeric(value: Any) -> bool:
    """``value`` 가 finite int/float 인지 판정(bool·거대 ``int`` 는 False)."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError, TypeError):
        return False


class DailyLossLimitRule(Rule):
    """일일 손실 한도 초과 시 계좌 중지."""

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset({"max_daily_loss_percent"})
    FILL_SCOPE: ClassVar[FillScope] = FillScope.ACCOUNT

    _PARAM_LIMITS: dict[str, float] = {
        "max_daily_loss_percent": 1,
    }

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        for key, upper in cls._PARAM_LIMITS.items():
            if key in params:
                v = params[key]
                if not _is_finite_numeric(v):
                    errors.append(f"{key} must be a finite number")
                elif v < 0:
                    errors.append(f"{key} must be >= 0")
                elif v > upper:
                    errors.append(f"{key} must be <= {upper}")
        return errors

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        max_daily_loss = self.config.get("max_daily_loss_percent", 0.05)

        if context.daily_pnl < 0 and context.prev_day_total_asset > 0:
            daily_loss_percent = abs(context.daily_pnl) / context.prev_day_total_asset

            if daily_loss_percent > max_daily_loss:
                if context.side == "sell":
                    return RuleEvaluation(
                        rule_id=self.rule_id,
                        rule_name=self.name,
                        result=RuleResult.PASS,
                        action=RuleAction.LOG,
                        message=(
                            f"Daily loss limit exceeded "
                            f"({daily_loss_percent:.2%} > {max_daily_loss:.2%}) "
                            f"but sell order is allowed for position liquidation"
                        ),
                        metadata={
                            "daily_loss_percent": daily_loss_percent,
                            "max_daily_loss_percent": max_daily_loss,
                            "daily_pnl": context.daily_pnl,
                            "prev_day_total_asset": context.prev_day_total_asset,
                        },
                    )

                return RuleEvaluation(
                    rule_id=self.rule_id,
                    rule_name=self.name,
                    result=RuleResult.REJECT,
                    refusal=Refusal.DAILY_LOSS,
                    action=RuleAction.NOTIFY,
                    message=(
                        f"Daily loss limit exceeded: "
                        f"{daily_loss_percent:.2%} > {max_daily_loss:.2%}. "
                        f"Buy orders blocked. Sell orders are still allowed."
                    ),
                    metadata={
                        "daily_loss_percent": daily_loss_percent,
                        "max_daily_loss_percent": max_daily_loss,
                        "daily_pnl": context.daily_pnl,
                        "prev_day_total_asset": context.prev_day_total_asset,
                    },
                )

        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="Daily loss within limits",
        )


class TotalExposureLimitRule(Rule):
    """총 포지션 노출 한도 초과 시 거래 제한."""

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"max_exposure_percent", "max_exposure_amount"}
    )
    FILL_SCOPE: ClassVar[FillScope] = FillScope.ACCOUNT

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        if "max_exposure_percent" in params:
            v = params["max_exposure_percent"]
            if not _is_finite_numeric(v):
                errors.append("max_exposure_percent must be a finite number")
            elif v < 0:
                errors.append("max_exposure_percent must be >= 0")
            elif v > 1:
                errors.append("max_exposure_percent must be <= 1")
        if "max_exposure_amount" in params:
            v = params["max_exposure_amount"]
            if not _is_finite_numeric(v):
                errors.append("max_exposure_amount must be a finite number")
            elif v < 0:
                errors.append("max_exposure_amount must be >= 0")
        return errors

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        if context.side == "sell":
            return RuleEvaluation(
                rule_id=self.rule_id,
                rule_name=self.name,
                result=RuleResult.PASS,
                action=RuleAction.LOG,
                message="Sell order is always allowed for position liquidation",
            )

        if context.exposure_unavailable:
            return RuleEvaluation(
                rule_id=self.rule_id,
                rule_name=self.name,
                result=RuleResult.REJECT,
                refusal=Refusal.EXPOSURE_UNAVAILABLE,
                action=RuleAction.LOG,
                message=(
                    f"Total exposure cannot be judged: {context.exposure_unavailable}. "
                    f"Buy orders blocked. Sell orders are still allowed."
                ),
                metadata={"exposure_unavailable": context.exposure_unavailable},
            )

        max_exposure_percent = self.config.get("max_exposure_percent", 0.20)
        max_exposure_amount = self.config.get("max_exposure_amount", float("inf"))

        order_value = context.quantity * context.current_price
        expected_exposure = context.total_exposure + order_value

        if context.total_asset > 0:
            exposure_limit = min(
                max_exposure_amount,
                context.total_asset * max_exposure_percent,
            )

            if expected_exposure > exposure_limit:
                return RuleEvaluation(
                    rule_id=self.rule_id,
                    rule_name=self.name,
                    result=RuleResult.REJECT,
                    refusal=Refusal.TOTAL_EXPOSURE,
                    action=RuleAction.NOTIFY,
                    message=(
                        f"Total exposure would exceed limit: "
                        f"{expected_exposure:.2f} > {exposure_limit:.2f}. "
                        f"Buy orders blocked. Sell orders are still allowed."
                    ),
                    metadata={
                        "total_exposure": context.total_exposure,
                        "expected_exposure": expected_exposure,
                        "exposure_limit": exposure_limit,
                        "total_asset": context.total_asset,
                    },
                )

        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="Exposure within limits",
        )


_HOURS_FORMAT_ERROR = "allowed_hours must be 'HH:MM-HH:MM' format"
_HOURS_ORDER_ERROR = "allowed_hours start must not be later than its end"
_TIMEZONE_TYPE_ERROR = "timezone must be a string"


class _TradingWindow(NamedTuple):
    """설정의 허용 구간과 그 표기."""

    start: time
    end: time
    label: str


def _parse_trading_hours(value: Any, zone: Any) -> tuple[_TradingWindow | None, str]:
    """거래 시간 설정을 (구간 또는 없음, 시간대)로. 형식 밖은 ``ValueError``."""
    from datetime import time

    if not isinstance(value, str):
        raise ValueError(_HOURS_FORMAT_ERROR)
    if not isinstance(zone, str):
        raise ValueError(_TIMEZONE_TYPE_ERROR)
    if not value:
        return None, zone
    parts = value.split("-")
    if len(parts) != 2:
        raise ValueError(_HOURS_FORMAT_ERROR)
    start_str, end_str = parts[0].strip(), parts[1].strip()
    try:
        start, end = time.fromisoformat(start_str), time.fromisoformat(end_str)
    except ValueError:
        raise ValueError(_HOURS_FORMAT_ERROR) from None
    if start.tzinfo is not None or end.tzinfo is not None:
        raise ValueError(_HOURS_FORMAT_ERROR)
    if start > end:
        raise ValueError(_HOURS_ORDER_ERROR)
    return _TradingWindow(start, end, f"{start_str}-{end_str}"), zone


class TradingHoursRule(Rule):
    """거래 허용 시간 외 거래 차단.

    테스트 용이성을 위해 현재 시각을 context.metadata["current_time"]에서
    받을 수 있다. 없으면 실제 시각을 사용한다.
    """

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset({"allowed_hours", "timezone"})
    FILL_SCOPE: ClassVar[FillScope] = FillScope.NONE

    def __init__(self, rule_id: str, config: dict[str, Any]) -> None:
        """설정을 한 번 해석해 담는다. 형식 밖이면 ``RuleConfigError``."""
        super().__init__(rule_id, config)
        try:
            self._window, self._timezone = _parse_trading_hours(
                self.config.get("allowed_hours", ""),
                self.config.get("timezone", "Asia/Seoul"),
            )
        except ValueError as exc:
            raise RuleConfigError(f"룰 config 검증 실패: {exc}") from None

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        try:
            _parse_trading_hours(
                params.get("allowed_hours", ""), params.get("timezone", "Asia/Seoul")
            )
        except ValueError as exc:
            return [str(exc)]
        return []

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        from datetime import datetime, time
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        _default_start, _default_end = "09:00", "15:30"
        context_overridden = (
            context.trading_hours_start != _default_start
            or context.trading_hours_end != _default_end
        )

        if context_overridden:
            start_str = context.trading_hours_start
            end_str = context.trading_hours_end
        else:
            start_str = _default_start
            end_str = _default_end
        window = None if context_overridden else self._window

        timezone_str = context.timezone or self._timezone

        now = context.metadata.get("current_time")
        if now is None:
            try:
                tz = ZoneInfo(timezone_str)
            except (ZoneInfoNotFoundError, ValueError):
                return RuleEvaluation(
                    rule_id=self.rule_id,
                    rule_name=self.name,
                    result=RuleResult.REJECT,
                    refusal=Refusal.TRADING_HOURS_TIMEZONE,
                    action=RuleAction.LOG,
                    message=(
                        f"Trading rejected for bot {context.bot_id!r} "
                        f"(account {context.account_id!r}): "
                        f"invalid account timezone {timezone_str!r}. "
                        f"Repair via `ante account repair-timezone "
                        f"{context.account_id} <new_iana_timezone>` (cold-path)."
                    ),
                    metadata={
                        "invalid_timezone": timezone_str,
                        "account_id": context.account_id,
                        "bot_id": context.bot_id,
                        "reject_code": "TRADING_HOURS_INVALID_TIMEZONE",
                    },
                )
            now = clock.now(tz)

        current_time = now.time() if isinstance(now, datetime) else now

        if window is None:
            start_time = time.fromisoformat(start_str)
            end_time = time.fromisoformat(end_str)
            allowed_hours = f"{start_str}-{end_str}"
        else:
            start_time, end_time, allowed_hours = window

        if not (start_time <= current_time <= end_time):
            return RuleEvaluation(
                rule_id=self.rule_id,
                rule_name=self.name,
                result=RuleResult.REJECT,
                refusal=Refusal.TRADING_HOURS_CLOSED,
                action=RuleAction.LOG,
                message=(
                    f"Trading not allowed at {current_time.isoformat()} "
                    f"(allowed: {allowed_hours})"
                ),
                metadata={
                    "current_time": current_time.isoformat(),
                    "allowed_hours": allowed_hours,
                },
            )

        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="Within trading hours",
        )
