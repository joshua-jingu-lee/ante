"""판정의 길의 갈래마다 이벤트 하나를 내는 준비 (#3901).

갈래를 다 돌면 두 처리기의 몸의 호출을 모두 지난다(``test_rule_verdict_exceptions``
가 센다). ``ready`` 는 칸마다 불려 그 갈래의 처음 상태를 만들고 낼 이벤트를 준다.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from ante.account.models import AccountStatus
from ante.core.price import SYNCED_PRICE_MISSING
from ante.eventbus.events import OrderApprovedEvent
from ante.rule.base import Rule, RuleAction, RuleContext, RuleEvaluation, RuleResult
from ante.rule.global_rules import DailyLossLimitRule
from ante.rule.strategy_rules import TradeFrequencyRule, UnrealizedLossLimitRule
from tests.unit._readiness_gate_helpers import not_ready_registry
from tests.unit._rule_verdict_rig import (
    ACCOUNT,
    BOT,
    BUDGET,
    COUNT,
    LIMIT,
    LOT,
    MODIFY,
    NEW,
    POSITIONS,
    REALIZED,
    SNAPSHOT,
    STRATEGY,
    SUMMARY,
    SYMBOL,
    Bench,
)

GUARDED = "guarded-order"
HOUR_AGO = "2026-12-29T00:00:00+00:00"
HOUR_AHEAD = "2026-12-29T02:00:00+00:00"


@dataclass(frozen=True)
class Scenario:
    """갈래 하나. ``prepare`` 는 한 번, ``ready`` 는 칸마다 부른다."""

    lane: str
    name: str
    ready: Callable[[Bench], Any]
    prepare: Callable[[Bench], Awaitable[None]] | None = None

    def __str__(self) -> str:
        return f"{self.lane}-{self.name}"


async def _price(symbol: str) -> float:
    return LIMIT


async def _no_price(symbol: str) -> float:
    raise RuntimeError("시세가 없다")


async def _bad_price(symbol: str) -> float:
    return float("nan")


def _measured(made: Bench) -> None:
    """체결 수와 보유의 평가를 읽는 룰을 두 계층에 둔다."""
    made.engine.add_account_rule(TradeFrequencyRule("freq", {}))
    made.engine.add_strategy_rule(STRATEGY, UnrealizedLossLimitRule("loss", {}))
    made.engine.add_strategy_rule(STRATEGY, TradeFrequencyRule("freq-s", {}))


def _passing(made: Bench) -> None:
    made.rule(RuleResult.PASS)
    _measured(made)


def _order(side: str = "buy", **over: Any) -> Callable[[Bench], Any]:
    def ready(made: Bench) -> Any:
        _passing(made)
        return made.request(side, **over)

    return ready


def _market(resolver: Any) -> Callable[[Bench], Any]:
    def ready(made: Bench) -> Any:
        _passing(made)
        made.engine.set_market_price_resolver(resolver)
        return made.request("buy", order_type="market", price=None)

    return ready


def _ruled(
    result: RuleResult,
    action: RuleAction | None = None,
    change: Callable[[Bench], None] = lambda _: None,
) -> Callable[[Bench], Any]:
    def ready(made: Bench) -> Any:
        made.rule(result, action)
        change(made)
        return made.request("buy")

    return ready


def _with(change: Callable[[Bench], None], side: str = "buy") -> Callable[[Bench], Any]:
    def ready(made: Bench) -> Any:
        _passing(made)
        change(made)
        return made.request(side)

    return ready


def _suspend(made: Bench) -> None:
    made.desk.account.status = AccountStatus.SUSPENDED


def _not_ready(made: Bench) -> None:
    made.engine._runtime_readiness = not_ready_registry(ACCOUNT)


def _no_meta(made: Bench) -> None:
    made.engine._account = None
    made.accounts.fail_from = 2


def _fetched_meta(made: Bench) -> None:
    made.engine._account = None


def _no_rules(made: Bench) -> None:
    made.engine.mark_rules_unavailable("read_error")


def _failing(*names: str) -> Callable[[Bench], None]:
    def change(made: Bench) -> None:
        made.inputs.fail = set(names)

    return change


def _no_fields(made: Bench) -> None:
    made.accounts.fail_from = 2


def _no_snapshot(made: Bench) -> None:
    made.inputs.snapshot = None
    made.engine.add_account_rule(DailyLossLimitRule("daily", {}))


def _empty_snapshot(made: Bench) -> None:
    made.inputs.snapshot = {"snapshot_date": "2026-12-28", "total_asset": 0.0}
    made.engine.add_account_rule(DailyLossLimitRule("daily", {}))


def _unpriced_holding(made: Bench) -> None:
    made.inputs.synced = (None, SYNCED_PRICE_MISSING)


def _changed_holding(made: Bench) -> None:
    """마지막 동기화 뒤에 바뀐 보유라 평가에서 뺀다."""
    made.inputs.synced = (None, SYNCED_PRICE_MISSING)
    made.inputs.updated_at = "2026-12-29 00:30:00"


def _missing_fill(made: Bench) -> None:
    """주문번호 없는 체결을 본 계좌."""
    made.desk.tracker.saw_nameless(ACCOUNT, "20261229", frozenset({""}))


class _Explodes(Rule):
    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        raise RuntimeError("룰의 가짜 실패")


def _explode(made: Bench) -> None:
    made.engine.add_account_rule(_Explodes("boom", {}))


def _named(made: Bench) -> None:
    """종목의 이름을 아는 조립."""
    made.engine._instrument_service = SimpleNamespace(
        format_label=lambda symbol, exchange: f"{symbol} 이름"
    )


def _no_service(made: Bench) -> None:
    made.engine._account_service = None


def _deleted(made: Bench) -> None:
    made.accounts.deleted = True


def _left_open(submitted_at: str) -> Callable[[Bench], Awaitable[None]]:
    """그 시각에 낸 매수가 체결을 모른 채 남아 있게 한다(지금은 01:00 UTC)."""

    async def prepare(made: Bench) -> None:
        await leave_open(made, submitted_at)

    return prepare


async def leave_open(made: Bench, submitted_at: str) -> None:
    """체결을 모른 채 열린 매수 하나를 추적 기록에 둔다."""
    await made.desk.tracker.open(
        order_id=GUARDED,
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id=STRATEGY,
        broker_order_id="brk-guarded",
        symbol=SYMBOL,
        side="buy",
        order_type="limit",
        ordered_qty=LOT,
        submitted_date="2026-12-29",
        submitted_at=submitted_at,
        order_price=LIMIT,
    )


async def _left_unknown(made: Bench) -> None:
    """접수 여부를 모르는 매수 하나를 제출 기록에 둔다(#3945)."""
    tracker = made.desk.tracker
    await tracker.record_submission(
        OrderApprovedEvent(
            account_id=ACCOUNT,
            order_id=GUARDED,
            bot_id=BOT,
            strategy_id=STRATEGY,
            symbol=SYMBOL,
            side="buy",
            quantity=LOT,
            price=LIMIT,
            order_type="limit",
        )
    )
    await tracker.submissions.close(GUARDED, alive=True, number=None)


def nothing_held(made: Bench) -> None:
    made.inputs.held = 0.0


NEW_SCENARIOS = [
    Scenario(NEW, "buy", _order("buy")),
    Scenario(NEW, "sell", _order("sell")),
    Scenario(NEW, "market-buy", _market(_price)),
    Scenario(NEW, "market-buy-no-quote", _market(_no_price)),
    Scenario(NEW, "market-buy-bad-quote", _market(_bad_price)),
    Scenario(NEW, "warned", _ruled(RuleResult.WARN)),
    Scenario(NEW, "rejected-notify", _ruled(RuleResult.REJECT)),
    Scenario(NEW, "rejected-stop-bot", _ruled(RuleResult.BLOCK)),
    Scenario(NEW, "rejected-halt", _ruled(RuleResult.REJECT, RuleAction.HALT_ACCOUNT)),
    Scenario(
        NEW,
        "rejected-named",
        _ruled(RuleResult.REJECT, RuleAction.NOTIFY, _named),
    ),
    Scenario(
        NEW,
        "rejected-halt-deleted",
        _ruled(RuleResult.REJECT, RuleAction.HALT_ACCOUNT, _deleted),
    ),
    Scenario(
        NEW,
        "rejected-halt-no-service",
        _ruled(RuleResult.REJECT, RuleAction.HALT_ACCOUNT, _no_service),
    ),
    Scenario(NEW, "warned-notify", _ruled(RuleResult.WARN, RuleAction.NOTIFY)),
    Scenario(NEW, "exploded", _with(_explode)),
    Scenario(NEW, "suspended", _with(_suspend)),
    Scenario(NEW, "not-ready", _with(_not_ready)),
    Scenario(NEW, "no-meta", _with(_no_meta)),
    Scenario(NEW, "fetched-meta", _with(_fetched_meta)),
    Scenario(NEW, "no-rules", _with(_no_rules)),
    Scenario(NEW, "no-treasury", _with(_failing(SUMMARY, BUDGET))),
    Scenario(NEW, "sell-no-inputs", _with(_failing(SUMMARY, POSITIONS), "sell")),
    Scenario(NEW, "sell-no-realized", _with(_failing(REALIZED), "sell")),
    Scenario(NEW, "no-count", _with(_failing(COUNT))),
    Scenario(NEW, "no-fields", _with(_no_fields)),
    Scenario(NEW, "no-snapshot", _with(_no_snapshot)),
    Scenario(NEW, "empty-snapshot", _with(_empty_snapshot)),
    Scenario(NEW, "changed-holding", _with(_changed_holding)),
    Scenario(NEW, "unpriced-holding", _with(_unpriced_holding)),
    Scenario(NEW, "missing-fill", _with(_missing_fill)),
    Scenario(NEW, "guarded", _with(nothing_held), _left_open(HOUR_AGO)),
    Scenario(NEW, "guarded-held", _order("buy"), _left_open(HOUR_AGO)),
    Scenario(NEW, "guarded-unknown", _order("buy"), _left_unknown),
    Scenario(NEW, "guarded-ahead", _with(nothing_held), _left_open(HOUR_AHEAD)),
    Scenario(NEW, "bad-side", _order("hold")),
    Scenario(NEW, "bad-type", _order(order_type="stop")),
    Scenario(NEW, "bad-symbol", _order(symbol="ABC")),
    Scenario(NEW, "bad-us-symbol", _order(symbol="aapl", exchange="US")),
    Scenario(NEW, "part-us-share", _order(symbol="A", exchange="US", quantity=0.5)),
    Scenario(NEW, "no-price", _order(price=None)),
    Scenario(NEW, "stop-without-price", _order(order_type="stop_limit", price=None)),
    Scenario(NEW, "no-stop-price", _order(order_type="stop_limit")),
    Scenario(NEW, "odd-stop-price", _order(stop_price="1")),
    Scenario(NEW, "negative-stop-price", _order(stop_price=-1.0)),
    Scenario(NEW, "zero-stop-price", _order(stop_price=0.0)),
    Scenario(NEW, "odd-quantity", _order(quantity="1")),
    Scenario(NEW, "negative-quantity", _order(quantity=-1.0)),
    Scenario(NEW, "zero-quantity", _order(quantity=0.0)),
    Scenario(NEW, "odd-price", _order(price="1")),
    Scenario(NEW, "negative-price", _order(price=-1.0)),
    Scenario(NEW, "zero-price", _order(price=0.0)),
]


def _modified(
    side: str,
    change: Callable[[Bench], None] = lambda _: None,
    result: RuleResult = RuleResult.PASS,
    **over: Any,
) -> tuple[Callable[[Bench], Any], Callable[[Bench], Awaitable[None]]]:
    async def prepare(made: Bench) -> None:
        await made.rest(side)

    def ready(made: Bench) -> Any:
        made.rule(result)
        _measured(made)
        change(made)
        return made.modify(**over)

    return ready, prepare


def _modify(name: str, *args: Any, **over: Any) -> Scenario:
    ready, prepare = _modified(*args, **over)
    return Scenario(MODIFY, name, ready, prepare)


MODIFY_SCENARIOS = [
    _modify("buy", "buy"),
    _modify("sell", "sell"),
    _modify("rejected", "sell", lambda _: None, RuleResult.REJECT),
    _modify("blocked", "buy", lambda _: None, RuleResult.BLOCK),
    _modify("exploded", "sell", _explode),
    _modify("suspended", "sell", _suspend),
    _modify("no-rules", "sell", _no_rules),
    _modify("bad-price", "sell", price=-1.0),
    _modify("no-fields", "sell", _no_fields),
    _modify("no-inputs", "sell", _failing(SUMMARY, BUDGET, POSITIONS, REALIZED)),
    _modify("no-snapshot", "buy", _no_snapshot),
    _modify("failed-snapshot", "buy", _failing(SNAPSHOT)),
]

SCENARIOS = [*NEW_SCENARIOS, *MODIFY_SCENARIOS]
