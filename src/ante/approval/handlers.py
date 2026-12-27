from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ante.approval.models import ValidationResult
from ante.approval.params import (
    account_id_of,
    parse_bot_create,
    parse_bot_strategy,
    parse_bot_target,
    parse_budget_change,
    parse_rule_change,
    parse_strategy_ref,
    require_approval_account_id,
)
from ante.bot.config import BotConfig, BotStatus
from ante.bot.exceptions import BotNotFoundError, InvalidBotIdError
from ante.bot.lifecycle import ALIVE_SHOWN, IntentReason
from ante.bot.manager import require_budget_target
from ante.core.account_id import InvalidAccountIdError
from ante.core.amounts import movable
from ante.core.money import money
from ante.report.models import ReportStatus
from ante.strategy.registry import StrategyStatus

if TYPE_CHECKING:
    from ante.approval.params import BotCreateParams, RuleChangeParams
    from ante.bot.manager import BotManager
    from ante.config.dynamic import DynamicConfigService
    from ante.eventbus.bus import EventBus
    from ante.report.store import ReportStore
    from ante.rule.manager import RuleEngineManager
    from ante.strategy.registry import StrategyRecord, StrategyRegistry
    from ante.trade.position import PositionHistory
    from ante.treasury.manager import TreasuryManager
    from ante.treasury.treasury import Treasury


class ApprovalDeps(Protocol):
    report_store: ReportStore
    strategy_registry: StrategyRegistry
    bot_manager: BotManager
    treasury_manager: TreasuryManager
    rule_engine_manager: RuleEngineManager
    position_history: PositionHistory
    eventbus: EventBus | None
    dynamic_config: DynamicConfigService | None


def _approval_account_id(params: dict[str, Any], *, context: str) -> str:
    """approval params 에서 검증된 account_id 를 추출."""
    return require_approval_account_id(account_id_of(params), context=context)


def _treasury_of(s: ApprovalDeps, account_id: str) -> Treasury:
    """계좌의 Treasury(없으면 KeyError)."""
    return s.treasury_manager.get(account_id)


async def _adopted_strategy_failures(
    s: ApprovalDeps, strategy_id: str
) -> list[ValidationResult]:
    """전략이 없거나 adopted 상태가 아니면 fail 결과를 돌려준다."""
    record = await s.strategy_registry.get(strategy_id)
    if record is None:
        return [
            ValidationResult(
                "fail",
                f"전략을 찾을 수 없습니다: {strategy_id}",
                "system:strategy_registry",
            )
        ]
    if record.status != StrategyStatus.ADOPTED:
        return [
            ValidationResult(
                "fail",
                f"전략이 adopted 상태가 아닙니다: {strategy_id}",
                "system:strategy_registry",
            )
        ]
    return []


async def _require_adopted_strategy(
    s: ApprovalDeps, strategy_id: str
) -> StrategyRecord:
    """전략이 없거나 adopted 상태가 아니면 ValueError를 낸다."""
    record = await s.strategy_registry.get(strategy_id)
    if record is None:
        raise ValueError(f"전략을 찾을 수 없습니다: {strategy_id}")
    if record.status != StrategyStatus.ADOPTED:
        raise ValueError(
            f"전략이 adopted 상태가 아닙니다: {strategy_id} ({record.status})"
        )
    return record


async def _strategy_record(s: ApprovalDeps, strategy_id: Any) -> StrategyRecord | None:
    """전략 레지스트리의 레코드(없으면 None)."""
    return await s.strategy_registry.get(strategy_id)


def _rule_change_target(
    s: ApprovalDeps, params: dict[str, Any], *, context: str
) -> tuple[str, str, RuleChangeParams]:
    """rule_change의 (계좌, 전략, 모델). 봇이 없거나 다른 계좌의 봇이면 ValueError."""
    account_id = _approval_account_id(params, context=context)
    parsed = parse_rule_change(params)
    bot_id = parsed.bot_id
    bot = s.bot_manager.get_bot(bot_id) if isinstance(bot_id, str) else None
    if bot is None:
        raise ValueError(f"봇이 존재하지 않음: {bot_id!r}")
    if bot.config.account_id != account_id:
        raise ValueError(f"봇 {bot_id!r}은 계좌 {account_id!r}의 봇이 아닙니다")
    return account_id, bot.config.strategy_id, parsed


