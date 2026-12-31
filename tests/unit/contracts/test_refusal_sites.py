"""새 주문을 거부하는 자리와 그 까닭의 표를 소스에서 잠근다 (#3904).

- 까닭의 값과 표의 행이 같다.
- 규칙 모듈의 거부는 모두 까닭을 적고, 까닭을 적는 자리와 그 수가 목록과 같다.
- 거부의 이벤트를 만드는 자리는 하나이고 그것을 부르는 자리는 ``_refuse`` 하나다.
- 알림을 만드는 함수는 매수도 알리는 까닭에만 넘긴다. 매도만 알리는 까닭은 글 하나를
  함께 쓰고 까닭마다의 줄이 있다.
- 표의 「조치」의 칸과 룰이 내는 ``NOTIFY`` 가 같다.

거부를 낸 갈래가 바로 돌아가는지는 ``test_rule_verdict_handlers`` 가 본다. 뒤쪽 대조군은
실제 소스를 한 곳 바꾼 사본에서 검사가 붉어지는지 본다.
"""

from __future__ import annotations

import ast
import sys
import types
from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from ante.account.gate import (
    ACCOUNT_STATUS_UNAVAILABLE_REASON,
    ACCOUNT_SUSPENDED_REASON,
    STATUS_UNAVAILABLE,
    account_status_block_reason,
)
from ante.account.models import AccountStatus
from tests.unit.contracts.test_rule_verdict_handlers import (
    _changed,
    _name,
    _nodes,
    _sources,
)

type _Source = Mapping[str, str]

ENGINE = "rule/engine.py"
TABLE = "rule/refusals.py"
GLOBAL = "rule/global_rules.py"
STRATEGY = "rule/strategy_rules.py"
HANDLER = "RuleEngine._on_order_request"
TOLD = {"EACH", "PACED"}
"엔진이 알림을 내는 방식."

SITES = {
    (ENGINE, "RuleEngine._query_treasury_data", "TREASURY_UNAVAILABLE"): 4,
    (ENGINE, "RuleEngine._refuses_order_type", "ORDER_TYPE"): 1,
    (ENGINE, "RuleEngine._refuse_price", "PRICE"): 1,
    (ENGINE, "RuleEngine._refuse_price", "STOP_LIMIT_PRICE"): 1,
    (ENGINE, "RuleEngine._refuse_missing_fill", "FILLS_UNSETTLED"): 1,
    (ENGINE, "RuleEngine._refuse_failed_request", "PREFLIGHT_ERROR"): 1,
    (ENGINE, HANDLER, "ACCOUNT_SUSPENDED"): 1,
    (ENGINE, HANDLER, "ACCOUNT_STATUS_UNAVAILABLE"): 1,
    (ENGINE, HANDLER, "ACCOUNT_METADATA_UNAVAILABLE"): 1,
    (ENGINE, HANDLER, "ACCOUNT_NOT_READY"): 1,
    (ENGINE, HANDLER, "RULES_UNAVAILABLE"): 1,
    (ENGINE, HANDLER, "SIDE"): 1,
    (ENGINE, HANDLER, "SYMBOL"): 1,
    (ENGINE, HANDLER, "QUANTITY"): 4,
    (ENGINE, HANDLER, "UNRECOVERED_BUY"): 1,
    (ENGINE, HANDLER, "POSITIONS_UNAVAILABLE"): 3,
    (ENGINE, HANDLER, "MARKET_QUOTE"): 1,
    (ENGINE, HANDLER, "HOLDING_QUOTE"): 1,
    (GLOBAL, "DailyLossLimitRule.evaluate", "DAILY_LOSS"): 1,
    (GLOBAL, "TotalExposureLimitRule.evaluate", "TOTAL_EXPOSURE"): 1,
    (GLOBAL, "TotalExposureLimitRule.evaluate", "EXPOSURE_UNAVAILABLE"): 1,
    (GLOBAL, "TradingHoursRule.evaluate", "TRADING_HOURS_CLOSED"): 1,
    (GLOBAL, "TradingHoursRule.evaluate", "TRADING_HOURS_TIMEZONE"): 1,
    (STRATEGY, "PositionSizeRule.evaluate", "POSITION_SIZE"): 1,
    (STRATEGY, "UnrealizedLossLimitRule.evaluate", "UNREALIZED_LOSS"): 1,
    (STRATEGY, "TradeFrequencyRule.evaluate", "TRADE_FREQUENCY"): 1,
    (STRATEGY, "TradeFrequencyRule.evaluate", "TRADE_COUNT_UNAVAILABLE"): 1,
}
"""까닭을 적는 자리와 그 수."""

REFUSE_CALLS = {
    "RuleEngine._refuses_order_type": 1,
    "RuleEngine._refuse_price": 2,
    "RuleEngine._refuse_missing_fill": 1,
    "RuleEngine._refuse_failed_request": 1,
    HANDLER: 14,
}
"""``_refuse`` 를 부르는 자리의 수."""


