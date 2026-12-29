"""정정은 규칙의 승인이 있어야 증권사로 나간다 (#3911).

- 규칙이 승인한 정정의 결과는 ``fixtures/rule_verdict_table.json`` 의 글과 같다. 그
  표(``test_rule_verdict_unchanged``)가 보지 않는 승인의 길을 여기서 본다.
- 승인이 없는 정정은 ``modify_not_approved`` 하나로 끝난다. 승인은 한 번만 쓰고, 거부가
  승인을 이긴다.
- 룰의 결과가 ``RuleResult`` 의 값이 아니면 새 주문과 정정 모두 거부로 끝난다.
"""

from __future__ import annotations

import dataclasses
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.eventbus.events import (
    BotStopEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
)
from ante.eventbus.history import _event_to_dict
from ante.rule import base
from ante.rule.base import Rule, RuleAction, RuleContext, RuleEvaluation, RuleResult
from ante.rule.engine import RuleEngine
from tests.unit._rule_verdict_rig import (
    ACCOUNT,
    LOT,
    MODIFY,
    MODIFY_ERROR,
    MODIFY_PRICE,
    NEW,
    NEW_ERROR,
    STRATEGY,
    Bench,
    ScriptedRule,
    bench,
)
from tests.unit.test_rule_verdict_unchanged import _written

NOT_APPROVED = "modify_not_approved"
GATED = "modify_partial_or_terminal_unsupported"
"가상 계좌의 정정을 승인 뒤에 막는 게이트웨이의 관문의 사유(#3965)."
SIDES = ("buy", "sell")


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[Bench]:
    async with bench(tmp_path / "ledger.db") as opened:
        yield opened


# ── 승인된 정정 ──


def _strategy_rule(made: Bench, result: RuleResult) -> None:
    made.engine.add_strategy_rule(STRATEGY, ScriptedRule(result))


def _no_rules(made: Bench) -> None:
    assert (made.engine._account_rules, made.engine._strategy_rules) == ([], {})


def _strategy_passes(made: Bench) -> None:
    _strategy_rule(made, RuleResult.PASS)


def _strategy_warns(made: Bench) -> None:
    made.rule(RuleResult.PASS)
    _strategy_rule(made, RuleResult.WARN)


def _account_warns(made: Bench) -> None:
    made.rule(RuleResult.WARN)
    _strategy_rule(made, RuleResult.PASS)


def _virtual_account(made: Bench) -> None:
    made.rule(RuleResult.PASS)
    made.desk.account.trading_mode = TradingMode.VIRTUAL


APPROVED: dict[str, Callable[[Bench], None]] = {
    "no_rules": _no_rules,
    "strategy_passes": _strategy_passes,
    "strategy_warns": _strategy_warns,
    "account_warns": _account_warns,
    "virtual_account": _virtual_account,
}


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("case", APPROVED)
async def test_an_approved_modify_ends_as_written(
    made: Bench, case: str, side: str
) -> None:
    """규칙이 승인한 정정은 요청 하나로 끝나고, 이벤트와 통보가 적어 둔 글과 같다.

    가상 계좌의 것은 규칙이 승인한 뒤 게이트웨이의 계좌 모드의 관문이 거부한다.
    """
    await made.rest(side)
    made.reset()
    APPROVED[case](made)
    account = await made.accounts.get(ACCOUNT)
    assert (account.trading_mode is TradingMode.VIRTUAL) is (case == "virtual_account")
    if case == "virtual_account":
        await _approved_then_gated(made)
        return
    for _ in range(2):
        seen = await made.publish(made.modify())
        seen.assert_addressed()
        assert seen.outcome == (0, 1, [])
        assert "\n".join(seen.trace()) == _written()[f"modify/{side}/plain/pass"]


async def _approved_then_gated(made: Bench) -> None:
    """룰이 판정해 통과를 냈고 게이트웨이가 그 승인을 썼는데, 요청은 0이다."""
    assert made.scripted is not None
    assert made.scripted.result is RuleResult.PASS
    for turn in (1, 2):
        event = made.modify()
        seen = await made.publish(event)
        seen.assert_addressed()
        assert len(made.scripted.seen) == turn
        assert getattr(event, "_approved", None) is False
        assert seen.outcome == (0, 0, [GATED])


