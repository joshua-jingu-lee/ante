"""전략별 룰 — 특정 봇/전략에만 적용되는 룰."""

from __future__ import annotations

from typing import Any, ClassVar

from ante.broker.unfit_fills import FillScope
from ante.rule.base import Rule, RuleAction, RuleContext, RuleEvaluation, RuleResult
from ante.rule.global_rules import _is_finite_numeric
from ante.rule.refusals import Refusal


class PositionSizeRule(Rule):
    """포지션 사이즈 제한."""

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"max_position_percent", "max_position_amount"}
    )
    FILL_SCOPE: ClassVar[FillScope] = FillScope.SYMBOL

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        if "max_position_percent" in params:
            v = params["max_position_percent"]
            if not _is_finite_numeric(v):
                errors.append("max_position_percent must be a finite number")
            elif v < 0:
                errors.append("max_position_percent must be >= 0")
            elif v > 1:
                errors.append("max_position_percent must be <= 1")
        if "max_position_amount" in params:
            v = params["max_position_amount"]
            if not _is_finite_numeric(v):
                errors.append("max_position_amount must be a finite number")
            elif v < 0:
                errors.append("max_position_amount must be >= 0")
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

        max_position_percent = self.config.get("max_position_percent", 0.10)
        max_position_amount = self.config.get("max_position_amount", float("inf"))

        current_position_value = abs(context.current_position * context.current_price)
        order_value = context.quantity * context.current_price
        total_position_value = current_position_value + order_value

        balance_limit = context.bot_allocated_budget * max_position_percent
        position_limit = min(max_position_amount, balance_limit)

        blocks_all = 0 in (max_position_percent, max_position_amount)

        if total_position_value > position_limit and (blocks_all or position_limit > 0):
            return RuleEvaluation(
                rule_id=self.rule_id,
                rule_name=self.name,
                result=RuleResult.REJECT,
                refusal=Refusal.POSITION_SIZE,
                action=RuleAction.NOTIFY,
                message=(
                    f"Position size would exceed limit: "
                    f"{total_position_value:.2f} > {position_limit:.2f}"
                ),
                metadata={
                    "current_position_value": current_position_value,
                    "order_value": order_value,
                    "total_position_value": total_position_value,
                    "position_limit": position_limit,
                },
            )

        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="Position size within limits",
        )


class UnrealizedLossLimitRule(Rule):
    """봇의 미실현 손실이 한도를 초과하면 추가 매수 차단.

    매도는 허용하여 포지션 정리가 가능하도록 한다.
    context.unrealized_pnl과 context.bot_allocated_budget을 참조.
    """

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset({"max_unrealized_loss_percent"})
    FILL_SCOPE: ClassVar[FillScope] = FillScope.BOT

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        if "max_unrealized_loss_percent" in params:
            v = params["max_unrealized_loss_percent"]
            if not _is_finite_numeric(v):
                errors.append("max_unrealized_loss_percent must be a finite number")
            elif v < 0:
                errors.append("max_unrealized_loss_percent must be >= 0")
            elif v > 1:
                errors.append("max_unrealized_loss_percent must be <= 1")
        return errors

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        max_loss_pct = self.config.get("max_unrealized_loss_percent", 0.10)

        unrealized_pnl = context.unrealized_pnl
        allocated_budget = context.bot_allocated_budget

        if allocated_budget > 0 and unrealized_pnl < 0 and context.side == "buy":
            loss_pct = abs(unrealized_pnl) / allocated_budget
            if loss_pct > max_loss_pct:
                return RuleEvaluation(
                    rule_id=self.rule_id,
                    rule_name=self.name,
                    result=RuleResult.REJECT,
                    refusal=Refusal.UNREALIZED_LOSS,
                    action=RuleAction.NOTIFY,
                    message=(
                        f"Unrealized loss {loss_pct:.1%} "
                        f"exceeds limit {max_loss_pct:.1%}"
                    ),
                    metadata={
                        "unrealized_pnl": unrealized_pnl,
                        "loss_percent": loss_pct,
                        "limit_percent": max_loss_pct,
                    },
                )

        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="Unrealized loss within limits",
        )


class TradeFrequencyRule(Rule):
    """단위 시간당 거래 빈도 제한. 매도는 허용한다.

    엔진이 매수 평가에 싣는 ``context.metadata["recent_trade_count"]``(직전
    60분의 체결 주문 수)를 참조하고, 그 키가 없는 매수는 거부한다.
    """

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset({"max_trades_per_hour"})
    FILL_SCOPE: ClassVar[FillScope] = FillScope.ACCOUNT

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        if "max_trades_per_hour" in params:
            v = params["max_trades_per_hour"]
            if not _is_finite_numeric(v):
                errors.append("max_trades_per_hour must be a finite number")
            elif v < 0:
                errors.append("max_trades_per_hour must be >= 0")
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

        max_trades = self.config.get("max_trades_per_hour", 10)

        if "recent_trade_count" not in context.metadata:
            return RuleEvaluation(
                rule_id=self.rule_id,
                rule_name=self.name,
                result=RuleResult.REJECT,
                refusal=Refusal.TRADE_COUNT_UNAVAILABLE,
                action=RuleAction.LOG,
                message="Recent trade count unavailable",
            )
        recent_trades = context.metadata["recent_trade_count"]

        if recent_trades >= max_trades:
            return RuleEvaluation(
                rule_id=self.rule_id,
                rule_name=self.name,
                result=RuleResult.REJECT,
                refusal=Refusal.TRADE_FREQUENCY,
                action=RuleAction.LOG,
                message=(
                    f"Trade frequency limit exceeded: {recent_trades} >= {max_trades}"
                ),
                metadata={
                    "recent_trades": recent_trades,
                    "max_trades_per_hour": max_trades,
                },
            )

        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="Trade frequency within limits",
        )