def _table(sources: _Source) -> types.ModuleType:
    """그 소스의 표를 새 모듈로 읽는다."""
    module = types.ModuleType("refusals_read")
    sys.modules[module.__name__] = module
    try:
        exec(compile(sources[TABLE], TABLE, "exec"), module.__dict__)  # noqa: S102
    finally:
        del sys.modules[module.__name__]
    return module


def _calls(sources: _Source, name: str) -> Iterator[tuple[str, str, ast.Call]]:
    for path, owner, node in _nodes(sources, "rule/"):
        if isinstance(node, ast.Call) and _name(node.func) == name:
            yield path, owner, node


def _causes(node: ast.AST) -> set[str]:
    """식 안에 적힌 까닭의 이름."""
    return {
        found.attr
        for found in ast.walk(node)
        if isinstance(found, ast.Attribute) and _name(found.value) == "Refusal"
    }


def without_a_row(sources: _Source) -> set[str]:
    """까닭의 값과 표의 행 가운데 짝이 없는 것과, 근거가 빈 행."""
    module: Any = _table(sources)
    rows = module.REFUSAL_NOTICES
    bare = {str(cause) for cause, row in rows.items() if not row.basis}
    return {str(cause) for cause in set(module.Refusal) ^ rows.keys()} | bare


def cause_sites(sources: _Source) -> Counter[tuple[str, str, str]]:
    """표의 밖에서 까닭을 적는 자리."""
    return Counter(
        (path, owner, node.attr)
        for path, owner, node in _nodes(sources)
        if path != TABLE
        and isinstance(node, ast.Attribute)
        and _name(node.value) == "Refusal"
    )


def unexplained(sources: _Source) -> list[tuple[str, str]]:
    """까닭이 없는 룰의 거부와, 까닭이 있는 룰의 통과."""
    found = []
    for path, owner, node in _calls(sources, "RuleEvaluation"):
        given = {k.arg: k.value for k in node.keywords}
        passes = _name(given.get("result")) in ("PASS", "WARN")
        if passes == bool("refusal" in given and _causes(given["refusal"])):
            found.append((path, owner))
    return found


def makers(sources: _Source) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """거부의 이벤트를 만드는 자리와, 그 함수를 쓰는 자리."""
    made = {(p, owner) for p, owner, _ in _calls(sources, "OrderRejectedEvent")}
    used = {
        (path, owner)
        for path, owner, node in _nodes(sources, "rule/")
        if isinstance(node, ast.Name | ast.Attribute)
        and _name(node) == "_build_safe_rejected_event"
    }
    return made, used


def refuse_calls(sources: _Source) -> Counter[str]:
    return Counter(owner for _, owner, _ in _calls(sources, "_refuse"))


def misbuilt(sources: _Source) -> list[str]:
    """알림을 만드는 함수의 유무가 표의 칸과 다른 ``_refuse`` 의 호출."""
    rows: Any = _table(sources).REFUSAL_NOTICES
    rules = {name for path, _, name in cause_sites(sources) if path != ENGINE}
    named = {
        "input_failure": {"TREASURY_UNAVAILABLE", "POSITIONS_UNAVAILABLE"},
        "result.refusal": rules,
    }
    found = []
    for _, _, node in _calls(sources, "_refuse"):
        cause = node.args[1]
        causes = _causes(cause) or named[ast.unparse(cause)]
        cells = {row.buy.name for one, row in rows.items() if one.name in causes}
        given = [*node.args[3:4], *(k.value for k in node.keywords if k.arg == "build")]
        built = bool(given) and ast.unparse(given[0]) != "None"
        if bool(cells & TOLD) != built:
            found.append(ast.unparse(cause))
    return found


def unhinted(sources: _Source) -> set[str]:
    """매도만 알리는 까닭과 까닭마다의 줄 가운데 짝이 없는 것."""
    module: Any = _table(sources)
    rows = module.REFUSAL_NOTICES.items()
    told = {c for c, row in rows if row.sell.name in TOLD and row.buy.name not in TOLD}
    return {cause.name for cause in told ^ module.SELL_HINTS.keys()}


def quiet_sells(sources: _Source) -> set[str]:
    """매도의 거부를 알리지 않는 까닭."""
    rows: Any = _table(sources).REFUSAL_NOTICES
    return {cause.name for cause, row in rows.items() if row.sell.name == "SILENT"}


def unpaired_actions(sources: _Source) -> set[str]:
    """표의 「조치」의 칸과 ``NOTIFY`` 를 내는 거부 가운데 짝이 없는 것."""
    rows: Any = _table(sources).REFUSAL_NOTICES
    written = {c.name for c, row in rows.items() if row.buy.name == "ACTION"}
    written |= {c.name for c, row in rows.items() if row.sell.name == "ACTION"}
    notified: set[str] = set()
    for _, _, node in _calls(sources, "RuleEvaluation"):
        given = {k.arg: k.value for k in node.keywords}
        if "refusal" in given and _name(given["action"]) == "NOTIFY":
            notified |= _causes(given["refusal"])
    return written ^ notified


