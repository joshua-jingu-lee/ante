"""AutoApproveEvaluator — 결재 전결(자동 승인) 규칙 평가기."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from ante.account.models import TradingMode
from ante.approval.params import (
    account_id_of,
    approval_account_id,
    parse_budget_change,
)

if TYPE_CHECKING:
    from ante.account.models import Account

logger = logging.getLogger(__name__)

EXCLUDED_TYPES: frozenset[str] = frozenset({"strategy_adopt", "strategy_retire"})
AccountResolver = Callable[[str], Awaitable["Account | None"]]
AllocationResolver = Callable[[str, str], Awaitable["BudgetAllocation | None"]]


class BudgetAllocation(NamedTuple):
    """봇의 할당과 그 통화. 둘은 같은 Treasury에서 읽는다."""

    allocated: float
    currency: str


@dataclass(frozen=True)
class AutoApproveConfig:
    """전결 설정.

    system.toml의 [approval.auto_approve] 섹션에 대응한다.
    budget_change_max는 원화의 금액이다.
    """

    enabled: bool = False
    bot_stop: bool = True
    bot_create_virtual: bool = True
    budget_change_max: float = 5_000_000

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AutoApproveConfig:
        """dict에서 AutoApproveConfig 생성.

        Config.get("approval.auto_approve", {}) 결과를 받는다.
        """
        rules = data.get("rules", {})
        return cls(
            enabled=bool(data.get("enabled", False)),
            bot_stop=bool(rules.get("bot_stop", True)),
            bot_create_virtual=bool(rules.get("bot_create_virtual", True)),
            budget_change_max=float(rules.get("budget_change_max", 5_000_000)),
        )


@dataclass
class AutoApproveEvaluator:
    """결재 전결 규칙 평가기.

    ApprovalService.create() 호출 시, 요청 유형과 파라미터를 기반으로
    자동 승인 여부를 판단한다.
    """

    config: AutoApproveConfig = field(default_factory=AutoApproveConfig)
    account_resolver: AccountResolver | None = None
    allocation_resolver: AllocationResolver | None = None

    async def should_auto_approve(
        self, type: str, params: dict[str, Any] | None = None
    ) -> bool:
        """전결 조건 평가.

        Args:
            type: 결재 요청 유형 (예: "bot_stop", "budget_change")
            params: 유형별 실행 파라미터

        Returns:
            True이면 자동 승인 대상.
        """
        if not self.config.enabled:
            return False

        if type in EXCLUDED_TYPES:
            return False

        params = params or {}

        if type == "bot_stop" and self.config.bot_stop:
            return True

        if type == "bot_create" and self.config.bot_create_virtual:
            return await self._should_auto_approve_bot_create(params)

        if type == "budget_change" and self.config.budget_change_max > 0:
            return await self._should_auto_approve_budget_change(params)

        return False

    async def _should_auto_approve_budget_change(self, params: dict[str, Any]) -> bool:
        """실제 할당과 요청 금액의 차이 기반 budget_change 자동승인 판단."""
        if self.allocation_resolver is None:
            return False
        try:
            account_id = account_id_of(params)
        except ValueError:
            return False
        if not isinstance(account_id, str):
            return False
        try:
            parsed = parse_budget_change(params, check_current=False)
        except ValueError:
            return False
        bot_id = parsed.bot_id
        amount = float(parsed.amount)
        try:
            found = await self.allocation_resolver(account_id, bot_id)
        except Exception:
            logger.warning(
                "전결 판단용 할당 조회 실패: account_id=%s bot_id=%s",
                account_id,
                bot_id,
                exc_info=True,
            )
            return False
        if found is None:
            return False
        return (
            found.currency == "KRW"
            and abs(amount - found.allocated) <= self.config.budget_change_max
        )

    async def _should_auto_approve_bot_create(self, params: dict[str, Any]) -> bool:
        """Account.trading_mode 기반 bot_create 자동승인 판단."""
        if self.account_resolver is None:
            return False

        try:
            account_id = approval_account_id(params)
        except ValueError:
            return False
        if not isinstance(account_id, str) or not account_id:
            return False

        account = await self.account_resolver(account_id)
        if account is None:
            return False
        return account.trading_mode == TradingMode.VIRTUAL
