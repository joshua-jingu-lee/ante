"""체결의 반영이 온전한 통보만 받는다는 것이 기대는 자리를 소스에서 잠근다 (#3903).

- 반영을 부르는 자리는 둘이고 ``FillReport`` 를 넘긴다.
- 주문번호의 앞의 0을 떼는 코드는 하나다.
- 보류를 걸고 푸는 자리는 닫힌 목록이고, 걸고 푼 뒤에 반영하고, 그 뒤에 만료한다.
- 등록된 어댑터와 해외 어댑터의 이력의 행은 필수의 칸을 모두 싣는다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.registry import BROKER_REGISTRY
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)
from tests.unit.contracts.test_stop_limit_watch_sites import history_rows

POLLER, TRACKER = "broker/fill_scheduler.py", "trade/order_tracker.py"
TAKE = (POLLER, "FillReconcileScheduler._take")
FALLBACK = (POLLER, "FillReconcileScheduler._apply_position_fallback")
HOLD = (POLLER, "FillReconcileScheduler._hold")
LET_GO = (POLLER, "FillReconcileScheduler._let_go")
REQUIRED = {
    "order_id",
    "symbol",
    "side",
    "quantity",
    "filled_quantity",
    "price",
    "timestamp",
}
INNER = {"unread", "order_price"}


def calls(sources: _Sources, name: str) -> list[tuple[_Site, ast.Call]]:
    return [
        (site, node)
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == name
    ]


def sites(sources: _Sources, name: str) -> list[_Site]:
    return sorted(site for site, _ in calls(sources, name))


def in_order(sources: _Sources, site: _Site, *names: str) -> bool:
    """그 함수 안의 첫 호출들이 그 차례인지."""
    lines = [
        min(node.lineno for where, node in calls(sources, name) if where == site)
        for name in names
    ]
    return lines == sorted(lines)


def strippers(sources: _Sources) -> list[_Site]:
    """앞의 0을 떼는 자리."""
    return [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("lstrip", "strip")
        and any(isinstance(a, ast.Constant) and "0" in str(a.value) for a in node.args)
    ]


def test_only_a_report_reaches_the_applier() -> None:
    found = calls(_sources(), "apply_cumulative")
    assert sorted(site for site, _ in found) == [FALLBACK, TAKE]
    assert all(
        {k.arg for k in n.keywords} == {"account_id", "report"} for _, n in found
    )
    made = [("broker/fill_rows.py", "read_fill"), FALLBACK]
    assert sites(_sources(), "FillReport") == made


def test_one_function_strips_the_zeros() -> None:
    assert strippers(_sources()) == [("core/fill_report.py", "order_number_key")]


def test_holds_are_made_and_let_go_in_a_closed_list() -> None:
    assert sites(_sources(), "hold_fill") == [HOLD]
    assert sites(_sources(), "_hold") == [FALLBACK, TAKE, TAKE]
    assert sites(_sources(), "release_fill") == [LET_GO]
    assert sites(_sources(), "_let_go") == [TAKE]
    assert sites(_sources(), "close_held") == [
        ("bot/executor.py", "BotEffects._refund")
    ]


def test_the_rows_are_sorted_and_held_before_any_fill_and_the_expiry() -> None:
    assert in_order(_sources(), TAKE, "_sort", "_hold", "_let_go", "apply_cumulative")
    poll = (POLLER, "FillReconcileScheduler._poll")
    assert in_order(_sources(), poll, "_take", "expire_stale")
    asked = [node.lineno for _, node in calls(_sources(), "_ask_held_day")]
    [expired] = [
        n.lineno for site, n in calls(_sources(), "expire_stale") if site == poll
    ]
    assert min(asked) < expired < max(asked)


def test_every_adapter_gives_the_required_columns() -> None:
    paths = {
        f"broker/{Path(inspect.getfile(cls)).name}"
        for cls in (*BROKER_REGISTRY.values(), KISOverseasAdapter)
    }
    kis = {"broker/kis.py", "broker/kis_overseas.py"}
    for path in paths:
        rows = history_rows(_sources(), path)
        if path == "broker/kis_overseas.py":
            [made] = [
                node
                for site, node in _nodes(_sources())
                if site == (path, "_history_record") and isinstance(node, ast.Return)
            ]
            given = {
                node.value
                for node in ast.walk(made)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
            assert given >= {"price", "timestamp"} | INNER
            continue
        [row] = rows
        assert row >= (REQUIRED | INNER if path in kis else REQUIRED), path


def test_control_a_hold_after_the_fill_is_found() -> None:
    line = "        self._let_go(rows, found, whole, blocked)\n"
    later = "        return len(filled), filled, found.undated\n"
    moved = _changed(POLLER, line, "")
    moved[POLLER] = moved[POLLER].replace(later, line + later)
    assert not in_order(moved, TAKE, "_sort", "_hold", "_let_go", "apply_cumulative")


def test_control_a_second_stripper_is_found() -> None:
    extra = dict(_sources())
    extra["new.py"] = "def f(n):\n    return n.lstrip('0')\n"
    assert len(strippers(extra)) == 2
