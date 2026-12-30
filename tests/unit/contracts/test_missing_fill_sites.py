"""빠진 체결의 매수의 관문이 기대는 자리를 잠근다 (#4000, 스펙 rule-engine 07).

- 룰이 읽는 칸 가운데 체결에서 셈한 것의 범위가 룰의 ``FILL_SCOPE`` 와 같다. 문맥의
  새 칸은 아래 두 표에 없으면 붉다.
- 까닭을 보는 자리는 둘이고, 둘째와 룰 평가의 사이에 기다림이 없다. 대사가 메모리에서
  까닭을 묻는 것도 같은 읽기다.
- 까닭의 상세는 ``FillDoubt`` 의 전부를 다룬다.

까닭을 적는 자리의 닫힌 표는 ``test_fill_report_sites.py`` (보류)와
``test_unfinished_list_sites.py`` (번호 없는 체결)에 있다.
"""

from __future__ import annotations

import ast
import dataclasses
from typing import Any

import pytest

from ante.broker.unfit_fills import _DETAILS, FillScope
from ante.rule.base import Rule, RuleContext, RuleEvaluation
from ante.rule.engine import RULE_REGISTRY
from ante.trade.order_tracker import FillDoubt
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

ENGINE, TRACKER = "rule/engine.py", "trade/order_tracker.py"
COUNT = "recent_trade_count"
FROM_FILLS = {
    "current_position": FillScope.SYMBOL,
    "unrealized_pnl": FillScope.BOT,
    "daily_pnl": FillScope.ACCOUNT,
    "total_exposure": FillScope.ACCOUNT,
    COUNT: FillScope.ACCOUNT,
}
"체결에서 셈한 칸과, 어느 주문의 체결이 빠지면 그 값이 틀리는가."
NOT_FROM_FILLS = {
    **dict.fromkeys(
        "bot_id account_id strategy_id symbol side quantity order_type price "
        "current_price current_time".split(),
        "주문과 지금의 값이다",
    ),
    **dict.fromkeys(
        "exchange currency account_status trading_hours_start trading_hours_end "
        "timezone available_balance bot_allocated_budget".split(),
        "계좌와 예산의 설정이다",
    ),
    **dict.fromkeys(
        "total_pnl prev_day_total_asset total_asset exposure_unavailable".split(),
        "증권사의 요약과 앞날의 스냅샷이다",
    ),
    "metadata": "칸마다 따로 센다",
}


class _Noted(dict[str, Any]):
    def __init__(self, seen: set[str], **given: Any) -> None:
        super().__init__(given)
        self._seen = seen

    def __contains__(self, key: object) -> bool:
        self._seen.add(str(key))
        return super().__contains__(key)

    def __getitem__(self, key: str) -> Any:
        self._seen.add(key)
        return super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        self._seen.add(key)
        return super().get(key, default)


class _Reading(RuleContext):
    """읽은 칸의 이름을 적는 문맥."""

    def __getattribute__(self, name: str) -> Any:
        if name in RuleContext.__dataclass_fields__:
            object.__getattribute__(self, "__dict__").setdefault("_read", set()).add(
                name
            )
        return super().__getattribute__(name)


def _read_by(kind: type[Rule]) -> set[str]:
    """그 룰이 매수를 통과시키고 거부하는 두 문맥에서 읽은 칸."""
    seen: set[str] = set()
    for size in (0.0, 1e9):
        context = _Reading(
            account_id="acc",
            side="buy",
            quantity=1.0,
            current_price=1.0,
            current_position=size,
            unrealized_pnl=-size,
            daily_pnl=-size,
            total_exposure=size,
            prev_day_total_asset=1.0,
            total_asset=1.0,
            bot_allocated_budget=1.0,
            metadata=_Noted(seen, **{COUNT: int(size)}),
        )
        vars(context)["_read"] = seen
        kind("r", {}).evaluate(context)
    return seen


def _scope_of(read: set[str]) -> FillScope:
    assert read <= FROM_FILLS.keys() | NOT_FROM_FILLS.keys()
    return max((FROM_FILLS[n] for n in read & FROM_FILLS.keys()), default=FillScope(0))