@pytest.mark.parametrize("side", SIDES)
async def test_a_rule_refuses_a_virtual_modify_before_the_gate(
    made: Bench, side: str
) -> None:
    """규칙이 거부한 가상 계좌의 정정은 실전과 같은 규칙의 사유로 끝난다."""
    await made.rest(side)
    made.reset()
    made.rule(RuleResult.REJECT)
    made.desk.account.trading_mode = TradingMode.VIRTUAL
    event = made.modify()
    seen = await made.publish(event)
    assert getattr(event, "_approved", None) is None
    assert GATED not in seen.reasons
    assert "\n".join(seen.trace()) == _written()[f"modify/{side}/plain/reject"]


# ── 승인이 없는 정정 ──


def _gateway_only(made: Bench) -> None:
    """엔진의 정정의 구독을 푼다."""
    made.desk.bus.unsubscribe(OrderModifyEvent, made.engine._on_order_modify)
    assert [p for p, _ in made.desk.bus.get_handlers(OrderModifyEvent)] == [50]


def _stands_in(made: Bench, handler: Callable[..., Any], priority: int) -> None:
    _gateway_only(made)
    made.desk.bus.subscribe(OrderModifyEvent, handler, priority=priority)


def _other_account(made: Bench) -> None:
    _gateway_only(made)
    RuleEngine(made.desk.bus, account_id="other").start()


def _silent(made: Bench) -> None:
    async def quiet(event: Any) -> None:
        """아무 표지도 남기지 않는다."""

    _stands_in(made, quiet, 100)


def _engine_last(made: Bench) -> None:
    """룰이 통과를 내는 엔진이 게이트웨이의 뒤에 받는다."""
    _stands_in(made, made.engine._on_order_modify, 10)


UNAPPROVED: dict[str, Callable[[Bench], None]] = {
    "no_engine": _gateway_only,
    "other_accounts_engine": _other_account,
    "silent_handler": _silent,
    "passing_engine_after_the_gateway": _engine_last,
}


async def _refused(made: Bench, side: str, event: Any = None) -> None:
    """요청 없이 거부 하나와 전략의 통보 하나로 끝나고 원주문은 그대로다."""
    before = await made.desk.tracker.get(made.order_id)
    seen = await made.publish(event or made.modify())
    seen.assert_addressed()
    assert seen.outcome == (0, 0, [NOT_APPROVED])
    [refused] = seen.of(OrderModifyRejectedEvent)
    assert (refused.account_id, refused.price) == (ACCOUNT, MODIFY_PRICE)
    assert [(u["status"], u["reason"]) for u in seen.updates] == [
        ("modify_rejected", NOT_APPROVED)
    ]
    after = await made.desk.tracker.get(made.order_id)
    assert before == after
    assert after is not None
    assert (after.status, after.side) == ("open", side)


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("case", UNAPPROVED)
async def test_a_modify_without_an_approval_is_refused(
    made: Bench, case: str, side: str
) -> None:
    await made.rest(side)
    made.reset()
    made.rule(RuleResult.PASS)
    UNAPPROVED[case](made)
    event = made.modify()
    await _refused(made, side, event)
    assert bool(made.scripted and made.scripted.seen) is (
        case == "passing_engine_after_the_gateway"
    )


@pytest.mark.parametrize("side", SIDES)
async def test_the_approval_follows_the_subscription_of_the_engine(
    made: Bench, side: str
) -> None:
    """등록의 앞과 푼 뒤의 정정은 거부되고, 등록된 동안의 정정은 나간다."""
    await made.rest(side)
    made.reset()
    made.rule(RuleResult.PASS)
    _gateway_only(made)
    await _refused(made, side)
    made.desk.bus.subscribe(
        OrderModifyEvent, made.engine._on_order_modify, priority=100
    )
    assert (await made.publish(made.modify())).outcome == (0, 1, [])
    _gateway_only(made)
    await _refused(made, side)