# ── 지금의 소스 ──


def test_every_cause_has_a_row_and_a_basis() -> None:
    assert without_a_row(_sources()) == set()


def test_the_causes_are_written_only_at_the_listed_places() -> None:
    assert cause_sites(_sources()) == SITES
    causes = {cause.name for cause in _table(_sources()).Refusal}
    assert {name for _, _, name in SITES} == causes


def test_every_refusal_of_a_rule_names_its_cause() -> None:
    assert unexplained(_sources()) == []


def test_a_new_order_is_refused_in_one_place() -> None:
    assert makers(_sources()) == (
        {(ENGINE, "_build_safe_rejected_event")},
        {(ENGINE, "RuleEngine._refuse")},
    )
    assert refuse_calls(_sources()) == REFUSE_CALLS


def test_a_notice_is_built_only_for_a_cause_the_table_tells() -> None:
    assert misbuilt(_sources()) == []


def test_every_cause_told_only_for_a_sell_has_its_line() -> None:
    assert unhinted(_sources()) == set()


def test_only_an_unreadable_side_is_a_quiet_sell() -> None:
    """매도의 거부는 까닭이 무엇이든 알린다."""
    assert quiet_sells(_sources()) == {"SIDE"}


def test_the_action_cells_are_the_refusals_that_notify() -> None:
    assert unpaired_actions(_sources()) == set()


def test_the_account_status_has_only_the_two_reasons() -> None:
    """엔진은 두 사유 가운데 정지가 아닌 것을 읽지 못한 상태로 적는다."""
    states = [*AccountStatus, STATUS_UNAVAILABLE, None]
    assert {account_status_block_reason(state) for state in states} == {
        None,
        ACCOUNT_SUSPENDED_REASON,
        ACCOUNT_STATUS_UNAVAILABLE_REASON,
    }


# ── 대조군 ──


def test_control_a_cause_without_a_row_is_found() -> None:
    line = '    SIDE = "side"\n'
    changed = _changed(TABLE, line, f'{line}    NEW = "new"\n')
    assert without_a_row(changed) == {"new"}


@pytest.mark.parametrize("cause", ["TRADING_HOURS_CLOSED", "EXPOSURE_UNAVAILABLE"])
def test_control_a_rule_that_refuses_without_a_cause_is_found(cause: str) -> None:
    line = f"                refusal=Refusal.{cause},\n"
    changed = _changed(GLOBAL, line, "")
    assert len(unexplained(changed)) == 1
    assert cause_sites(changed) != SITES


_SIDE = "            await self._refuse(event, Refusal.SIDE, reason)\n"


@pytest.mark.parametrize("event", ["OrderRejectedEvent", "_build_safe_rejected_event"])
def test_control_a_refusal_past_the_one_place_is_found(event: str) -> None:
    line = f"            await self._eventbus.publish({event}(event=event))\n"
    changed = _changed(ENGINE, _SIDE, line)
    assert makers(changed) != makers(_sources())
    assert refuse_calls(changed) != REFUSE_CALLS


def test_control_a_neighbouring_cause_is_found() -> None:
    changed = _changed(ENGINE, _SIDE, _SIDE.replace("SIDE", "SYMBOL"))
    assert cause_sites(changed) != SITES


@pytest.mark.parametrize(
    ("cause", "old", "new"),
    [
        ("SYMBOL", "_SILENT, _PACED", "_PACED, _PACED"),
        ("RULES_UNAVAILABLE", "_EACH, _EACH", "_SILENT, _EACH"),
    ],
)
def test_control_a_cell_without_its_notice_is_found(
    cause: str, old: str, new: str
) -> None:
    line = f"    Refusal.{cause}: RefusalNotice({old}, "
    changed = _changed(TABLE, line, f"    Refusal.{cause}: RefusalNotice({new}, ")
    assert misbuilt(changed) == [f"Refusal.{cause}"]


def test_control_a_quiet_sell_is_found() -> None:
    line = "    Refusal.QUANTITY: RefusalNotice(_SILENT, _PACED, "
    new = "    Refusal.QUANTITY: RefusalNotice(_SILENT, _SILENT, "
    changed = _changed(TABLE, line, new)
    assert quiet_sells(changed) == {"SIDE", "QUANTITY"}
    assert unhinted(changed) == {"QUANTITY"}


def test_control_an_action_without_its_cell_is_found() -> None:
    line = "    Refusal.DAILY_LOSS: RefusalNotice(_ACTION, "
    changed = _changed(TABLE, line, "    Refusal.DAILY_LOSS: RefusalNotice(_SILENT, ")
    assert unpaired_actions(changed) == {"DAILY_LOSS"}