@pytest.mark.parametrize("kind", RULE_REGISTRY.values(), ids=list(RULE_REGISTRY))
def test_the_scope_of_a_rule_is_what_it_reads(kind: type[Rule]) -> None:
    assert "FILL_SCOPE" in vars(kind), "룰마다 스스로 정한다"
    assert kind.FILL_SCOPE == _scope_of(_read_by(kind))


def test_every_field_of_the_context_is_classified() -> None:
    fields = {field.name for field in dataclasses.fields(RuleContext)}
    assert FROM_FILLS.keys().isdisjoint(NOT_FROM_FILLS)
    assert (FROM_FILLS.keys() | NOT_FROM_FILLS.keys()) - fields == {
        COUNT,
        "current_time",
    }
    assert fields <= FROM_FILLS.keys() | NOT_FROM_FILLS.keys()


def test_control_a_rule_that_reads_more_than_it_says_is_found() -> None:
    class Quiet(Rule):
        def evaluate(self, context: RuleContext) -> RuleEvaluation:
            assert context.daily_pnl is not None
            return None  # type: ignore[return-value]

    assert Quiet.FILL_SCOPE is FillScope.ACCOUNT, "정하지 않으면 계좌 전체다"
    assert _scope_of(_read_by(Quiet)) is FillScope.ACCOUNT
    assert _scope_of(set()) is FillScope.NONE


def test_every_doubt_has_a_detail() -> None:
    assert _DETAILS.keys() == set(FillDoubt.__members__)


HANDLER = (ENGINE, "RuleEngine._on_order_request")
GATE = (ENGINE, "RuleEngine._missing_fill")


def looks(sources: _Sources, name: str) -> list[_Site]:
    """그 이름의 메서드를 부르는 자리."""
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
    )


def around_the_judgment(sources: _Sources) -> list[str]:
    """앞의 봄과 그 다음 문장, 뒤의 봄에서 룰 평가까지의 문장들."""
    [body] = [
        node.body
        for site, node in _nodes({ENGINE: sources[ENGINE]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == HANDLER[1][11:]
    ]
    lines = [ast.unparse(statement) for statement in body]
    [first] = [i for i, line in enumerate(lines) if line.startswith("before = ")]
    [last] = [i for i, line in enumerate(lines) if line.startswith("missing = ")]
    [judged] = [i for i, line in enumerate(lines) if line.startswith("result = ")]
    return lines[first : first + 2] + lines[last : judged + 1]


AROUND = [
    "before = self._doubts(event.side)",
    "account = await self._read_account()",
    "missing = self._missing_fill(context, strategy_context, before)",
    "if missing is not None:\n    await self._refuse_missing_fill(event, missing)\n"
    "    return",
    "result = self.evaluate(context, strategy_context)",
]


def test_the_doubts_are_looked_at_twice_and_nothing_waits_before_the_judgment() -> None:
    sources = _sources()
    assert looks(sources, "_doubts") == sorted([HANDLER, GATE])
    assert looks(sources, "doubts") == [
        (ENGINE, "RuleEngine._doubts"),
        (TRACKER, "OrderTracker._doubts_on"),
        (TRACKER, "OrderTracker.may_rest"),
        (TRACKER, "OrderTracker.only_rested"),
    ]
    assert looks(sources, "_missing_fill") == [HANDLER]
    assert around_the_judgment(sources) == AROUND
    waits = [
        site
        for site, node in _nodes(sources)
        if site in (GATE, (ENGINE, "RuleEngine._doubts"))
        and isinstance(node, ast.Await)
    ]
    assert waits == []


def test_the_two_deadlines_are_one_formula() -> None:
    """총 노출의 입력의 기한과 체결 내역의 읽기의 기한이 같은 함수에 묻는다."""
    assert looks(_sources(), "overdue") == [
        (TRACKER, "OrderTracker.doubts"),
        ("treasury/treasury.py", "Treasury._sync_overdue"),
    ]


def test_control_a_wait_before_the_judgment_is_found() -> None:
    line = "        result = self.evaluate(context, strategy_context)\n"
    changed = _changed(ENGINE, line, "        await asyncio.sleep(0)\n" + line)
    assert around_the_judgment(changed) != AROUND