async def _exec_rule_change(s: ApprovalDeps, params: dict[str, Any]) -> None:
    account_id, strategy_id, parsed = _rule_change_target(
        s, params, context="approval.rule_change.exec"
    )
    rules = parsed.rules
    if not isinstance(rules, list):
        raise ValueError("rule_change params.rules는 규칙 리스트여야 합니다")
    await s.rule_engine_manager.store_strategy_rules(
        dynamic_config=s.dynamic_config,
        account_id=account_id,
        strategy_id=strategy_id,
        rules=rules,
        changed_by="approval:rule_change",
    )


async def _exec_budget_change(s: ApprovalDeps, params: dict[str, Any]) -> None:
    account_id = _approval_account_id(params, context="approval.budget_change.exec")
    parsed = parse_budget_change(params, check_current=False)
    treasury = _treasury_of(s, account_id)
    require_budget_target(
        s.bot_manager,
        parsed.bot_id,
        account_id,
        context="approval.budget_change.exec",
    )
    await treasury.update_budget(parsed.bot_id, parsed.amount)


async def _exec_strategy_adopt(s: ApprovalDeps, params: dict[str, Any]) -> None:
    parsed = parse_strategy_ref("strategy_adopt", params, check_report=False)
    report_id = parsed.require("report_id")
    strategy_id = parsed.require("strategy_id")
    await s.strategy_registry.adopt_via_approval(strategy_id)
    await s.report_store.update_status(report_id, ReportStatus.ADOPTED)
    from ante.eventbus.events import NotificationEvent

    rec = await _strategy_record(s, strategy_id)
    name = rec.name if rec else strategy_id
    ver = rec.version if rec else "unknown"
    if s.eventbus is not None:
        await s.eventbus.publish(
            NotificationEvent(
                level="info",
                title="전략 채택",
                message=(
                    f"전략이 채택되었습니다: '{name}' (v{ver}). "
                    "봇에 배정할 수 있습니다."
                ),
                category="strategy",
            )
        )


async def _exec_strategy_retire(s: ApprovalDeps, params: dict[str, Any]) -> None:
    parsed = parse_strategy_ref("strategy_retire", params, check_report=False)
    await s.report_store.update_status(
        parsed.require("report_id"), ReportStatus.ARCHIVED
    )
    strategy_id = parsed.require("strategy_id")
    await s.strategy_registry.update_status(strategy_id, StrategyStatus.ARCHIVED)
    from ante.eventbus.events import NotificationEvent

    rec = await _strategy_record(s, strategy_id)
    name = rec.name if rec else strategy_id
    ver = rec.version if rec else "unknown"
    if s.eventbus is not None:
        await s.eventbus.publish(
            NotificationEvent(
                level="info",
                title="전략 폐기",
                message=f"전략이 보관 처리되었습니다: '{name}' (v{ver}).",
                category="strategy",
            )
        )


def _bot_config(parsed: BotCreateParams) -> BotConfig:
    """검증된 봇 생성의 설정을 ``BotManager.create_bot``의 봇 설정으로."""
    return BotConfig(
        bot_id=parsed.bot_id,
        strategy_id=parsed.strategy_id,
        name=parsed.name,
        account_id=parsed.account_id,
        interval_seconds=parsed.interval_seconds,
    )


async def _exec_bot_create(s: ApprovalDeps, params: dict[str, Any]) -> None:
    from ante.strategy.loader import StrategyLoader

    config = _bot_config(parse_bot_create(params))
    record = await _require_adopted_strategy(s, config.strategy_id)

    strategy_cls = StrategyLoader.load(Path(record.filepath))
    await s.bot_manager.create_bot(
        config=config,
        strategy_cls=strategy_cls,
        source_path=Path(record.filepath),
    )


async def _exec_bot_assign_strategy(s: ApprovalDeps, params: dict[str, Any]) -> None:
    parsed = parse_bot_strategy("bot_assign_strategy", params)
    bot_id = parsed.require("bot_id")
    strategy_id = parsed.require("strategy_id")
    await _require_adopted_strategy(s, strategy_id)
    await s.bot_manager.assign_strategy(bot_id, strategy_id)


