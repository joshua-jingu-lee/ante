"""체결의 폴이 증권사에 묻는 자리 전부와, 실패를 차단기에 적는 조건 (#3903).

차단기는 계좌의 모든 요청이 나눠 쓴다. 지난 날만 묻는 조회가 실패를 적으면 그 계좌의
매도와 매수가 막힌다. 동작은 ``test_held_day_breaker.py`` 가 본다.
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

POLLER = "broker/fill_scheduler.py"
OWNER = "FillReconcileScheduler"
ALWAYS = "실패를 적는다"

REQUESTS: dict[tuple[str, str], str] = {
    ("_poll", "self._ask"): "unrecorded(max(candidate_dates) < today)",
    ("_ask_held_day", "self._ask"): "uncounted(), unrecorded()",
    ("_ask", "self._broker.get_order_history"): "부르는 두 자리가 정한다",
    ("_apply_position_fallback", "self._broker.get_positions"): ALWAYS,
    ("_ask_numbers", "self._broker.ask_living_orders"): "어댑터가 적지 않는다(#3946)",
}
"묻는 자리와, 그 자리를 싼 문맥. 문맥이 없으면 왜 그런지다."
HISTORY_CALLERS = {
    (POLLER, f"{OWNER}._ask"),
    ("ipc/registry.py", "_handle_broker_order_history"),
    ("cli/commands/broker.py", "order_history._run_order_history"),
}


def requests(sources: _Sources) -> dict[tuple[str, str], str]:
    """폴러가 기다리는 증권사의 호출마다 가장 가까운 셈의 문맥."""
    contexts: dict[tuple[int, int], str] = {}
    for _, node in _nodes({POLLER: sources[POLLER]}):
        if isinstance(node, ast.With):
            text = ", ".join(ast.unparse(item.context_expr) for item in node.items)
            if "unrecorded(" in text or "uncounted(" in text:
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Await):
                        contexts[_place(inner)] = text
    found = {}
    for (_, owner), node in _nodes({POLLER: sources[POLLER]}):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            called = ast.unparse(node.value.func)
            told = called == "self._broker.tell_incomplete_list"
            if called == "self._ask" or (
                called.startswith("self._broker.") and not told
            ):
                name = owner.removeprefix(f"{OWNER}.")
                found[(name, called)] = contexts.get(_place(node), "")
    return found


def _place(node: ast.Await) -> tuple[int, int]:
    return node.lineno, node.col_offset


def callers(sources: _Sources, name: str) -> list[_Site]:
    return [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == name
    ]


def _expected() -> dict[tuple[str, str], str]:
    return {k: v if "unrecorded(" in v else "" for k, v in REQUESTS.items()}


def test_every_request_of_the_poll_is_listed() -> None:
    assert requests(_sources()) == _expected()
    assert set(callers(_sources(), "get_order_history")) == HISTORY_CALLERS


def test_the_failures_are_recorded_in_one_place() -> None:
    sources = _sources()
    assert callers(sources, "record_failure") == [
        ("broker/kis.py", "KISBaseAdapter._request_with_cont")
    ]
    assert callers(sources, "unrecorded") == [
        (POLLER, f"{OWNER}._poll"),
        (POLLER, f"{OWNER}._ask_held_day"),
    ]


def test_control_a_new_request_and_a_recorded_one_are_found() -> None:
    held = "            with uncounted(), unrecorded():\n"
    recorded = _changed(POLLER, held, "            with uncounted():\n")
    assert requests(recorded) != _expected()
    main = "            with unrecorded(max(candidate_dates) < today):\n"
    assert requests(_changed(POLLER, main, "            if True:\n")) != _expected()
    more = "        await self._broker.get_account_balance()\n"
    added = _changed(POLLER, "        started = clock.now(UTC)\n", more)
    assert requests(added) != _expected()
