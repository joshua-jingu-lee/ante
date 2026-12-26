"""RuleEngine — 2계층 룰 평가 엔진."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any, TypeGuard

from ante.account.errors import AccountDeletedException
from ante.account.gate import account_status_block_reason, build_not_ready_notification
from ante.broker.order_types import account_order_types
from ante.core import clock
from ante.core.market_data_vocab import is_krx_symbol
from ante.core.price import (
    SYNCED_PRICE_MISSING,
    SYNCED_PRICE_NON_FINITE_VALUATION,
    SYNCED_PRICE_STALE,
)
from ante.eventbus.events import NotificationEvent
from ante.rule.base import (
    EvaluationResult,
    Rule,
    RuleAction,
    RuleContext,
    RuleEvaluation,
    RuleResult,
)
from ante.rule.config_update import (
    account_rules_config_key,
    strategy_rules_config_key,
)
from ante.rule.exceptions import RuleConfigError
from ante.rule.global_rules import (
    DailyLossLimitRule,
    TotalExposureLimitRule,
    TradingHoursRule,
)
from ante.rule.strategy_rules import (
    PositionSizeRule,
    TradeFrequencyRule,
    UnrealizedLossLimitRule,
)

if TYPE_CHECKING:
    from ante.account.models import Account
    from ante.account.readiness import RuntimeReadinessRegistry
    from ante.account.service import AccountService
    from ante.eventbus.bus import EventBus
    from ante.eventbus.events import OrderRequestEvent
    from ante.instrument.service import InstrumentService
    from ante.trade.models import PositionSnapshot
    from ante.trade.order_tracker import OrderTracker
    from ante.trade.service import TradeService
    from ante.treasury.treasury import Treasury

logger = logging.getLogger(__name__)

_KST = timezone(timedelta(hours=9))

_MARKET_PRICE_TIMEOUT_SECONDS = 10.0

_TRADE_FREQUENCY_WINDOW = timedelta(minutes=60)

HOLDING_QUOTE_UNAVAILABLE_REASON = "holding_quote_unavailable"

STORED_APPLIED_ON_RESTART = "저장됐고 재기동 때 적용된다"

_VALID_ORDER_SIDES: frozenset[str] = frozenset({"buy", "sell"})

_NOTIFY_VALUE_MAX = 200

_REFUSAL_NOTICE_INTERVAL = timedelta(hours=6)


async def _await_or_nan(call: Callable[[], Awaitable[object]]) -> object:
    """``call()``을 기다린 값을, 예외면 ``math.nan``을 돌려준다."""
    try:
        return await call()
    except Exception:
        return math.nan


def _has_enabled_trade_frequency(rules: list[Rule]) -> bool:
    """켜진 ``TradeFrequencyRule``이 있는지."""
    return any(isinstance(r, TradeFrequencyRule) and r.enabled for r in rules)


def _has_enabled_unrealized_loss(rules: list[Rule]) -> bool:
    """켜진 ``UnrealizedLossLimitRule``이 있는지."""
    return any(isinstance(r, UnrealizedLossLimitRule) and r.enabled for r in rules)


def _changed_after(updated_at: object, since: datetime) -> bool:
    """UTC로 읽은 ``updated_at``이 ``since``보다 뒤이고 지금보다 뒤가 아닌지."""
    if not isinstance(updated_at, str) or not updated_at:
        return False
    try:
        parsed = datetime.fromisoformat(updated_at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return since < parsed <= clock.now(UTC)
    except (ValueError, TypeError, OverflowError):
        return False


def _is_finite_quantity(value: object) -> TypeGuard[int | float]:
    """``value``가 finite ``float``-호환 quantity인지 판정."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError, TypeError):
        return False


def _coerce_finite_quantity(value: object) -> float:
    """``OrderRejectedEvent.quantity`` payload용 안전한 finite ``float`` 변환."""
    if not _is_finite_quantity(value):
        return 0.0
    return float(value)


def _coerce_finite_optional_price(value: object) -> float | None:
    """``OrderRejectedEvent.price`` payload용 안전한 ``float | None`` 정규화."""
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        if not math.isfinite(value):
            return None
    except (OverflowError, ValueError, TypeError):
        return None
    return float(value)


def _safe_str(value: object) -> str:
    """``TEXT`` 바인딩용 ``str`` 정규화(비-str은 ``repr()``, 실패 시 placeholder)."""
    if isinstance(value, str):
        return value
    try:
        return repr(value)
    except Exception:
        return f"<unrenderable {type(value).__name__}>"


def _safe_repr(value: object, render: Callable[[object], str] = repr) -> str:
    """``reason`` 메시지 조립용 안전한 변환(기본 ``repr``)."""
    try:
        return render(value)
    except Exception:
        return f"<unrenderable {type(value).__name__}>"


def _code_span(value: object) -> str:
    """백틱을 지우고 길이를 줄여 Markdown 코드 스팬으로 감싼다."""
    text = _safe_str(value).replace("`", "")
    if len(text) > _NOTIFY_VALUE_MAX:
        text = text[:_NOTIFY_VALUE_MAX] + "…"
    return f"`{text}`"


def _order_type_refusal_reason(order_type: object, accepted: frozenset[str]) -> str:
    """받지 않는 유형의 거부 사유 — 받는 유형을 함께 적는다."""
    listed = ", ".join(sorted(accepted)) or "none"
    if not isinstance(order_type, str):
        return f"Invalid order type: {_safe_repr(order_type)} (accepted: {listed})"
    return (
        f"Order type not accepted by this account: {_safe_repr(order_type)} "
        f"(accepted: {listed})"
    )


def _refusal_notice_pace() -> str:
    """같은 거부를 다시 알리는 간격을 적은 알림의 끝줄."""
    hours = _REFUSAL_NOTICE_INTERVAL // timedelta(hours=1)
    return f"같은 주문의 거부는 {hours}시간 동안 다시 알리지 않습니다."


def _order_type_refusal_notification(
    account_id: str, event: OrderRequestEvent, accepted: frozenset[str]
) -> NotificationEvent:
    """받지 않는 유형의 거부 알림. 매도의 거부는 보유가 남으므로 error다."""
    selling = event.side == "sell"
    listed = ", ".join(_code_span(kind) for kind in sorted(accepted)) or "없음"
    return NotificationEvent(
        level="error" if selling else "warning",
        title="받지 않는 주문 유형 — 주문을 내지 않음",
        message=(
            f"계좌 {_code_span(account_id)} · 봇 {_code_span(event.bot_id)}\n"
            f"{'매도' if selling else '매수'} {_code_span(event.symbol)} · "
            f"유형 {_code_span(event.order_type)}\n"
            f"받는 유형: {listed}\n" + _refusal_notice_pace()
        ),
        category="trade",
    )


def _exception_detail(exc: BaseException) -> str:
    """예외의 ``str``, 비면 타입 이름, ``str``이 실패하면 placeholder."""
    return _safe_repr(exc, str) or type(exc).__name__


def _safe_order_id(value: object) -> str:
    """``OrderRejectedEvent.order_id`` 바인딩용 안전한 평문 ``str`` 변환."""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        try:
            return repr(value)
        except Exception:
            return f"<unrenderable {type(value).__name__}>"


def _build_safe_rejected_event(
    *,
    account_id: str,
    event: object,
    reason: str,
) -> Any:
    """모든 source 필드를 정규화한 fail-closed ``OrderRejectedEvent`` 빌더."""
    from ante.eventbus.events import OrderRejectedEvent

    return OrderRejectedEvent(
        account_id=account_id,
        order_id=_safe_order_id(getattr(event, "event_id", "")),
        bot_id=_safe_str(getattr(event, "bot_id", "")),
        strategy_id=_safe_str(getattr(event, "strategy_id", "")),
        symbol=_safe_str(getattr(event, "symbol", "")),
        side=_safe_str(getattr(event, "side", "")),
        quantity=_coerce_finite_quantity(getattr(event, "quantity", 0.0)),
        price=_coerce_finite_optional_price(getattr(event, "price", None)),
        order_type=_safe_str(getattr(event, "order_type", "")),
        reason=reason,
        exchange=_safe_str(getattr(event, "exchange", "KRX")),
    )


