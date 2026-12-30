"""정정의 승인의 속성 테스트 (#3911).

임의의 순위와 차례로 구독한 처리기들(판정의 결과가 저마다 다른 엔진, 다른 계좌의 엔진,
아무것도 남기지 않는 처리기, 예외를 내는 처리기) 위에서 정정을 새로 내거나 다시 내고,
그 사이에 처리기의 구독을 푼다. 규칙이 승인했고 거부한 규칙이 없을 때만 승인마다 한 번
증권사에 요청이 간다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from ante.account.models import Account, TradingMode
from ante.eventbus.bus import EventBus
from ante.eventbus.events import OrderModifyEvent, OrderModifyRejectedEvent
from ante.gateway.gateway import APIGateway
from ante.gateway.rate_limiter import RateLimitConfig
from ante.rule.base import (
    Rule,
    RuleAction,
    RuleContext,
    RuleEvaluation,
    RuleResult,
)
from ante.rule.engine import RuleEngine
from tests.unit._number_fakes import tells_numbers

ACCT = "acct"
ACCOUNT = Account(
    account_id=ACCT,
    name="계좌",
    exchange="KRX",
    currency="KRW",
    broker_type="kis-domestic",
    trading_mode=TradingMode.LIVE,
    broker_config={"is_paper": False},
)
GATE = 50
ALL = frozenset(range(7))
PASSES: dict[str, Any] = {"pass": RuleResult.PASS, "warn": RuleResult.WARN}
REFUSALS: dict[str, Any] = {
    "reject": RuleResult.REJECT,
    "block": RuleResult.BLOCK,
    "word": "maybe",
    "none": None,
}
OTHERS = ("no_rules", "unavailable", "explodes", "other_account", "silent", "raises")


class _Fixed(Rule):
    def __init__(self, result: Any) -> None:
        super().__init__("fixed", {"type": "test"})
        self.result = result

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        if self.result == "explodes":
            raise RuntimeError("룰의 예외")
        return RuleEvaluation("fixed", "fixed", self.result, RuleAction.LOG, "no")


@dataclass(frozen=True)
class Receiver:
    """정정을 받는 처리기 하나."""

    kind: str
    priority: int
    strategy_tier: bool

    @property
    def approves(self) -> bool:
        return self.kind in PASSES or self.kind == "no_rules"

    @property
    def refuses(self) -> bool:
        return self.kind in REFUSALS or self.kind in ("unavailable", "explodes")

    def handler(self, bus: EventBus) -> Callable[[Any], Any]:
        if self.kind == "silent":
            return lambda event: None
        if self.kind == "raises":
            return lambda event: _raise()
        account = "other" if self.kind == "other_account" else ACCT
        engine = RuleEngine(bus, account_id=account, account=ACCOUNT)
        if self.kind == "unavailable":
            engine.mark_rules_unavailable("read_error")
        elif self.kind not in ("no_rules", "other_account"):
            rule = _Fixed({**PASSES, **REFUSALS}.get(self.kind, self.kind))
            if self.strategy_tier:
                engine.add_strategy_rule("s1", rule)
            else:
                engine.add_account_rule(rule)
        return engine._on_order_modify


def _raise() -> None:
    raise RuntimeError("처리기의 예외")


receivers = st.builds(
    Receiver,
    st.sampled_from([*PASSES, *REFUSALS, *OTHERS]),
    st.sampled_from([0, GATE - 1, GATE, GATE + 1, 100]),
    st.booleans(),
)


class Gate:
    """실제 게이트웨이와 요청을 세는 가짜 증권사."""

    def __init__(self, bus: EventBus, side: str) -> None:
        self.asked = 0
        self.reasons: list[str] = []
        record = SimpleNamespace(
            account_id=ACCT,
            order_id="o1",
            bot_id="b1",
            broker_order_id="bk",
            symbol="005930",
            side=side,
            status="open",
            order_type="limit",
            ordered_qty=1.0,
            order_price=100.0,
            exchange="KRX",
        )
        gateway = APIGateway(
            account_service=SimpleNamespace(  # type: ignore[arg-type]
                get_broker=_gives(self), get=_gives(ACCOUNT)
            ),
            eventbus=bus,
            rate_config=RateLimitConfig(100_000, 60),
            order_tracker=tells_numbers(SimpleNamespace(get=_gives(record)), record),
        )
        self.handler = gateway._on_order_modify
        bus.subscribe(OrderModifyRejectedEvent, lambda e: self.reasons.append(e.reason))

    async def modify_order(self, *_: Any, **__: Any) -> str:
        self.asked += 1
        return "bk+"


def _gives(value: Any) -> Callable[..., Any]:
    async def give(*_: Any) -> Any:
        return value

    return give


@dataclass(frozen=True)
class Step:
    """정정 한 번. 새 이벤트이거나 앞의 것을 다시 내며, 먼저 구독 몇을 푼다."""

    again: bool
    gone: frozenset[int]


steps = st.builds(
    Step, st.booleans(), st.frozensets(st.integers(0, 6), max_size=3) | st.just(ALL)
)


@given(
    ahead=st.lists(receivers, max_size=4),
    behind=st.lists(receivers, max_size=3),
    plan=st.lists(steps, min_size=1, max_size=4),
    side=st.sampled_from(["buy", "sell"]),
)
def test_a_modify_goes_out_only_with_an_approval(
    ahead: list[Receiver], behind: list[Receiver], plan: list[Step], side: str
) -> None:
    """요청의 수가 승인과 거부로 센 수와 같고, 판정이 없으면 게이트웨이가 거부한다."""

    async def run() -> None:
        bus = EventBus()
        gate = Gate(bus, side)
        live: dict[int, tuple[Receiver, bool, Callable[[Any], Any]]] = {}

        def join(receiver: Receiver, *, first: bool) -> None:
            handler = receiver.handler(bus)
            bus.subscribe(OrderModifyEvent, handler, priority=receiver.priority)
            early = receiver.priority >= GATE if first else receiver.priority > GATE
            live[len(live)] = (receiver, early, handler)

        for receiver in ahead:
            join(receiver, first=True)
        bus.subscribe(OrderModifyEvent, gate.handler, priority=GATE)
        for receiver in behind:
            join(receiver, first=False)

        event: OrderModifyEvent | None = None
        approved = refused = False
        for step in plan:
            for number in step.gone & live.keys():
                bus.unsubscribe(OrderModifyEvent, live.pop(number)[2])
            if event is None or not step.again:
                event = _modify(side)
                approved = refused = False
            asked, told = gate.asked, len(gate.reasons)
            await bus.publish(event)
            before = [r for r, early, _ in live.values() if early]
            after = [r for r, early, _ in live.values() if not early]
            approved |= any(r.approves for r in before)
            refused |= any(r.refuses for r in before)
            assert gate.asked - asked == int(approved and not refused)
            assert ("modify_not_approved" in gate.reasons[told:]) is (
                not approved and not refused
            )
            approved = any(r.approves for r in after)
            refused |= any(r.refuses for r in after)

    asyncio.run(run())


def _modify(side: str) -> OrderModifyEvent:
    return OrderModifyEvent(
        account_id=ACCT,
        bot_id="b1",
        strategy_id="s1",
        order_id="o1",
        symbol="005930",
        side=side,
        price=90.0,
    )
