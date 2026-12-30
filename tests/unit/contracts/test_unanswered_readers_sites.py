"""접수 여부를 모르는 주문이 막는지를 한 함수로 묻는다 (#3945, 스펙 18 4.8절).

- 대사와 매수의 관문(``doubts``), 미복구 매수 가드, 메우기가 부르는 함수는 하나이고,
  부르는 자리와 넘기는 때는 닫힌 목록이다.
- 그 함수의 재료(``sending``, ``unknown``, ``left``)를 직접 읽는 자리도 닫힌 목록이다.
- ``FillDoubt`` 의 값마다 네 읽는 쪽의 답이 스펙의 표에 있다.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from ante.trade.order_tracker import FillDoubt
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

STORE, TRACKER = "trade/order_submissions.py", "trade/order_tracker.py"
ENGINE, POLLER = "rule/engine.py", "broker/fill_scheduler.py"
ENDS = "broker/unanswered_orders.py"
SPEC = "docs/specs/broker-adapter/18-fill-recovery.md"
ASKED: dict[_Site, str] = {
    (TRACKER, "OrderTracker.doubts"): "account_id, stages",
    (ENGINE, "RuleEngine._check_unrecovered_buy_guard"): (
        "self._account_id, (Stage.UNKNOWN,)"
    ),
    (POLLER, "FillReconcileScheduler._unanswered_buys"): "self._account_id, Stage",
}
"그 함수를 부르는 자리와 넘기는 것."
DOUBTS: dict[_Site, str] = {
    (TRACKER, "OrderTracker._doubts_on"): "account_id, Stage",
    (TRACKER, "OrderTracker.may_rest"): "account_id, Stage",
    (TRACKER, "OrderTracker.only_rested"): "account_id, Stage",
    (ENGINE, "RuleEngine._doubts"): "self._account_id",
}
"대사와 관문이 ``doubts`` 에 넘기는 것. 넘기지 않으면 모름만이다."
MATERIAL: set[tuple[_Site, str]] = {
    ((STORE, "OrderSubmissions.unanswered"), "sending"),
    ((STORE, "OrderSubmissions.unanswered"), "unknown"),
    ((STORE, "OrderSubmissions.unknown"), "left"),
    ((STORE, "OrderSubmissions.nameless"), "unknown"),
    ((ENDS, "UnansweredOrders.look"), "unknown"),
    ((ENDS, "UnansweredOrders._due"), "left"),
    ((ENDS, "UnansweredOrders.settle"), "left"),
    ((ENDS, "UnansweredOrders.settle"), "sending"),
}
"재료를 직접 읽는 자리: 그 함수, 그 날의 번호 없는 체결, 모르는 주문의 알림과 끝."


def given(sources: _Sources, name: str) -> dict[_Site, str]:
    """그 메서드를 부르는 자리마다의 인자."""
    return {
        site: ", ".join(ast.unparse(arg) for arg in [*node.args, *node.keywords])
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
    }


def material(sources: _Sources) -> set[tuple[_Site, str]]:
    """제출 기록의 남은 것과 보내는 중인 것을 읽는 자리."""
    return {
        (site, node.func.attr)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("sending", "unknown", "left")
    }


def test_the_four_readers_ask_one_function() -> None:
    sources = _sources()
    assert given(sources, "unanswered") == ASKED
    assert given(sources, "doubts") == DOUBTS
    assert material(sources) == MATERIAL
    readers = given(sources, "_unanswered_buys")
    assert set(readers) == {(POLLER, "FillReconcileScheduler._apply_position_fallback")}


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            ENGINE,
            "submissions.unanswered(self._account_id, (Stage.UNKNOWN,))",
            "submissions.unknown(self._account_id)",
        ),
        (
            POLLER,
            "self._tracker.submissions.unanswered(self._account_id, Stage)",
            "self._tracker.submissions.sending(self._account_id)",
        ),
    ],
)
def test_control_a_reader_with_its_own_judgment_is_found(
    path: str, old: str, new: str
) -> None:
    changed = _changed(path, old, new)
    assert given(changed, "unanswered") != ASKED
    assert material(changed) != MATERIAL


def answered(spec: str) -> dict[str, list[str]]:
    """스펙의 표가 답을 적은 까닭의 이름과, 줄마다의 네 답."""
    section = spec.split("### 4.8 ")[1].split("\n## ")[0]
    found: dict[str, list[str]] = {}
    for line in section.splitlines():
        if named := re.match(r"\| `([A-Z]+)`", line):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            assert len(cells) == 5 and all(cells), line
            found.setdefault(named[1], []).extend(cells[1:])
    return found


def test_every_doubt_has_the_answers_of_the_four_readers() -> None:
    spec = (Path(__file__).resolve().parents[3] / SPEC).read_text(encoding="utf-8")
    assert answered(spec).keys() == set(FillDoubt.__members__)
    without = "\n".join(li for li in spec.splitlines() if "| `UNSEEN`" not in li)
    assert answered(without).keys() != set(FillDoubt.__members__)