RULE_REGISTRY: dict[str, type[Rule]] = {
    "daily_loss_limit": DailyLossLimitRule,
    "total_exposure_limit": TotalExposureLimitRule,
    "trading_hours": TradingHoursRule,
    "position_size": PositionSizeRule,
    "unrealized_loss_limit": UnrealizedLossLimitRule,
    "trade_frequency": TradeFrequencyRule,
}


class RuleEngine:
    """2계층 룰 평가 엔진.

    계좌 룰(계좌 레벨)과 전략별 룰을 순차 평가하여
    OrderRequestEvent를 승인/거부한다.
    각 RuleEngine은 특정 account_id에 바인딩되며,
    해당 계좌의 이벤트만 처리한다.
    """

    def __init__(
        self,
        eventbus: EventBus,
        *,
        account_id: str,
        account_service: AccountService | None = None,
        treasury: Treasury | None = None,
        trade_service: TradeService | None = None,
        account: Account | None = None,
        order_tracker: OrderTracker | None = None,
        unrecovered_buy_guard_min_age: float = 60.0,
        allow_unrecovered_buy_overlap: bool = False,
        instrument_service: InstrumentService | None = None,
        runtime_readiness: RuntimeReadinessRegistry | None = None,
    ) -> None:
        from ante.account.scoping import require_account_id

        self._eventbus = eventbus
        self._account_id = require_account_id(
            account_id, context="rule_engine.__init__"
        )
        self._account_service = account_service
        self._treasury = treasury
        self._trade_service = trade_service
        self._order_tracker = order_tracker
        self._account = account
        self._instrument_service = instrument_service
        self._runtime_readiness = runtime_readiness

        self._unrecovered_buy_guard_min_age = unrecovered_buy_guard_min_age
        self._allow_unrecovered_buy_overlap_default = allow_unrecovered_buy_overlap
        self._allow_unrecovered_buy_overlap_by_bot: dict[str, bool] = {}

        self._account_rules: list[Rule] = []
        self._strategy_rules: dict[str, list[Rule]] = {}
        self._rules_unavailable_cause: str | None = None
        self._strategy_rules_unavailable_cause: str | None = None

        self._market_price_resolver: Callable[[str], Awaitable[float]] | None = None
        self._market_price_inflight: dict[str, tuple[asyncio.Task[Any], float]] = {}
        self._closed = False
        self._refusals_told: dict[tuple[str, ...], datetime] = {}

    @property
    def account_id(self) -> str:
        """바인딩된 계좌 ID."""
        return self._account_id

    @property
    def rules_unavailable(self) -> bool:
        """저장된 계좌 룰이나 전략별 룰을 읽지 못해 주문·정정을 막는 상태인지."""
        return (
            self._rules_unavailable_cause is not None
            or self._strategy_rules_unavailable_cause is not None
        )

    @property
    def rules_unavailable_cause(self) -> str | None:
        """막힌 원인(``not_list``|``read_error``|``invalid_item``). 아니면 ``None``."""
        return self._rules_unavailable_cause

    def mark_rules_unavailable(self, cause: str) -> None:
        """저장된 계좌 룰을 읽지 못한 상태로 둔다."""
        self._rules_unavailable_cause = cause

    @property
    def strategy_rules_unavailable_cause(self) -> str | None:
        """전략별 룰 쪽 차단 원인(``not_dict``|``read_error``|``invalid_item``)."""
        return self._strategy_rules_unavailable_cause

    def mark_strategy_rules_unavailable(self, cause: str) -> None:
        """저장된 전략별 룰을 읽지 못한 상태로 둔다."""
        self._strategy_rules_unavailable_cause = cause

    def strategy_rule_configs(self, strategy_id: str) -> list[dict[str, Any]]:
        """그 전략에 실린 룰의 설정 목록(우선순위 순서)."""
        return [rule.config for rule in self._strategy_rules.get(strategy_id, [])]

    def apply_stored_strategy_rules(self, value: object) -> None:
        """전략별 룰 저장값 전체를 만든 뒤에만 바꿔 끼우고 전략 쪽 차단을 푼다."""
        self._strategy_rules = build_strategy_rules(value)
        if self._strategy_rules_unavailable_cause is None:
            return
        self._strategy_rules_unavailable_cause = None
        logger.info("전략 룰 로드 실패 상태 해제: account=%s", self._account_id)

    def start(self) -> None:
        """EventBus 구독 등록."""
        from ante.eventbus.events import (
            ConfigChangedEvent,
            OrderModifyEvent,
            OrderRequestEvent,
        )

        self._eventbus.subscribe(
            OrderRequestEvent, self._on_order_request, priority=100
        )
        self._eventbus.subscribe(OrderModifyEvent, self._on_order_modify, priority=100)
        self._eventbus.subscribe(ConfigChangedEvent, self._on_config_changed)
        logger.info("RuleEngine 시작: account=%s", self._account_id)

    def add_account_rule(self, rule: Rule) -> None:
        """계좌 룰 추가. 추가 뒤 priority 오름차순으로 정렬한다."""
        self._account_rules.append(rule)
        self._account_rules.sort(key=lambda r: r.priority)

    def add_global_rule(self, rule: Rule) -> None:
        """전역 룰 추가. add_account_rule의 별칭 (하위 호환)."""
        self.add_account_rule(rule)

    def add_strategy_rule(self, strategy_id: str, rule: Rule) -> None:
        """전략별 룰 추가. 추가 뒤 그 전략의 룰을 priority 오름차순으로 정렬한다."""
        if strategy_id not in self._strategy_rules:
            self._strategy_rules[strategy_id] = []
        self._strategy_rules[strategy_id].append(rule)
        self._strategy_rules[strategy_id].sort(key=lambda r: r.priority)

    def set_market_price_resolver(
        self, resolver: Callable[[str], Awaitable[float]]
    ) -> None:
        """시장가 매수 평가에 쓸 현재가 조회를 주입한다."""
        self._market_price_resolver = resolver

    async def aclose(self) -> None:
        """닫힘 상태로 두고, 진행 중인 시세 조회를 취소한 뒤 끝나기를 기다린다."""
        self._closed = True
        tasks = [task for task, _ in self._market_price_inflight.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _fetch_market_price(
        self, resolver: Callable[[str], Awaitable[float]], symbol: str
    ) -> object:
        """주입된 조회를 부른다(동기 예외도 태스크 안에서 나게)."""
        return await resolver(symbol)

    def _on_market_price_done(self, symbol: str, task: asyncio.Task[Any]) -> None:
        """표의 항목이 그 태스크일 때만 지우고, 예외는 warning 로그로 수거한다."""
        entry = self._market_price_inflight.get(symbol)
        if entry is not None and entry[0] is task:
            del self._market_price_inflight[symbol]
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "시장가 매수 시세 조회 실패: account=%s symbol=%s error=%s",
                self._account_id,
                symbol,
                _exception_detail(exc),
            )

    def _join_market_price(
        self, resolver: Callable[[str], Awaitable[float]], symbol: str
    ) -> tuple[asyncio.Task[Any], float]:
        """진행 중인 조회에 합류하거나, 없거나 끝났으면 새로 띄운다."""
        entry = self._market_price_inflight.get(symbol)
        if entry is not None and not entry[0].done():
            return entry
        task = asyncio.create_task(self._fetch_market_price(resolver, symbol))
        entry = (task, clock.monotonic())
        self._market_price_inflight[symbol] = entry
        task.add_done_callback(functools.partial(self._on_market_price_done, symbol))
        return entry

    async def _await_market_price(
        self, task: asyncio.Task[Any], remaining: float
    ) -> tuple[object, str | None]:
        """조회를 취소하지 않고 ``remaining``초까지만 기다린다."""
        await asyncio.wait({task}, timeout=remaining)
        if not task.done():
            return None, "timeout"
        if task.cancelled():
            return None, "engine closed"
        exc = task.exception()
        if exc is not None:
            return None, _exception_detail(exc)
        return task.result(), None

    async def _resolve_market_price(
        self, symbol: str
    ) -> tuple[float | None, str | None]:
        """시세와, 실패면 ``market_buy_quote_unavailable`` 상세를 돌려준다."""
        if self._closed:
            return None, "engine closed"
        resolver = self._market_price_resolver
        if resolver is None:
            return None, "resolver not configured"
        task, started = self._join_market_price(resolver, symbol)
        remaining = started + _MARKET_PRICE_TIMEOUT_SECONDS - clock.monotonic()
        if remaining <= 0:
            return None, "timeout"
        value, failure = await self._await_market_price(task, remaining)
        if failure is not None:
            return None, failure
        if not (_is_finite_quantity(value) and value > 0):
            return None, f"non-finite or non-positive quote {_safe_repr(value)}"
        return float(value), None

    def set_unrecovered_buy_overlap(self, bot_id: str, allow: bool) -> None:
        """봇 단위 ``allow_unrecovered_buy_overlap`` opt-out 등록.

        의도적으로 미복구 outstanding self-buy와 중첩되는 다중 주문을 내는 전략은
        ``allow=True``로 등록하여 미복구 매수 가드를 면제받는다. 미등록 봇은 계좌
        기본값(``allow_unrecovered_buy_overlap`` 생성자 인자, 기본 ``False``)을
        따른다.
        """
        self._allow_unrecovered_buy_overlap_by_bot[bot_id] = allow

    def remove_strategy_rules(self, strategy_id: str) -> None:
        """특정 전략의 룰 제거."""
        removed = self._strategy_rules.pop(strategy_id, None)
        if removed:
            logger.info(
                "전략별 룰 제거: strategy=%s (%d건) (account=%s)",
                strategy_id,
                len(removed),
                self._account_id,
            )

    def clear_rules(self) -> None:
        """모든 룰 제거."""
        self._account_rules.clear()
        self._strategy_rules.clear()

    def load_rules_from_config(self, rule_configs: list[dict[str, Any]]) -> None:
        """룰 설정 리스트로 계좌 룰을 만들어 더한다. 실패하면 기존 룰을 그대로 둔다."""
        merged = self._account_rules + self._build_rules(rule_configs)
        self._account_rules = self._sorted_rules(merged)

    def load_strategy_rules_from_config(
        self,
        strategy_id: str,
        rule_configs: list[dict[str, Any]],
    ) -> None:
        """룰 설정 리스트에서 전략별 룰 인스턴스 생성."""
        self._strategy_rules[strategy_id] = self._build_rules(rule_configs)

    def _build_rules(self, rule_configs: list[dict[str, Any]]) -> list[Rule]:
        """설정 리스트로 룰을 끝까지 만들고 정렬한다. 도중의 예외는 그대로 낸다."""
        rules: list[Rule] = []
        for index, cfg in enumerate(rule_configs):
            try:
                rule = self._create_rule(cfg)
            except Exception as exc:
                rule_type = cfg.get("type") if isinstance(cfg, dict) else None
                logger.error(
                    "룰 항목을 만들지 못함: account=%s, "
                    "effective_index=%d(기본 룰 병합 뒤 위치), item=%s, type=%s, "
                    "error=%s",
                    self._account_id,
                    index,
                    type(cfg).__name__,
                    rule_type if isinstance(rule_type, str) else None,
                    type(exc).__name__,
                )
                raise
            rules.append(rule)
        return self._sorted_rules(rules)

    def _sorted_rules(self, rules: list[Rule]) -> list[Rule]:
        """priority로 정렬한 새 리스트. 비교할 수 없으면 priority 타입을 남기고 낸다."""
        try:
            return sorted(rules, key=lambda r: r.priority)
        except Exception as exc:
            logger.error(
                "룰 priority로 정렬하지 못함: account=%s, priorities=%s, error=%s",
                self._account_id,
                [(r.config.get("type"), type(r.priority).__name__) for r in rules],
                type(exc).__name__,
            )
            raise

    @staticmethod
    def _create_rule(config: dict[str, Any]) -> Rule:
        """룰 설정에서 룰 인스턴스 생성. 쓸 수 없는 config면 ``RuleConfigError``."""
        rule_type = config.get("type")
        if not isinstance(rule_type, str):
            raise RuleConfigError(
                f"룰 type이 문자열이 아님: {type(rule_type).__name__}"
            )
        rule_class = RULE_REGISTRY.get(rule_type)
        if rule_class is None:
            raise RuleConfigError(f"알 수 없는 룰 타입: {rule_type!r}")
        errors = rule_class.config_errors(config)
        if errors:
            raise RuleConfigError(f"룰 config 검증 실패: {'; '.join(errors)}")
        rule_id: str = config.get("id", rule_type)
        return rule_class(rule_id, config)

    @property
    def _global_rules(self) -> list[Rule]:
        """하위 호환: _global_rules → _account_rules."""
        return self._account_rules

    def evaluate(
        self,
        context: RuleContext,
        strategy_context: RuleContext | None = None,
        skip: tuple[type[Rule], ...] = (),
    ) -> EvaluationResult:
        """주문에 대한 룰 평가. 계좌 룰 → 전략별 순서로 평가.

        전략 룰은 ``strategy_context``(없으면 ``context``)로 평가하고,
        ``skip``의 유형인 룰은 건너뛴다.
        """
        all_evaluations: list[RuleEvaluation] = []
        tier_context = strategy_context or context

        for rule in self._account_rules:
            if isinstance(rule, skip):
                continue
            if rule.is_applicable(context):
                evaluation = rule.evaluate(context)
                all_evaluations.append(evaluation)
                if evaluation.result in (RuleResult.BLOCK, RuleResult.REJECT):
                    break

        if not any(
            e.result in (RuleResult.BLOCK, RuleResult.REJECT) for e in all_evaluations
        ):
            strategy_rules = self._strategy_rules.get(context.strategy_id, [])
            for rule in strategy_rules:
                if isinstance(rule, skip):
                    continue
                if rule.is_applicable(tier_context):
                    evaluation = rule.evaluate(tier_context)
                    all_evaluations.append(evaluation)
                    if evaluation.result in (
                        RuleResult.BLOCK,
                        RuleResult.REJECT,
                    ):
                        break

        overall, reason, actions = self._aggregate_results(all_evaluations)

        return EvaluationResult(
            overall_result=overall,
            evaluations=all_evaluations,
            rejection_reason=reason,
            actions=actions,
        )

    @staticmethod
    def _aggregate_results(
        evaluations: list[RuleEvaluation],
    ) -> tuple[RuleResult, str, list[RuleAction]]:
        """평가 결과들을 종합."""
        overall = RuleResult.PASS
        reason = ""
        actions: list[RuleAction] = []

        for evaluation in evaluations:
            if evaluation.result == RuleResult.BLOCK:
                overall = RuleResult.BLOCK
                reason = evaluation.message
                if evaluation.action != RuleAction.LOG:
                    actions.append(evaluation.action)
                break
            elif evaluation.result == RuleResult.REJECT:
                overall = RuleResult.REJECT
                reason = evaluation.message
                if evaluation.action != RuleAction.LOG:
                    actions.append(evaluation.action)
                break
            elif evaluation.result == RuleResult.WARN and overall == RuleResult.PASS:
                overall = RuleResult.WARN

            if evaluation.action != RuleAction.LOG:
                actions.append(evaluation.action)

        return overall, reason, actions

    async def _query_treasury_data(
        self, bot_id: str = "", today: date | None = None
    ) -> tuple[dict[str, float], str | None]:
        """Treasury 값과, 미주입·조회 예외면 ``treasury_unavailable``을 돌려준다."""
        failure: str | None = None
        result = {
            "total_pnl": 0.0,
            "prev_day_total_asset": 0.0,
            "total_asset": 0.0,
            "total_exposure": 0.0,
            "bot_allocated_budget": 0.0,
        }
        if self._treasury is None:
            return result, "treasury_unavailable"

        try:
            summary = self._treasury.get_summary()
            result["total_pnl"] = summary.get("total_profit_loss", 0.0)
            result["total_asset"] = summary.get("total_evaluation", 0.0)
            result["total_exposure"] = summary.get("ante_eval_amount", 0.0)
        except Exception:
            failure = "treasury_unavailable"
            logger.warning("Treasury summary 조회 실패: %s", self._account_id)

        if bot_id:
            try:
                budget = self._treasury.get_budget(bot_id)
                if budget is not None:
                    result["bot_allocated_budget"] = budget.allocated
            except Exception:
                failure = "treasury_unavailable"
                logger.warning("Treasury 봇 예산 조회 실패: bot=%s", bot_id)

        try:
            day = today or clock.now(_KST).date()
            snapshot = await self._treasury.get_prev_day_snapshot(day.isoformat())
        except Exception:
            failure = "treasury_unavailable"
            logger.warning("Treasury 전일 스냅샷 조회 실패: %s", self._account_id)
        else:
            total_asset = None if snapshot is None else snapshot.get("total_asset")
            if _is_finite_quantity(total_asset):
                result["prev_day_total_asset"] = float(total_asset)
            self._warn_if_daily_loss_skipped(snapshot)

        return result, failure

    def _warn_if_daily_loss_skipped(self, snapshot: dict[str, Any] | None) -> None:
        """분모가 없거나 비양수·비유한이면, 켜진 일일 손실 규칙이 있을 때만 경고한다."""
        value = None if snapshot is None else snapshot.get("total_asset")
        if _is_finite_quantity(value) and value > 0:
            return
        if not any(
            isinstance(rule, DailyLossLimitRule) and rule.enabled
            for rule in self._account_rules
        ):
            return
        logger.warning(
            "일일 손실 판정 건너뜀 — 전일 총 자산 없음: account=%s snapshot_date=%s "
            "total_asset=%s",
            self._account_id,
            None if snapshot is None else snapshot.get("snapshot_date"),
            value,
        )

    async def _query_daily_realized_pnl(
        self, today: date | None = None
    ) -> float | None:
        """KST 하루의 계좌 실현 손익. 조회 예외·비수·비유한 값이면 ``None``."""
        if self._trade_service is None:
            return 0.0
        start = datetime.combine(today or clock.now(_KST).date(), time(), tzinfo=_KST)
        service = self._trade_service
        value = await _await_or_nan(
            lambda: service.get_realized_pnl(
                account_id=self._account_id,
                start=start,
                end=start + timedelta(days=1),
            )
        )
        if isinstance(value, (int, float)) and math.isfinite(value):
            return float(value)
        logger.warning("당일 실현 손익 조회 실패: %s", self._account_id)
        return None

    async def _query_recent_order_counts(
        self, strategy_id: str
    ) -> tuple[dict[str, int] | None, dict[str, int] | None, bool]:
        """켜진 거래 빈도 룰이 있는 계층별 (계좌, 전략) 메타데이터와 실패 여부."""
        scopes = [
            (_has_enabled_trade_frequency(self._account_rules), None),
            (
                _has_enabled_trade_frequency(self._strategy_rules.get(strategy_id, [])),
                strategy_id,
            ),
        ]
        since = clock.now(UTC) - _TRADE_FREQUENCY_WINDOW
        metas: list[dict[str, int] | None] = []
        for enabled, scope in scopes:
            if not enabled:
                metas.append(None)
                continue
            value = await self._count_filled_orders(since, scope)
            if type(value) is not int or value < 0:
                logger.warning(
                    "최근 체결 주문 수 조회 실패: account=%s strategy=%s",
                    self._account_id,
                    scope,
                )
                return None, None, True
            metas.append({"recent_trade_count": value})
        return metas[0], metas[1], False

    async def _count_filled_orders(
        self, since: datetime, strategy_id: str | None
    ) -> object:
        """체결 주문 수. 미주입이면 0, 조회 예외면 ``math.nan``."""
        service = self._trade_service
        if service is None:
            return 0
        return await _await_or_nan(
            lambda: service.count_filled_orders(
                account_id=self._account_id, since=since, strategy_id=strategy_id
            )
        )

    async def _query_order_symbol_position(
        self, bot_id: str, current_price: float, order_symbol: str
    ) -> tuple[float, float, list[PositionSnapshot]] | None:
        """주문 종목의 (미실현 손익, 보유 수량)과 봇 포지션을, 조회 예외면 ``None``."""
        if self._trade_service is None:
            return 0.0, 0.0, []

        try:
            positions = await self._trade_service.get_positions(
                bot_id, account_id=self._account_id
            )
            total = 0.0
            quantity = 0.0
            for pos in positions:
                if pos.symbol == order_symbol:
                    total += (current_price - pos.avg_entry_price) * pos.quantity
                    quantity += pos.quantity
            return total, quantity, list(positions)
        except Exception:
            logger.warning("미실현 손익 계산 실패: bot=%s", bot_id)
            return None

    def _holdings_check_enabled(self, strategy_id: str, budget: object) -> bool:
        """예산이 양수이고 계좌·그 전략 룰에 켜진 미실현 손실 룰이 있는지."""
        if not _is_finite_quantity(budget) or budget <= 0:
            return False
        return _has_enabled_unrealized_loss(
            self._account_rules
        ) or _has_enabled_unrealized_loss(self._strategy_rules.get(strategy_id, []))

    def _synced_price(self, symbol: str) -> tuple[float | None, str]:
        """Treasury 동기화 시세와, 없으면 상세(불량 값은 ``SYNCED_PRICE_MISSING``)."""
        value, detail = self._treasury.get_synced_price(symbol)  # type: ignore[union-attr]
        if detail == SYNCED_PRICE_STALE:
            return None, SYNCED_PRICE_STALE
        if detail is not None or not _is_finite_quantity(value) or value <= 0:
            return None, SYNCED_PRICE_MISSING
        return float(value), ""

    def _value_holdings(
        self,
        holdings: list[PositionSnapshot],
        order_symbol: str,
        market_quote: float | None,
    ) -> tuple[float, str | None]:
        """보유 전부를 동기화 시세로 평가한 미실현 손익과, 첫 실패의 ``종목: 상세``."""
        coverage = self._treasury.get_last_sync_coverage()  # type: ignore[union-attr]
        total = 0.0
        for pos in sorted(holdings, key=lambda p: p.symbol):
            if market_quote is not None and pos.symbol == order_symbol:
                price: float | None = market_quote
            else:
                price, detail = self._synced_price(pos.symbol)
            if price is None:
                if detail == SYNCED_PRICE_MISSING and self._changed_since_sync(
                    pos, coverage
                ):
                    continue
                return 0.0, f"{pos.symbol}: {detail}"
            total += (price - pos.avg_entry_price) * pos.quantity
            if not math.isfinite(total):
                return 0.0, f"{pos.symbol}: {SYNCED_PRICE_NON_FINITE_VALUATION}"
        return total, None

    @staticmethod
    def _changed_since_sync(
        pos: PositionSnapshot, coverage: tuple[datetime, frozenset[str]] | None
    ) -> bool:
        """동기화가 다루지 않았고 그 진입 뒤에 바뀐 포지션인지."""
        if coverage is None:
            return False
        try:
            since, symbols = coverage
            if pos.symbol in symbols:
                return False
        except (ValueError, TypeError):
            return False
        return _changed_after(pos.updated_at, since)

    async def _calculate_bot_unrealized_pnl(
        self, bot_id: str, current_price: float, order_symbol: str
    ) -> float | None:
        """미실현 손익 합계를, 포지션 조회 예외면 ``None``을 돌려준다."""
        position = await self._query_order_symbol_position(
            bot_id, current_price, order_symbol
        )
        return None if position is None else position[0]

    @staticmethod
    def _unrecovered_buy_age_seconds(submitted_at: str | None) -> float | None:
        """``submitted_at`` ISO 문자열의 age(초)를 계산. 산정 불가면 ``None``."""
        from datetime import UTC, datetime

        if not isinstance(submitted_at, str) or not submitted_at:
            return None
        try:
            parsed = datetime.fromisoformat(submitted_at)
        except (ValueError, TypeError):
            return None
        if parsed.tzinfo is None:
            return None
        age = (clock.now(UTC) - parsed).total_seconds()
        if age < 0:
            logger.warning(
                "미회수 매수 가드: submitted_at=%s 이 현재보다 %.1f초 앞섬 "
                "— 벽시계 역행으로 보고 age 0 처리",
                submitted_at,
                -age,
            )
        return max(age, 0.0)

    async def _check_unrecovered_buy_guard(self, event: object) -> str | None:
        """미복구 self-order 반복 매수 가드 (캐스케이드 방어)."""
        if self._order_tracker is None or self._trade_service is None:
            return None
        if getattr(event, "side", None) != "buy":
            return None

        bot_id = getattr(event, "bot_id", "")
        symbol = getattr(event, "symbol", "")

        allow_overlap = self._allow_unrecovered_buy_overlap_by_bot.get(
            bot_id, self._allow_unrecovered_buy_overlap_default
        )
        if allow_overlap:
            return None

        open_orders = await self._order_tracker.get_open_orders_for(
            account_id=self._account_id,
            bot_id=bot_id,
            symbol=symbol,
            side="buy",
        )
        unrecovered = [
            o for o in open_orders if (o.ordered_qty - o.recorded_filled_qty) > 0
        ]
        if not unrecovered:
            return None

        threshold = self._unrecovered_buy_guard_min_age
        aged = [
            o
            for o in unrecovered
            if (age := self._unrecovered_buy_age_seconds(o.submitted_at)) is not None
            and age >= threshold
        ]
        if not aged:
            return None

        positions = await self._trade_service.get_positions(
            bot_id, account_id=self._account_id
        )
        held_qty = sum(p.quantity for p in positions if p.symbol == symbol)
        if held_qty != 0:
            return None

        oldest = aged[0]
        remaining = oldest.ordered_qty - oldest.recorded_filled_qty
        return (
            f"Unrecovered buy guard: outstanding self-buy order "
            f"{_safe_str(oldest.order_id)} on {_safe_str(symbol)} "
            f"(remaining={remaining}, status={_safe_str(oldest.status)}) "
            f"is unrecovered (age ≥ {threshold}s) while internal position is 0 "
            f"— blocking duplicate buy to prevent #2314 cascade "
            f"(set allow_unrecovered_buy_overlap to opt out)"
        )

    async def _resolve_account_meta(self) -> tuple[str, Any, Any] | None:
        """``(broker_type, trading_mode, broker_config)`` 취득 — fail-closed."""
        from ante.account.models import TradingMode

        account = self._account
        if account is not None:
            broker_type = getattr(account, "broker_type", None)
            trading_mode = getattr(account, "trading_mode", None)
            if isinstance(broker_type, str) and trading_mode is not None:
                config = getattr(account, "broker_config", None)
                return broker_type, trading_mode, config
        if self._account_service is None:
            return None
        try:
            fetched = await self._account_service.get(self._account_id)
        except Exception:
            return None
        broker_type = getattr(fetched, "broker_type", None)
        trading_mode = getattr(fetched, "trading_mode", None)
        if not isinstance(broker_type, str) or trading_mode is None:
            return None
        _ = TradingMode
        return broker_type, trading_mode, getattr(fetched, "broker_config", None)

    async def _resolve_account_status(self) -> Any | None:
        """G7 — live ``AccountStatus`` 3-state 조회(``resolve_account_status`` 위임)."""
        from ante.account.gate import resolve_account_status

        return await resolve_account_status(self._account_service, self._account_id)

    async def _account_status_block_reason(self) -> str | None:
        """계좌 상태의 차단 사유 — 새 주문과 정정이 함께 쓴다."""
        return account_status_block_reason(await self._resolve_account_status())

    async def _refuses_order_type(
        self, event: OrderRequestEvent, accepted: frozenset[str]
    ) -> bool:
        """받지 않는 유형이면 거부를 내고 알린 뒤 참이다."""
        kind = event.order_type
        if isinstance(kind, str) and kind in accepted:
            return False
        await self._eventbus.publish(
            _build_safe_rejected_event(
                account_id=self._account_id,
                event=event,
                reason=_order_type_refusal_reason(kind, accepted),
            )
        )
        await self._tell_refusal(
            event,
            lambda: _order_type_refusal_notification(self._account_id, event, accepted),
        )
        return True

    async def _tell_refusal(
        self, event: OrderRequestEvent, build: Callable[[], NotificationEvent]
    ) -> None:
        """거부를 알린다. 같은 주문은 간격이 지나야 다시, 실패하면 다음 거부에서."""
        now = clock.now(UTC)
        told = self._refusals_told
        for key, at in list(told.items()):
            if not timedelta(0) <= now - at < _REFUSAL_NOTICE_INTERVAL:
                del told[key]
        key = tuple(
            _safe_str(part)
            for part in (
                event.bot_id,
                event.strategy_id,
                event.symbol,
                event.side,
                event.order_type,
            )
        )
        if key in told:
            return
        told[key] = now
        published = False
        try:
            await self._eventbus.publish(build())
            published = True
        except Exception:
            logger.exception(
                "거부의 알림 실패 — 다음 거부에서 다시 알린다: account=%s bot=%s",
                self._account_id,
                _safe_str(event.bot_id),
            )
        finally:
            if not published:
                told.pop(key, None)

    async def _on_order_request(self, event: object) -> None:
        """OrderRequestEvent 수신 시 룰 평가 후 결과 이벤트 발행."""
        from ante.eventbus.events import (
            NotificationEvent,
            OrderRequestEvent,
            OrderValidatedEvent,
        )

        if not isinstance(event, OrderRequestEvent):
            return

        if event.account_id != self._account_id:
            return

        try:
            from ante.account.gate import (
                ACCOUNT_NOT_READY_REASON,
                active_trading_blocked,
                is_liquidation_reason,
                not_ready_reason,
            )

            is_liquidation = is_liquidation_reason(getattr(event, "reason", ""))

            status_reason = await self._account_status_block_reason()
            if status_reason is not None:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=status_reason,
                    )
                )
                await self._eventbus.publish(
                    build_not_ready_notification(
                        account_id=self._account_id,
                        reason=status_reason,
                        side=getattr(event, "side", ""),
                        is_liquidation=is_liquidation,
                    )
                )
                return

            meta = await self._resolve_account_meta()
            if meta is None:
                meta_blocked, meta_reason = (
                    True,
                    f"{ACCOUNT_NOT_READY_REASON}: account_metadata_unavailable",
                )
            else:
                meta_blocked = active_trading_blocked(
                    self._runtime_readiness,
                    self._account_id,
                    broker_type=meta[0],
                    trading_mode=meta[1],
                )
                meta_reason = not_ready_reason(
                    self._runtime_readiness,
                    self._account_id,
                    broker_type=meta[0],
                    trading_mode=meta[1],
                )
            if meta is None or meta_blocked:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=meta_reason,
                    )
                )
                await self._eventbus.publish(
                    build_not_ready_notification(
                        account_id=self._account_id,
                        reason=meta_reason,
                        side=getattr(event, "side", ""),
                        is_liquidation=is_liquidation,
                    )
                )
                return

            if self.rules_unavailable:
                rules_reason = f"{ACCOUNT_NOT_READY_REASON}: rules_unavailable"
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=rules_reason,
                    )
                )
                await self._eventbus.publish(
                    build_not_ready_notification(
                        account_id=self._account_id,
                        reason=rules_reason,
                        side=getattr(event, "side", ""),
                        is_liquidation=is_liquidation,
                    )
                )
                return

            if not isinstance(event.side, str) or event.side not in _VALID_ORDER_SIDES:
                reason = (
                    f"Invalid signal side: {_safe_repr(event.side)} "
                    f"(allowed: buy, sell)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            broker_type, trading_mode, broker_config = meta
            accepted = account_order_types(broker_type, broker_config, trading_mode)
            if await self._refuses_order_type(event, accepted):
                return

            if event.exchange == "KRX" and not is_krx_symbol(event.symbol):
                reason = (
                    f"Invalid KRX numeric symbol: {_safe_repr(event.symbol)} "
                    f"(expected 6-digit numeric per current Ante "
                    f"KIS-domestic contract)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.order_type in ("limit", "stop_limit") and event.price is None:
                reason = (
                    f"Missing price for {_safe_str(event.order_type)} order: "
                    f"price is required for limit and stop_limit orders"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.order_type == "stop_limit" and event.stop_price is None:
                reason = (
                    f"Missing stop_price for {_safe_str(event.order_type)} order: "
                    f"stop_price is required for stop_limit orders"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.stop_price is not None and not _is_finite_quantity(
                event.stop_price
            ):
                reason = (
                    f"Invalid stop_price: {_safe_repr(event.stop_price)} "
                    f"(stop_price must be a finite number when provided)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.stop_price is not None and event.stop_price < 0:
                reason = (
                    f"Negative stop_price: {event.stop_price} "
                    f"(stop_price must be positive)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.stop_price is not None and event.stop_price == 0:
                reason = (
                    f"Zero stop_price: {event.stop_price} (stop_price must be positive)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if not _is_finite_quantity(event.quantity):
                reason = (
                    f"Invalid quantity: {_safe_repr(event.quantity)} "
                    f"(quantity must be a finite number)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.price is not None and not _is_finite_quantity(event.price):
                reason = (
                    f"Invalid price: {_safe_repr(event.price)} "
                    f"(price must be a finite number when provided)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.price is not None and event.price < 0:
                reason = f"Negative price: {event.price} (price must be positive)"
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.price is not None and event.price == 0:
                reason = f"Zero price: {event.price} (price must be positive)"
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.quantity < 0:
                reason = (
                    f"Negative quantity: {event.quantity} (quantity must be positive)"
                )
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            if event.quantity == 0:
                reason = f"Zero quantity: {event.quantity} (quantity must be positive)"
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=reason,
                    )
                )
                return

            guard_reason = await self._check_unrecovered_buy_guard(event)
            if guard_reason is not None:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=guard_reason,
                    )
                )
                return

            account_status = "active"
            currency = "KRW"
            trading_hours_start = "09:00"
            trading_hours_end = "15:30"
            account_timezone = "Asia/Seoul"
            if self._account_service is not None:
                try:
                    account = await self._account_service.get(self._account_id)
                    account_status = account.status.value
                    currency = account.currency
                    trading_hours_start = account.trading_hours_start
                    trading_hours_end = account.trading_hours_end
                    account_timezone = account.timezone
                except Exception:
                    logger.warning(
                        "계좌 상태 조회 실패: %s — 기본값 사용", self._account_id
                    )

            today = clock.now(_KST).date()
            treasury_data, input_failure = await self._query_treasury_data(
                bot_id=event.bot_id, today=today
            )

            current_price = event.price or 0.0
            quote_failure: str | None = None
            if (
                input_failure is None
                and event.side == "buy"
                and event.order_type == "market"
            ):
                quote, quote_failure = await self._resolve_market_price(event.symbol)
                if quote is not None:
                    current_price = quote
            position = await self._query_order_symbol_position(
                bot_id=event.bot_id,
                current_price=current_price,
                order_symbol=event.symbol,
            )
            if position is None:
                position = (0.0, 0.0, [])
                input_failure = input_failure or "positions_unavailable"
            unrealized_pnl, current_position, holdings = position
            daily_pnl = await self._query_daily_realized_pnl(today)
            if daily_pnl is None:
                daily_pnl = 0.0
                input_failure = input_failure or "positions_unavailable"
            account_meta: dict[str, int] | None = None
            strategy_meta: dict[str, int] | None = None
            if event.side == "buy" and input_failure is None and quote_failure is None:
                (
                    account_meta,
                    strategy_meta,
                    count_failed,
                ) = await self._query_recent_order_counts(event.strategy_id)
                if count_failed:
                    input_failure = "positions_unavailable"
            holding_failure: str | None = None
            if (
                event.side == "buy"
                and input_failure is None
                and quote_failure is None
                and self._holdings_check_enabled(
                    event.strategy_id, treasury_data["bot_allocated_budget"]
                )
            ):
                unrealized_pnl, holding_failure = self._value_holdings(
                    holdings,
                    event.symbol,
                    current_price if event.order_type == "market" else None,
                )
            if input_failure is not None and event.side == "buy":
                input_reason = f"{ACCOUNT_NOT_READY_REASON}: {input_failure}"
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=input_reason,
                    )
                )
                await self._eventbus.publish(
                    build_not_ready_notification(
                        account_id=self._account_id,
                        reason=input_reason,
                        side=event.side,
                        is_liquidation=is_liquidation,
                    )
                )
                return
            if quote_failure is not None:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=f"market_buy_quote_unavailable: {quote_failure}",
                    )
                )
                return
            if holding_failure is not None:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=f"{HOLDING_QUOTE_UNAVAILABLE_REASON}: {holding_failure}",
                    )
                )
                return

            context = RuleContext(
                bot_id=event.bot_id,
                account_id=self._account_id,
                strategy_id=event.strategy_id,
                symbol=event.symbol,
                side=event.side,
                quantity=event.quantity,
                order_type=event.order_type,
                price=event.price,
                current_price=current_price,
                current_position=current_position,
                account_status=account_status,
                currency=currency,
                unrealized_pnl=unrealized_pnl,
                daily_pnl=daily_pnl,
                total_pnl=treasury_data["total_pnl"],
                prev_day_total_asset=treasury_data["prev_day_total_asset"],
                total_asset=treasury_data["total_asset"],
                total_exposure=treasury_data["total_exposure"],
                bot_allocated_budget=treasury_data["bot_allocated_budget"],
                trading_hours_start=trading_hours_start,
                trading_hours_end=trading_hours_end,
                timezone=account_timezone,
                metadata=dict(account_meta or {}),
            )
            strategy_context = (
                None
                if strategy_meta is None
                else dataclasses.replace(context, metadata=dict(strategy_meta))
            )

            result = self.evaluate(context, strategy_context)

            if result.overall_result in (RuleResult.PASS, RuleResult.WARN):
                await self._eventbus.publish(
                    OrderValidatedEvent(
                        account_id=self._account_id,
                        order_id=str(event.event_id),
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        order_type=event.order_type,
                        stop_price=event.stop_price,
                        reason=event.reason,
                        exchange=event.exchange,
                    )
                )
                if result.overall_result == RuleResult.WARN:
                    for ev in result.evaluations:
                        if ev.result == RuleResult.WARN:
                            await self._eventbus.publish(
                                NotificationEvent(
                                    level="warning",
                                    title=f"Rule warning: {ev.message}",
                                    category="system",
                                )
                            )
            else:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason=result.rejection_reason,
                    )
                )
                await self._execute_actions(result.actions, event)

        except Exception:
            logger.exception(
                "OrderRequest preflight unexpected failure: event_id=%s bot=%s "
                "(account=%s)",
                getattr(event, "event_id", "<unknown>"),
                _safe_str(getattr(event, "bot_id", "")),
                self._account_id,
            )
            try:
                await self._eventbus.publish(
                    _build_safe_rejected_event(
                        account_id=self._account_id,
                        event=event,
                        reason="OrderRequest preflight error (see logs)",
                    )
                )
            except Exception:
                logger.exception(
                    "Failed to publish safe-fallback OrderRejectedEvent: "
                    "event_id=%s bot=%s (account=%s)",
                    getattr(event, "event_id", "<unknown>"),
                    _safe_str(getattr(event, "bot_id", "")),
                    self._account_id,
                )

    async def _execute_actions(self, actions: list[RuleAction], event: object) -> None:
        """룰 위반 조치 실행."""
        from ante.eventbus.events import (
            BotStopEvent,
            NotificationEvent,
            OrderRequestEvent,
        )

        if not isinstance(event, OrderRequestEvent):
            return

        for action in actions:
            if action == RuleAction.NOTIFY:
                symbol_label = (
                    self._instrument_service.format_label(event.symbol, event.exchange)
                    if self._instrument_service is not None
                    else event.symbol
                )
                await self._eventbus.publish(
                    NotificationEvent(
                        level="error",
                        message=(
                            f"Rule violation for bot {event.bot_id}: {symbol_label}"
                        ),
                    )
                )
            elif action == RuleAction.STOP_BOT:
                await self._eventbus.publish(
                    BotStopEvent(
                        account_id=self._account_id,
                        bot_id=event.bot_id,
                        reason="Rule violation",
                    )
                )
            elif action == RuleAction.HALT_ACCOUNT:
                if self._account_service is not None:
                    try:
                        await self._account_service.suspend(
                            self._account_id,
                            reason="Critical rule violation",
                            suspended_by="rule_engine",
                        )
                    except AccountDeletedException as exc:
                        logger.warning(
                            "HALT_ACCOUNT: 삭제된 계좌라 건너뛴다: %s (%s)",
                            self._account_id,
                            exc,
                        )
                else:
                    logger.warning(
                        "HALT_ACCOUNT 액션이지만 AccountService가 없어 실행 불가: %s",
                        self._account_id,
                    )

    async def _on_order_modify(self, event: object) -> None:
        """OrderModifyEvent 수신 시 룰 평가. 위반 시 거부 이벤트 발행."""
        from ante.eventbus.events import (
            OrderModifyEvent,
            OrderModifyRejectedEvent,
        )

        if not isinstance(event, OrderModifyEvent):
            return

        if event.account_id != self._account_id:
            return

        if self.rules_unavailable:
            await self._eventbus.publish(
                OrderModifyRejectedEvent(
                    account_id=event.account_id,
                    order_id=event.order_id,
                    bot_id=event.bot_id,
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                    side=event.side,
                    quantity=event.quantity,
                    price=event.price,
                    reason="account_not_ready: rules_unavailable",
                )
            )
            object.__setattr__(event, "_consumed", True)
            return

        if self._order_tracker is not None and not event.symbol and not event.side:
            try:
                record = await self._order_tracker.get(event.order_id)
            except Exception:
                logger.warning(
                    "주문 정정 메타 조회 실패: order=%s — symbol/side 미보강",
                    event.order_id,
                )
                record = None
            if record is not None and record.account_id == event.account_id:
                object.__setattr__(event, "symbol", record.symbol)
                object.__setattr__(event, "side", record.side)

        status_reason = await self._account_status_block_reason()
        if status_reason is not None:
            logger.warning(
                "주문 정정 거부(계좌 상태): order=%s — %s",
                event.order_id,
                status_reason,
            )
            await self._eventbus.publish(
                OrderModifyRejectedEvent(
                    account_id=event.account_id,
                    order_id=event.order_id,
                    bot_id=event.bot_id,
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                    side=event.side,
                    quantity=event.quantity,
                    price=event.price,
                    reason=status_reason,
                )
            )
            object.__setattr__(event, "_consumed", True)
            await self._eventbus.publish(
                build_not_ready_notification(
                    account_id=self._account_id,
                    reason=status_reason,
                    side=event.side,
                )
            )
            return

        if not _is_finite_quantity(event.price) or event.price <= 0:
            logger.warning(
                "주문 정정 거부(무효 가격): order=%s — %s",
                event.order_id,
                _safe_repr(event.price),
            )
            await self._eventbus.publish(
                OrderModifyRejectedEvent(
                    account_id=event.account_id,
                    order_id=event.order_id,
                    bot_id=event.bot_id,
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                    side=event.side,
                    quantity=event.quantity,
                    price=event.price,
                    reason="modify_invalid_args",
                )
            )
            object.__setattr__(event, "_consumed", True)
            return

        account_status = "active"
        currency = "KRW"
        trading_hours_start = "09:00"
        trading_hours_end = "15:30"
        account_timezone = "Asia/Seoul"
        if self._account_service is not None:
            try:
                account = await self._account_service.get(self._account_id)
                account_status = account.status.value
                currency = account.currency
                trading_hours_start = account.trading_hours_start
                trading_hours_end = account.trading_hours_end
                account_timezone = account.timezone
            except Exception:
                logger.warning(
                    "계좌 상태 조회 실패: %s — 기본값 사용", self._account_id
                )

        today = clock.now(_KST).date()
        treasury_data, _ = await self._query_treasury_data(
            bot_id=event.bot_id, today=today
        )

        modify_price = float(event.price)
        unrealized_pnl = (
            await self._calculate_bot_unrealized_pnl(
                bot_id=event.bot_id,
                current_price=modify_price,
                order_symbol=event.symbol,
            )
            or 0.0
        )
        daily_pnl = await self._query_daily_realized_pnl(today) or 0.0

        context = RuleContext(
            bot_id=event.bot_id,
            account_id=self._account_id,
            strategy_id=event.strategy_id,
            symbol=event.symbol,
            side=event.side,
            quantity=event.quantity,
            order_type="limit",
            price=event.price,
            current_price=modify_price,
            account_status=account_status,
            currency=currency,
            unrealized_pnl=unrealized_pnl,
            daily_pnl=daily_pnl,
            total_pnl=treasury_data["total_pnl"],
            prev_day_total_asset=treasury_data["prev_day_total_asset"],
            total_asset=treasury_data["total_asset"],
            total_exposure=treasury_data["total_exposure"],
            bot_allocated_budget=treasury_data["bot_allocated_budget"],
            trading_hours_start=trading_hours_start,
            trading_hours_end=trading_hours_end,
            timezone=account_timezone,
        )

        try:
            skip: tuple[type[Rule], ...] = (
                (TradeFrequencyRule, UnrealizedLossLimitRule)
                if event.side == "buy"
                else (TradeFrequencyRule,)
            )
            result = self.evaluate(context, skip=skip)

            if result.overall_result in (
                RuleResult.BLOCK,
                RuleResult.REJECT,
            ):
                logger.warning(
                    "주문 정정 거부: order=%s bot=%s — %s",
                    event.order_id,
                    event.bot_id,
                    result.rejection_reason,
                )
                await self._eventbus.publish(
                    OrderModifyRejectedEvent(
                        account_id=event.account_id,
                        order_id=event.order_id,
                        bot_id=event.bot_id,
                        strategy_id=event.strategy_id,
                        symbol=event.symbol,
                        side=event.side,
                        quantity=event.quantity,
                        price=event.price,
                        reason=result.rejection_reason,
                    )
                )
                object.__setattr__(event, "_consumed", True)

        except Exception:
            logger.exception("주문 정정 룰 평가 실패: %s", event.order_id)
            await self._eventbus.publish(
                OrderModifyRejectedEvent(
                    account_id=event.account_id,
                    order_id=event.order_id,
                    bot_id=event.bot_id,
                    strategy_id=event.strategy_id,
                    symbol=event.symbol,
                    side=event.side,
                    quantity=event.quantity,
                    price=event.price,
                    reason="Rule evaluation error",
                )
            )
            object.__setattr__(event, "_consumed", True)

    def _release_rules_unavailable(self, category: str) -> None:
        """``rule`` category 재로드가 성공했으면 룰 로드 실패 상태를 푼다."""
        if category != "rule" or self._rules_unavailable_cause is None:
            return
        self._rules_unavailable_cause = None
        logger.info(
            "계좌 룰 로드 실패 상태 해제: account=%s, rules=%s",
            self._account_id,
            [rule.config.get("type") for rule in self._account_rules],
        )

    def _swap_account_rules(self, new_rules: list[dict[str, Any]]) -> str | None:
        """새 계좌 룰을 다 만든 뒤에만 바꿔 끼운다. 실패하면 예외 타입 이름을 낸다."""
        try:
            effective = new_rules
            if self._account is not None:
                from ante.rule.defaults import resolve_effective_rules

                effective = resolve_effective_rules(self._account, new_rules)
            rules = self._build_rules(effective)
        except Exception as exc:
            logger.error(
                "계좌 룰 재로드 실패 — 이전 룰 유지: account=%s",
                self._account_id,
                exc_info=True,
            )
            return type(exc).__name__
        self._account_rules = rules
        logger.info(
            "계좌 룰 재로드 완료: %d건 (account=%s)",
            len(self._account_rules),
            self._account_id,
        )
        return None

    def _reload_failed_message(self, error: str) -> str:
        """실행 중 계좌 룰 재로드 실패 알림 본문(저장값 원문 없음)."""
        state = (
            "이 계좌는 계속 주문이 막혀 있습니다."
            if self.rules_unavailable
            else "이전 규칙으로 계속 검증하며, 저장값을 고치지 않고 재기동하면 "
            "이 계좌의 주문이 막힙니다."
        )
        return (
            f"계좌 {self._account_id} 의 새 거래 규칙 저장값으로 규칙을 만들지 못해 "
            f"({error}) 바꾸지 않았습니다. {state} 오류 로그에서 문제의 항목을 "
            "확인하세요."
        )

    def _strategy_reload_failed_message(self, error: str) -> str:
        """실행 중 전략별 룰 재로드 실패 알림 본문(저장값 원문 없음)."""
        state = (
            "이 계좌는 계속 주문이 막혀 있습니다."
            if self.rules_unavailable
            else "이전 전략 규칙으로 계속 검증합니다."
        )
        return (
            f"계좌 {self._account_id} 의 새 전략 규칙 저장값으로 규칙을 만들지 못해 "
            f"({error}) 바꾸지 않았습니다. {state} "
            f"새 값은 {STORED_APPLIED_ON_RESTART} — 재기동 때 그 값으로 규칙을 "
            "만들지 못하면 이 계좌의 주문이 막힙니다. 오류 로그에서 원인을 확인하세요."
        )

    async def _on_strategy_rules_changed(self, key: str, raw: str) -> None:
        """자기 키의 전략별 룰을 다시 싣고, 실패하면 운영자 알림을 낸다."""
        error = self._reload_strategy_rules(key, raw)
        if error is None:
            return
        await self._eventbus.publish(
            NotificationEvent(
                level="error",
                title="전략 규칙을 다시 읽지 못함 — 이전 규칙 유지",
                message=self._strategy_reload_failed_message(error),
                category="system",
            )
        )

    def _reload_strategy_rules(self, key: str, raw: str) -> str | None:
        """자기 키면 전략별 룰을 다시 싣는다. 실패하면 예외 타입 이름을 돌려준다."""
        if key != strategy_rules_config_key(self._account_id):
            return None
        logger.info(
            "룰 설정 변경 감지, 재로딩 시작: %s (account=%s)", key, self._account_id
        )
        try:
            self.apply_stored_strategy_rules(json.loads(raw))
        except Exception as exc:
            logger.error(
                "전략 룰 재로드 실패 — 이전 룰 유지: account=%s",
                self._account_id,
                exc_info=True,
            )
            return type(exc).__name__
        logger.info(
            "전략 룰 재로드 완료: 전략 %d개 (account=%s)",
            len(self._strategy_rules),
            self._account_id,
        )
        return None

    async def _on_config_changed(self, event: object) -> None:
        """설정 변경 시 룰 재로딩."""
        from ante.eventbus.events import ConfigChangedEvent, NotificationEvent

        if not isinstance(event, ConfigChangedEvent):
            return
        if event.category not in ("rule", "strategy_rule"):
            return

        if event.category == "strategy_rule":
            await self._on_strategy_rules_changed(event.key, event.new_value)
            return

        if event.category == "rule":
            expected_key = account_rules_config_key(self._account_id)
            if event.key != expected_key:
                return

        logger.info(
            "룰 설정 변경 감지, 재로딩 시작: %s (account=%s)",
            event.key,
            self._account_id,
        )

        try:
            new_rules: list[dict[str, Any]] = json.loads(event.new_value)
        except (json.JSONDecodeError, TypeError):
            logger.warning(
                "룰 설정 파싱 실패 — 재로딩 건너뜀: %s (account=%s)",
                event.key,
                self._account_id,
            )
            return

        if not isinstance(new_rules, list):
            logger.warning(
                "룰 설정이 list가 아님 — 재로딩 건너뜀: %s (account=%s)",
                event.key,
                self._account_id,
            )
            return

        if event.category == "rule":
            error = self._swap_account_rules(new_rules)
            if error is not None:
                await self._eventbus.publish(
                    NotificationEvent(
                        level="error",
                        title="계좌 규칙을 다시 읽지 못함 — 이전 규칙 유지",
                        message=self._reload_failed_message(error),
                        category="system",
                    )
                )
                return
            self._release_rules_unavailable(event.category)


def build_rules(rule_configs: object) -> list[Rule]:
    """리스트의 항목마다 룰을 만들고 priority로 정렬한다. 만들지 못하면 예외를 낸다."""
    if not isinstance(rule_configs, list):
        raise RuleConfigError(f"룰 설정이 리스트가 아님: {type(rule_configs).__name__}")
    rules: list[Rule] = []
    for index, cfg in enumerate(rule_configs):
        if not isinstance(cfg, dict):
            raise RuleConfigError(f"항목 {index}이 사전이 아님: {type(cfg).__name__}")
        priority = cfg.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, (int, float)):
            raise RuleConfigError(f"항목 {index}의 priority가 수가 아님")
        rules.append(RuleEngine._create_rule(cfg))
    return sorted(rules, key=lambda r: r.priority)


def build_strategy_rules(value: object) -> dict[str, list[Rule]]:
    """전략 ID별 룰 리스트의 사전 전체를 룰로 만든다. 만들지 못하면 예외를 낸다."""
    if not isinstance(value, dict):
        raise RuleConfigError(f"전략 룰 저장값이 사전이 아님: {type(value).__name__}")
    return {strategy_id: build_rules(cfgs) for strategy_id, cfgs in value.items()}
