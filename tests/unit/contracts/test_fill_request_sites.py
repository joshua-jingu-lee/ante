"""체결의 폴이 증권사에 묻는 자리 전부와, 실패를 차단기에 적는 조건 (#3903).

차단기는 계좌의 모든 요청이 나눠 쓴다. 보류된 주문만 묻는 조회가 실패를 적으면 그
계좌의 매도와 매수가 막힌다. 동작은 ``test_held_day_breaker.py`` 가 본다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

POLLER = "broker/fill_scheduler.py"
OWNER = "FillReconcileScheduler"
ALWAYS = "실패를 적는다. 붙인 주문만 묻는 폴이면 부르는 자리가 적지 않게 싼다"
EXCUSED = "unrecorded(excused, answers=extra)"

REQUESTS: dict[tuple[str, str], str] = {
    ("_poll", "self._ask"): EXCUSED,
    ("_ask_held_day", "self._ask"): "uncounted(), unrecorded(self._excused(asked))",
    ("_ask_unanswered_day", "self._ask"): "uncounted(), unrecorded(answers=extra)",
    ("_ask", "self._broker.get_order_history"): "부르는 세 자리가 정한다",
    ("_apply_position_fallback", "self._broker.get_positions"): ALWAYS,
    ("_ask_numbers", "self._broker.ask_living_orders"): "어댑터가 적지 않는다(#3946)",
}
"묻는 자리와, 그 자리를 싼 문맥. 문맥이 없으면 왜 그런지다."
NO_REQUEST = {
    ("__init__", "self._broker"),
    ("_expire", "self._broker"),
    ("_hold_unseen", "self._broker"),
    ("_let_go", "self._broker"),
    ("_saw", "self._broker"),
    ("catch_up_once", "self._broker.tell_incomplete_list"),
    ("_apply_position_fallback", "self._broker.backfills_from_holdings"),
}
"증권사에 묻지 않는 자리. 적는 것, 알림, 메우는지와 근거의 목록을 읽는 것이다."
HISTORY_CALLERS = {
    (POLLER, f"{OWNER}._ask"),
    ("ipc/registry.py", "_handle_broker_order_history"),
    ("cli/commands/broker.py", "order_history._run_order_history"),
}


def requests(sources: _Sources) -> dict[tuple[str, str], str]:
    """폴러가 어댑터를 만지는 자리와 ``_ask`` 를 부르는 자리마다 싼 문맥.

    부르는 꼴이 아니라 ``self._broker`` 가 나오는 것을 센다. 그래서 별명에 담거나
    다른 함수로 감싼 자리도 나온다.
    """
    contexts: dict[tuple[int, int], str] = {}
    for _, node in _nodes({POLLER: sources[POLLER]}):
        if isinstance(node, ast.With):
            text = ", ".join(ast.unparse(item.context_expr) for item in node.items)
            if "unrecorded(" in text or "uncounted(" in text:
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Attribute):
                        contexts[_place(inner)] = text
    found = {}
    for (_, owner), node in _nodes({POLLER: sources[POLLER]}):
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.Attribute):
                continue
            text = ast.unparse(child)
            if text == "self._broker" and isinstance(node, ast.Attribute):
                text = ast.unparse(node)
            elif text not in ("self._broker", "self._ask"):
                continue
            name = owner.removeprefix(f"{OWNER}.")
            found[(name, text)] = contexts.get(_place(child), "")
    return found


def _place(node: ast.Attribute) -> tuple[int, int]:
    return node.lineno, node.col_offset


def callers(sources: _Sources, name: str) -> list[_Site]:
    return [
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).rsplit(".", 1)[-1] == name
    ]


def _expected() -> dict[tuple[str, str], str]:
    listed = {k: v if "unrecorded(" in v else "" for k, v in REQUESTS.items()}
    return listed | dict.fromkeys(NO_REQUEST, "")


def test_every_request_of_the_poll_is_listed() -> None:
    assert requests(_sources()) == _expected()
    assert set(callers(_sources(), "get_order_history")) == HISTORY_CALLERS


def test_the_failures_are_recorded_in_one_place() -> None:
    sources = _sources()
    assert callers(sources, "record_failure") == [
        ("broker/kis.py", "KISBaseAdapter._count_failure")
    ]
    assert callers(sources, "_count_failure") == [
        ("broker/kis.py", "KISBaseAdapter._request_with_cont")
    ]
    assert callers(sources, "unrecorded") == [
        (POLLER, f"{OWNER}._ask_unanswered_day"),
        (POLLER, f"{OWNER}._poll"),
        (POLLER, f"{OWNER}._poll"),
        (POLLER, f"{OWNER}._ask_held_day"),
    ]


def test_the_excuse_is_judged_in_one_function() -> None:
    """두 조회가 같은 판정만 부르고, 판정은 까닭의 함수 하나로 답한다."""
    sources = _sources()
    assert callers(sources, "_excused") == [
        (POLLER, f"{OWNER}._poll"),
        (POLLER, f"{OWNER}._ask_held_day"),
    ]
    assert callers(sources, "excuse") == [(POLLER, f"{OWNER}._excused")]


@pytest.mark.parametrize(
    "more",
    [
        "await self._broker.get_account_balance()",
        "await asyncio.wait_for(self._broker.get_account_balance(), 5)",
        "broker = self._broker",
        "await asyncio.wait_for(self._ask('', '', zone), 5)",
    ],
)
def test_control_a_new_request_is_found(more: str) -> None:
    line = "        self._told_unknown &= {o.order_id for o in open_orders}\n"
    assert requests(_changed(POLLER, line, f"{line}        {more}\n")) != _expected()


def test_control_a_recorded_request_is_found() -> None:
    held = "            with uncounted(), unrecorded(self._excused(asked)):\n"
    recorded = _changed(POLLER, held, "            with uncounted():\n")
    assert requests(recorded) != _expected()
    main = f"        with {EXCUSED}:\n"
    assert requests(_changed(POLLER, main, "        if True:\n")) != _expected()