async def _exec_bot_change_strategy(s: ApprovalDeps, params: dict[str, Any]) -> None:
    parsed = parse_bot_strategy("bot_change_strategy", params)
    bot_id = parsed.require("bot_id")
    strategy_id = parsed.require("strategy_id")
    await _require_adopted_strategy(s, strategy_id)
    await s.bot_manager.change_strategy(bot_id, strategy_id)


async def _exec_bot_stop_idempotent(s: ApprovalDeps, params: dict[str, Any]) -> None:
    """approval ``bot_stop`` executor (멈춘 봇의 정지는 관리자가 성공으로 답한다)."""
    await s.bot_manager.stop_bot(
        parse_bot_target("bot_stop", params).require("bot_id"),
        reason=IntentReason.APPROVAL,
    )


async def _report_mismatch(
    s: ApprovalDeps, report_id: str, record: StrategyRecord
) -> list[ValidationResult]:
    """리포트가 없거나 전략 이름·버전이 record와 다르면 fail 결과를 돌려준다."""
    report = await s.report_store.get(report_id)
    if report is None:
        return [
            ValidationResult(
                "fail", f"리포트를 찾을 수 없습니다: {report_id}", "system"
            )
        ]
    if report.strategy_name != record.name or report.strategy_version != record.version:
        return [
            ValidationResult(
                "fail",
                f"리포트가 전략과 맞지 않습니다: {report_id} "
                f"(전략 이름 {record.name!r}, 버전 {record.version!r})",
                "system",
            )
        ]
    return []


