"""대사가 미룬 종목의 표지를 쓰고 읽는 자리를 잠근다 (#4000 S1, 스펙 trade/03-07).

- 표지를 세우고 내리는 자리는 대사뿐이고, 읽는 자리는 까닭의 읽기와 앞당김뿐이다.
- 까닭을 안 뒤와 막힌 쓰기의 뒤에 기다림 없이 세운다. 발행을 기다리는 사이에 까닭이
  풀리면 틈이 난다.
- 내리는 것은 회의 끝의 한 번이다. 예외로 끝난 회는 닿지 않는다.
- 대사의 반복을 넘기는 갈래마다 표지의 답이 있다.
"""

from __future__ import annotations

import ast

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

TRACKER, RECONCILER = "trade/order_tracker.py", "trade/reconciler.py"
ROUND = (RECONCILER, "PositionReconciler.reconcile")
DETECT = (RECONCILER, "PositionReconciler.detect_account_level")
LOOP = ("bot/reconcile_scheduler.py", "ReconcileScheduler._loop")
HOLDS = {(TRACKER, f"OrderTracker.{name}") for name in ("rest", "rests", "rejudged")}
CALLS: dict[str, list[_Site]] = {
    "rest": [ROUND, ROUND],
    "rests": [(TRACKER, "OrderTracker.doubts"), DETECT, ROUND],
    "rejudged": [DETECT, ROUND],
    "only_rested": [LOOP, (RECONCILER, "PositionReconciler.only_rested")],
}
ANSWERS = {
    "i_qty == b_qty": "내린다: 같다",
    "await self._is_self_submitted_fill": "남긴다: 열린 자기 주문으로 설명된다",
    "delayed": "세운다: 첫 대사가 외부 매수를 미룬다",
    "doubt is not None": "세운다: 까닭으로 쉰다",
    "is_detect_only": "내린다: 미귀속 보유. 줄이는 보정의 예외는 세운다",
    "dry_run": "남긴다: 보기만 한다",
}
"대사의 반복을 넘기는 갈래의 조건과, 그때 표지의 답."


def called(sources: _Sources, name: str) -> list[_Site]:
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rpartition(".")[2] == name
    )


def holders(sources: _Sources) -> set[_Site]:
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute)
        and node.attr == "_rested"
        and not site[1].endswith("__init__")
    }


def test_the_marks_are_written_by_the_reconcile_and_read_by_the_doubts() -> None:
    sources = _sources()
    assert holders(sources) == HOLDS
    assert {name: called(sources, name) for name in CALLS} == {
        name: sorted(sites) for name, sites in CALLS.items()
    }


def body(sources: _Sources) -> list[ast.stmt]:
    [found] = [
        node.body
        for site, node in _nodes({RECONCILER: sources[RECONCILER]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "reconcile"
    ]
    return found


def loop(sources: _Sources) -> ast.For:
    [found] = [s for s in body(sources) if isinstance(s, ast.For)]
    return found


def between(sources: _Sources) -> list[str]:
    """까닭을 묻는 문장의 뒤에서 표지를 세우는 문장까지, 기다리는 문장."""
    lines = loop(sources).body
    [asked] = [i for i, s in enumerate(lines) if "fill_doubt" in ast.unparse(s)]
    [set_] = [
        i
        for i, s in enumerate(lines)
        if isinstance(s, ast.If)
        and ast.unparse(s.orelse[0] if s.orelse else s).endswith(
            "rest(account_id, bot_id, symbol, reason)"
        )
    ]
    assert asked < set_
    return [
        ast.unparse(s)
        for s in lines[asked + 1 : set_ + 1]
        if any(isinstance(node, ast.Await) for node in ast.walk(s))
    ]


def refused(sources: _Sources) -> str:
    """막힌 쓰기의 바로 뒤에 하는 일."""
    last = loop(sources).body[-1]
    assert isinstance(last, ast.If) and ast.unparse(last.test) == "correction"
    before = loop(sources).body[-2]
    assert ast.unparse(before).startswith("correction = await")
    return ast.unparse(last.orelse[0])


def test_the_mark_is_set_with_no_wait_after_the_reason_is_known() -> None:
    assert between(_sources()) == []
    known = "known(account_id, symbol) or reason"
    assert refused(_sources()) == f"rest(account_id, bot_id, symbol, {known})"
    line = "            delayed = is_external_buy and skip_external_buy\n"
    late = _changed(RECONCILER, line, line + "            await self._told()\n")
    assert between(late) != []


def ended(sources: _Sources) -> list[int]:
    """내리는 문장이 함수의 몸에서 반복의 바로 뒤에 있는 자리."""
    lines = body(sources)
    at = lines.index(next(s for s in lines if isinstance(s, ast.For)))
    return [i - at for i, s in enumerate(lines) if "rejudged(" in ast.unparse(s)]


def test_the_marks_are_cleared_once_at_the_end_of_the_round() -> None:
    assert ended(_sources()) == [1]
    assert not [s for s in ast.walk(loop(_sources())) if isinstance(s, ast.Try)]


def skips(sources: _Sources) -> list[str]:
    """반복을 넘기는 갈래의 조건. 부르는 것이면 그 함수까지다."""
    return [
        ast.unparse(node.test).split("(")[0]
        for node in ast.walk(loop(sources))
        if isinstance(node, ast.If)
        and any(isinstance(statement, ast.Continue) for statement in node.body)
    ]


def test_every_branch_that_goes_on_has_an_answer() -> None:
    found = skips(_sources())
    assert set(found) == set(ANSWERS)
    assert len(found) == len(ANSWERS) + 1, "자기 주문의 갈래는 매도와 매수 둘이다"
    line = "            if delayed:\n"
    extra = "            if b_avg < 0:\n                continue\n"
    assert set(skips(_changed(RECONCILER, line, extra + line))) != set(ANSWERS)