async def test_a_modify_without_an_approval_leaves_an_error_log(
    made: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    await made.rest("sell")
    _gateway_only(made)
    with caplog.at_level("ERROR", logger="ante.gateway.gateway"):
        await _refused(made, "sell")
    [record] = caplog.records
    assert made.order_id in record.getMessage()


@pytest.mark.parametrize("side", SIDES)
async def test_an_approval_is_used_once(made: Bench, side: str) -> None:
    """나간 정정의 객체를 다시 내면 새 판정이 없는 한 거부된다."""
    await made.rest(side)
    made.reset()
    rule = made.rule(RuleResult.PASS)
    event = made.modify()
    assert (await made.publish(event)).outcome == (0, 1, [])
    assert (await made.publish(event)).outcome == (0, 1, [])
    assert len(rule.seen) == 2
    _gateway_only(made)
    await _refused(made, side, event)
    assert len(rule.seen) == 2


async def test_an_approval_is_used_even_if_the_request_does_not_go_out(
    made: Bench,
) -> None:
    """승인된 뒤 게이트웨이의 확인에 걸린 정정도 승인을 쓴 것이다."""
    await made.rest("sell")
    made.reset()
    event = made.modify(quantity=LOT + 1)
    seen = await made.publish(event)
    assert seen.outcome == (0, 0, ["modify_qty_change_unsupported"])
    _gateway_only(made)
    await _refused(made, "sell", event)


async def test_a_copy_of_an_approved_modify_is_not_approved(made: Bench) -> None:
    """새로 만든 이벤트는 승인을 물려받지 않는다."""
    await made.rest("sell")
    made.reset()
    event = made.modify()
    await made.engine._on_order_modify(event)
    assert getattr(event, "_approved", None) is True
    _gateway_only(made)
    await _refused(made, "sell", dataclasses.replace(event))


@pytest.mark.parametrize("mark", [1, "True", None, False])
async def test_only_true_is_an_approval(made: Bench, mark: object) -> None:
    await made.rest("sell")
    _gateway_only(made)
    event = made.modify()
    object.__setattr__(event, "_approved", mark)
    await _refused(made, "sell", event)


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("order", ["refused_first", "approved_first"])
async def test_a_refusal_wins_over_an_approval(
    made: Bench, order: str, side: str
) -> None:
    """한 계좌를 엔진 둘이 판정하면 하나의 거부로 나가지 않는다."""
    await made.rest(side)
    made.reset()
    second = RuleEngine(
        made.desk.bus,
        account_id=ACCOUNT,
        account=made.desk.account,
        order_tracker=made.desk.tracker,
    )
    results = (RuleResult.REJECT, RuleResult.PASS)
    if order == "approved_first":
        results = (RuleResult.PASS, RuleResult.REJECT)
    made.rule(results[0])
    second.add_account_rule(ScriptedRule(results[1]))
    made.desk.bus.subscribe(OrderModifyEvent, second._on_order_modify, priority=90)
    event = made.modify()
    assert (await made.publish(event)).outcome == (0, 0, ["scripted reject"])
    assert getattr(event, "_approved", None) is True
    assert getattr(event, "_consumed", None) is True


async def test_the_marks_are_not_stored(made: Bench) -> None:
    """표지는 저장되는 글에 실리지 않는다."""
    await made.rest("sell")
    made.reset()
    plain = made.modify()
    before = _event_to_dict(plain)
    await made.engine._on_order_modify(plain)
    assert getattr(plain, "_approved", None) is True
    written = {**_event_to_dict(plain), "symbol": "", "side": ""}
    assert written == before
    assert not {"_approved", "_consumed"} & {
        f.name for f in dataclasses.fields(OrderModifyEvent)
    }


# ── 모르는 결과 ──


class _Odd(Rule):
    """``RuleResult`` 의 값이 아닌 결과를 내는 룰."""

    def __init__(self, result: Any) -> None:
        super().__init__("odd", {"type": "test"})
        self.result = result

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        return RuleEvaluation("odd", "odd", self.result, RuleAction.STOP_BOT, "odd")


class _Equal:
    """무엇과 견주어도 같다고 답하는 결과."""

    def __eq__(self, other: object) -> bool:
        return True


class _EqualToPass:
    """``PASS`` 와만 같다고 답하는 결과."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and str(other) == "pass"

    def __hash__(self) -> int:
        return hash("pass")


class _NotComparable:
    """견주면 예외를 내는 결과."""

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("견줄 수 없다")


class _EqualWord(str):
    """모르는 글이면서 무엇과 견주어도 같다고 답하는 결과."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = str.__hash__


UNKNOWN: dict[str, Any] = {
    "word": "maybe",
    "none": None,
    "object": object(),
    "equal": _Equal(),
    "equal_to_pass": _EqualToPass(),
    "not_comparable": _NotComparable(),
    "equal_word": _EqualWord("maybe"),
}
NEIGHBOURS = ("alone", "after_a_pass", "before_a_pass")


@pytest.mark.parametrize("neighbour", NEIGHBOURS)
@pytest.mark.parametrize("tier", ["account", "strategy"])
@pytest.mark.parametrize("kind", UNKNOWN)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_an_unknown_result_is_not_a_pass(
    made: Bench, lane: str, side: str, kind: str, tier: str, neighbour: str
) -> None:
    """모르는 결과는 룰의 조치 없이 거부 하나로 끝난다."""
    if lane == MODIFY:
        await made.rest(side)
    made.reset()
    rules: list[Rule] = [_Odd(UNKNOWN[kind])]
    if neighbour == "after_a_pass":
        rules.insert(0, ScriptedRule(RuleResult.PASS))
    elif neighbour == "before_a_pass":
        rules.append(ScriptedRule(RuleResult.PASS))
    for rule in rules:
        if tier == "account":
            made.engine.add_account_rule(rule)
        else:
            made.engine.add_strategy_rule(STRATEGY, rule)
    seen = await made.publish(made.request(side) if lane == NEW else made.modify())
    seen.assert_addressed()
    assert seen.outcome == (0, 0, [NEW_ERROR if lane == NEW else MODIFY_ERROR])
    assert seen.of(BotStopEvent) == []


class _Says(str):
    """담긴 글과 다른 글로 보이는 결과."""

    shown: str

    def __str__(self) -> str:
        return self.shown


def _says(word: str, shown: str) -> Any:
    made = _Says(word)
    made.shown = shown
    assert (str.__str__(made), str(made)) == (word, shown)
    return made


@pytest.mark.parametrize("tier", ["account", "strategy"])
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("lane", [NEW, MODIFY])
@pytest.mark.parametrize(
    ("word", "shown"), [("reject", "pass"), ("block", "pass"), ("pass", "reject")]
)
async def test_the_word_a_result_holds_is_its_meaning(
    made: Bench, word: str, shown: str, lane: str, side: str, tier: str
) -> None:
    """보이는 글이 아니라 담긴 글로 판정한다."""
    if lane == MODIFY:
        await made.rest(side)
    made.reset()
    rule = _Odd(_says(word, shown))
    if tier == "account":
        made.engine.add_account_rule(rule)
    else:
        made.engine.add_strategy_rule(STRATEGY, rule)
    seen = await made.publish(made.request(side) if lane == NEW else made.modify())
    seen.assert_addressed()
    passed = (int(lane == NEW), 1, [])
    assert seen.outcome == (passed if word == "pass" else (0, 0, ["odd"]))


REFUSES = {
    RuleResult.PASS: False,
    RuleResult.WARN: False,
    RuleResult.BLOCK: True,
    RuleResult.REJECT: True,
}
"""룰의 결과마다 주문을 막는지. 열거에 값을 더하면 여기에 처리를 적는다."""


def test_every_result_has_its_meaning_written() -> None:
    assert set(REFUSES) == set(RuleResult)
    assert {result: base.refuses(result) for result in RuleResult} == REFUSES


@pytest.mark.parametrize("kind", UNKNOWN)
def test_the_meaning_of_an_unknown_result_is_an_error(kind: str) -> None:
    with pytest.raises((TypeError, ValueError)):
        base.refuses(UNKNOWN[kind])


@pytest.mark.parametrize("result", list(RuleResult))
def test_the_plain_word_of_a_result_has_the_same_meaning(result: RuleResult) -> None:
    word: Any = str(result.value)
    assert type(word) is str
    assert base.refuses(word) is REFUSES[result]


@pytest.mark.parametrize("tier", ["account", "strategy"])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
@pytest.mark.parametrize("result", list(RuleResult))
async def test_both_lanes_follow_the_written_meaning(
    made: Bench, result: RuleResult, lane: str, tier: str
) -> None:
    if lane == MODIFY:
        await made.rest("sell")
    made.reset()
    rule = ScriptedRule(result)
    if tier == "account":
        made.engine.add_account_rule(rule)
    else:
        made.engine.add_strategy_rule(STRATEGY, rule)
    seen = await made.publish(made.request("sell") if lane == NEW else made.modify())
    passed = (int(lane == NEW), 1, [])
    refused = (0, 0, [f"scripted {result.value}"])
    assert seen.outcome == (refused if REFUSES[result] else passed)