async def _validate_strategy_adopt(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """전략 채택 사전 검증: 전략 존재·등록 상태, 리포트 존재와 전략 이름·버전 일치."""
    try:
        parsed = parse_strategy_ref("strategy_adopt", params, check_report=True)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    strategy_id = parsed.lookup("strategy_id")
    if not strategy_id:
        return [ValidationResult("fail", "strategy_id가 누락되었습니다", "system")]
    report_id = parsed.lookup("report_id")
    if not report_id:
        return [ValidationResult("fail", "report_id가 누락되었습니다", "system")]
    record = await _strategy_record(s, strategy_id)
    if record is None:
        return [ValidationResult("fail", "전략을 찾을 수 없습니다", "system")]
    if record.status == StrategyStatus.ADOPTED:
        return [ValidationResult("fail", "이미 채택된 전략입니다", "system")]
    if record.status != StrategyStatus.REGISTERED:
        return [ValidationResult("fail", "이미 보관된 전략입니다", "system")]
    mismatch = await _report_mismatch(s, report_id, record)
    if mismatch:
        return mismatch
    return [ValidationResult("pass", "", "system")]


async def _validate_strategy_retire(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """전략 폐기 사전 검증: 전략 존재·미보관, 리포트 존재와 전략 이름·버전 일치."""
    try:
        parsed = parse_strategy_ref("strategy_retire", params, check_report=True)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    strategy_id = parsed.lookup("strategy_id")
    if not strategy_id:
        return [ValidationResult("fail", "strategy_id가 누락되었습니다", "system")]
    report_id = parsed.lookup("report_id")
    if not report_id:
        return [ValidationResult("fail", "report_id가 누락되었습니다", "system")]
    record = await _strategy_record(s, strategy_id)
    if record is None:
        return [ValidationResult("fail", "전략을 찾을 수 없습니다", "system")]
    if record.status == StrategyStatus.ARCHIVED:
        return [ValidationResult("fail", "이미 보관된 전략입니다", "system")]
    mismatch = await _report_mismatch(s, report_id, record)
    if mismatch:
        return mismatch
    return [ValidationResult("pass", "", "system")]


async def _validate_bot_create(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """봇 생성 사전 검증: 전략 adopted 상태, 동일 봇 미존재."""
    results: list[ValidationResult] = []
    try:
        config = parse_bot_create(params)
    except InvalidBotIdError:
        raise
    except Exception as e:
        return [ValidationResult("fail", str(e), "system:bot_manager")]

    bot_id = config.bot_id
    if bot_id and await s.bot_manager.is_bot_id_taken(bot_id):
        results.append(
            ValidationResult(
                "fail",
                f"동일 ID의 봇이 이미 존재: {bot_id}",
                "system:bot_manager",
            )
        )
    results.extend(await _adopted_strategy_failures(s, config.strategy_id))
    return results or [ValidationResult("pass", "", "system:bot_manager")]


def _validate_bot_delete(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """봇 삭제 사전 검증: stopped 상태, 보유 포지션 없음."""
    try:
        parsed = parse_bot_target("bot_delete", params)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    results: list[ValidationResult] = []
    bot_id = parsed.lookup("bot_id")
    bot = s.bot_manager.get_bot(bot_id)
    if not bot:
        return [ValidationResult("fail", "봇이 존재하지 않음", "system:bot_manager")]
    if bot.status != BotStatus.STOPPED:
        results.append(
            ValidationResult(
                "fail",
                f"봇이 {bot.status} 상태 (stopped 필요)",
                "system:bot_manager",
            )
        )
    positions = s.position_history.get_positions_sync(
        bot_id, account_id=bot.config.account_id
    )
    if positions:
        results.append(
            ValidationResult(
                "fail",
                f"보유 포지션 {len(positions)}건 존재",
                "system:trade",
            )
        )
    return results or [ValidationResult("pass", "", "system:bot_manager")]


async def _validate_bot_change_strategy(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """봇 전략 변경 사전 검증: 실행 중·정지 중이 아닌 봇, 전략 adopted 상태 확인."""
    try:
        parsed = parse_bot_strategy("bot_change_strategy", params)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    results: list[ValidationResult] = []
    bot_id = parsed.lookup("bot_id")
    bot = s.bot_manager.get_bot(bot_id)
    if not bot:
        return [ValidationResult("fail", "봇이 존재하지 않음", "system:bot_manager")]
    if bot.status in ALIVE_SHOWN:
        results.append(
            ValidationResult(
                "fail",
                f"봇이 {bot.status} 상태 (created/stopped/error 필요)",
                "system:bot_manager",
            )
        )
    strategy_id = parsed.strategy_id or ""
    results.extend(await _adopted_strategy_failures(s, strategy_id))
    return results or [ValidationResult("pass", "", "system:bot_manager")]


async def _validate_bot_assign_strategy(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """봇 전략 배정 사전 검증: 봇 존재, 전략 adopted 상태 확인."""
    try:
        parsed = parse_bot_strategy("bot_assign_strategy", params)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    if not s.bot_manager.get_bot(parsed.lookup("bot_id")):
        return [ValidationResult("fail", "봇이 존재하지 않음", "system:bot_manager")]
    strategy_id = parsed.strategy_id or ""
    results = await _adopted_strategy_failures(s, strategy_id)
    return results or [ValidationResult("pass", "", "system:strategy_registry")]


def _validate_bot_resume(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """봇 재개 사전 검증: 봇이 있는지만 본다(재개는 멱등한 실행의 의도)."""
    try:
        parsed = parse_bot_target("bot_resume", params)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    if not s.bot_manager.get_bot(parsed.lookup("bot_id")):
        return [ValidationResult("fail", "봇이 존재하지 않음", "system:bot_manager")]
    return [ValidationResult("pass", "", "system:bot_manager")]


def _validate_bot_stop(params: dict[str, Any]) -> list[ValidationResult]:
    """봇 정지 사전 검증: ``bot_id``의 형식만 본다(봇의 존재는 보지 않는다)."""
    try:
        parse_bot_target("bot_stop", params)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system")]
    return [ValidationResult("pass", "", "system:bot_manager")]


def _budget_target_failure(
    s: ApprovalDeps, bot_id: str, account_id: str
) -> ValidationResult | None:
    """예산 변경의 봇이 없거나 다른 계좌의 봇이거나 삭제 중이면 fail 결과."""
    try:
        deleting = require_budget_target(
            s.bot_manager, bot_id, account_id, context="approval.budget_change.validate"
        )
    except BotNotFoundError:
        return ValidationResult("fail", "봇이 존재하지 않음", "system:bot_manager")
    except InvalidAccountIdError as e:
        return ValidationResult("fail", str(e), "system:bot_manager")
    if deleting:
        return ValidationResult(
            "fail",
            "삭제 중인 봇입니다 — 예산을 바꿀 수 없습니다",
            "system:bot_manager",
        )
    return None


def _validate_budget_change(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """예산 변경 사전 검증: 잔액 부족은 warn, account_id·Treasury·봇 문제는 fail."""
    from ante.account.errors import InvalidAccountIdError

    try:
        account_id = _approval_account_id(
            params, context="approval.budget_change.validate"
        )
    except (InvalidAccountIdError, ValueError) as e:
        return [ValidationResult("fail", str(e), "system:treasury")]
    try:
        treasury = _treasury_of(s, account_id)
    except KeyError:
        return [
            ValidationResult(
                "fail",
                f"계좌 '{account_id}'의 Treasury 없음",
                "system:treasury",
            )
        ]
    try:
        parsed = parse_budget_change(params, check_current=True)
    except ValueError as e:
        return [ValidationResult("fail", str(e), "system:treasury")]
    target = _budget_target_failure(s, parsed.bot_id, account_id)
    if target is not None:
        return [target]
    amount = float(parsed.amount)
    current = float(parsed.current if "current" in parsed.model_fields_set else 0)
    amount_diff = amount - current
    unallocated = treasury.unallocated
    if (
        amount_diff > 0
        and movable(amount_diff, unallocated, treasury.account_balance) is None
    ):
        return [
            ValidationResult(
                "warn",
                f"미할당 잔액({money(unallocated, treasury.currency)}) "
                f"< 증액분({money(amount_diff, treasury.currency)})",
                "system:treasury",
            )
        ]
    return [ValidationResult("pass", "", "system:treasury")]


def _validate_rule_change(
    s: ApprovalDeps, params: dict[str, Any]
) -> list[ValidationResult]:
    """규칙 변경 사전 검증: 봇·계좌 일치, 그 계좌의 엔진, 규칙 리스트의 생성."""
    try:
        account_id, _, parsed = _rule_change_target(
            s, params, context="approval.rule_change.validate"
        )
    except (ValueError, InvalidAccountIdError) as e:
        return [ValidationResult("fail", str(e), "system:bot_manager")]
    error = s.rule_engine_manager.strategy_rules_error(account_id, parsed.rules)
    if error is not None:
        return [ValidationResult("fail", error, "system:rule_engine")]
    return [ValidationResult("pass", "", "system:rule_engine")]


def build_executors(s: ApprovalDeps) -> dict[str, Any]:
    return {
        "strategy_adopt": partial(_exec_strategy_adopt, s),
        "strategy_retire": partial(_exec_strategy_retire, s),
        "bot_create": partial(_exec_bot_create, s),
        "bot_assign_strategy": partial(_exec_bot_assign_strategy, s),
        "bot_change_strategy": partial(_exec_bot_change_strategy, s),
        "bot_stop": partial(_exec_bot_stop_idempotent, s),
        "bot_resume": lambda params: s.bot_manager.resume_bot(
            parse_bot_target("bot_resume", params).require("bot_id")
        ),
        "bot_delete": lambda params: s.bot_manager.delete_bot(
            parse_bot_target("bot_delete", params).require("bot_id")
        ),
        "budget_change": partial(_exec_budget_change, s),
        "rule_change": partial(_exec_rule_change, s),
    }


def build_validators(s: ApprovalDeps) -> dict[str, Any]:
    return {
        "strategy_adopt": partial(_validate_strategy_adopt, s),
        "strategy_retire": partial(_validate_strategy_retire, s),
        "bot_create": partial(_validate_bot_create, s),
        "bot_delete": partial(_validate_bot_delete, s),
        "bot_change_strategy": partial(_validate_bot_change_strategy, s),
        "bot_assign_strategy": partial(_validate_bot_assign_strategy, s),
        "bot_resume": partial(_validate_bot_resume, s),
        "bot_stop": _validate_bot_stop,
        "budget_change": partial(_validate_budget_change, s),
        "rule_change": partial(_validate_rule_change, s),
    }
