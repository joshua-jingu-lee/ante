"""대사가 미룬 종목의 표지를 쓰고 읽는 자리를 잠근다 (#4000 S1, 스펙 trade/03-07).

- 표지를 세우고 내리는 자리는 대사뿐이고, 읽는 자리는 까닭의 읽기와 앞당김뿐이다.
- 까닭을 안 뒤와 막힌 쓰기의 뒤에 기다림 없이 세운다. 발행을 기다리는 사이에 까닭이
  풀리면 틈이 난다.
- ``--fix`` 의 답은 대사의 바로 뒤에 표지를 한 번 더 읽는다(#3945).
- 보유를 물어 대사를 부르는 자리는 둘이고, 둘 다 묻기 앞에 표지의 목록을 떠서 두 갈래에
  넘긴다. 물은 뒤에 뜨면 그 사이에 다른 회가 세운 표지를 낡은 보유로 내린다.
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
HANDED = (RECONCILER, "PositionReconciler.rests")
PERIODIC = ("bot/reconcile_scheduler.py", "ReconcileScheduler.run_once")
MANUAL = ("ipc/registry.py", "_handle_broker_reconcile")
OFFLINE = ("cli/commands/broker.py", "reconcile._run_reconcile")
READS = [
    ("bot/providers/live.py", "LivePortfolioView.get_positions"),
    ("trade/fill_applier.py", "FillApplier._apply_locked"),
    (TRACKER, "OrderTracker.mirror_rested"),
]
"잠정 보유를 읽는 자리(``test_provisional_sites.py``)."
HOLDS = {
    (TRACKER, f"OrderTracker.{name}")
    for name in ("rest", "rested", "rests", "rejudged")
}
CALLS: dict[str, list[_Site]] = {
    "rest": [ROUND, ROUND],
    "rests": [
        (TRACKER, "OrderTracker.doubts"),
        (TRACKER, "OrderTracker.open.mirror"),
        (TRACKER, "OrderTracker.asks"),
        HANDED,
        MANUAL,
    ],
    "asks": [(RECONCILER, "PositionReconciler.asks"), PERIODIC, MANUAL],
    "rejudged": [DETECT, ROUND],
    "rested": [ROUND, (TRACKER, "OrderTracker.rest"), *READS],
    "only_rested": [LOOP, (RECONCILER, "PositionReconciler.only_rested")],
}
ANSWERS = {
    "i_qty == b_qty": "내린다: 같다",
    "await self._is_self_submitted_fill": "남긴다: 열린 자기 주문으로 설명된다",
    "delayed": "세운다: 첫 대사가 외부 매수를 미룬다",
    "doubt is not None": "세운다: 까닭으로 쉰다",
    "is_detect_only": "내린다: 미귀속 보유. 줄이는 보정의 예외는 세운다",
    "dry_run": "남긴다: 보기만 한다. 멈춘 봇의 까닭은 위의 갈래가 세운다",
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


def asked(sources: _Sources, site: _Site) -> list[tuple[int, str]]:
    """그 자리에서 표지를 뜨고 보유를 묻고 대사를 부르는 차례와, 넘기는 표지."""
    names = (
        "asks",
        "rests",
        "get_account_positions",
        "reconcile",
        "detect_account_level",
    )
    found = []
    for where, node in _nodes({site[0]: sources[site[0]]}):
        if where != site or not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func).rpartition(".")[2]
        if name in names:
            given = [ast.unparse(k.value) for k in node.keywords if k.arg == "began"]
            found.append((node.lineno, " ".join([name, *given])))
    return sorted(found)


IN_ORDER = ["asks", "get_account_positions", "reconcile began"]
IN_ORDER += ["detect_account_level began"]


def test_the_marks_are_taken_before_the_holdings_are_asked() -> None:
    sources = _sources()
    assert called(sources, "get_account_positions") == sorted(
        [PERIODIC, MANUAL, OFFLINE]
    )
    for name in ("reconcile", "detect_account_level"):
        assert called(sources, name) == sorted([PERIODIC, MANUAL]), name
    answer = [*IN_ORDER[:3], "rests", IN_ORDER[3]]
    for site, order in ((PERIODIC, IN_ORDER), (MANUAL, answer)):
        assert [name for _, name in asked(sources, site)] == order
        kept = [
            ast.unparse(node)
            for where, node in _nodes({site[0]: sources[site[0]]})
            if where == site
            and isinstance(node, ast.Assign)
            and ast.unparse(node.targets[0]) == "began"
        ]
        assert len(kept) == 1 and kept[0].endswith("econciler.asks(account_id)")


def test_every_periodic_round_goes_through_the_one_place_that_asks() -> None:
    """주기와 앞당긴 회, 기동의 첫 회, 다시 띄운 뒤의 회가 한 함수이고, 수동의 두 꼴은
    한 처리기다. 표지의 목록만 읽는 자리는 묻는 것이 아니다."""
    rounds = [
        site
        for site, node in _nodes(_sources())
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("run_once")
        and site[0] in ("main.py", PERIODIC[0])
    ]
    scheduler = "ReconcileScheduler"
    assert sorted(rounds) == [
        (PERIODIC[0], f"{scheduler}._loop"),
        (PERIODIC[0], f"{scheduler}.start"),
        ("main.py", "_rest_restored"),
    ]


def test_control_marks_taken_after_the_holdings_are_found() -> None:
    take = "    began = svc.reconciler.asks(account_id)\n"
    ask = "    broker_positions = one_row_each(await broker.get_account_positions())\n"
    late = _changed(MANUAL[0], take + ask, ask + take)
    assert [name for _, name in asked(late, MANUAL)][:2] != IN_ORDER[:2]
    dropped = _changed(
        MANUAL[0], "account_id=account_id, began=began\n", "account_id=account_id\n"
    )
    assert [name for _, name in asked(dropped, MANUAL)][-1] != IN_ORDER[-1]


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
            "rest(account_id, bot_id, symbol, reason, held, began.nth)"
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
    return "; ".join(ast.unparse(s) for s in last.orelse[:2])


def test_the_mark_is_set_with_no_wait_after_the_reason_is_known() -> None:
    assert between(_sources()) == []
    known = "why = known(account_id, symbol) or reason"
    set_ = "rest(account_id, bot_id, symbol, why, held, began.nth)"
    assert refused(_sources()) == f"{known}; {set_}"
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
    assert len(found) == len(ANSWERS)
    line = "            if delayed:\n"
    extra = "            if b_avg < 0:\n                continue\n"
    assert set(skips(_changed(RECONCILER, line, extra + line))) != set(ANSWERS)
