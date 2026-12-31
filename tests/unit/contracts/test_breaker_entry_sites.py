"""열린 차단기를 지나가는 표지와, 주문의 길이 실패한 때를 적는 자리를 잠근다 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 표의 「지나가는 요청」과 「때를 적는
것」의 짝이다. 뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

KIS, OVERSEAS = "broker/kis.py", "broker/kis_overseas.py"
BREAKER = "broker/circuit_breaker.py"
MARK = "past_queries"
REQUEST = (KIS, "KISBaseAdapter._request_with_cont")
SUCCESS = (KIS, "KISBaseAdapter._count_success")
COUNTED = (KIS, "KISBaseAdapter._count_failure")
LOST = (KIS, "KISBaseAdapter._record_lost")
CHECK = (KIS, "KISBaseAdapter._check_breaker")
FAILED_AT = "_order_failed_at"
PASSING = {
    ((KIS, "KISDomesticAdapter.place_order"), "side == 'sell'"): 1,
    ((OVERSEAS, "KISOverseasAdapter.place_order"), "order is SELL"): 1,
    ((OVERSEAS, "KISOverseasAdapter.cancel_order"), "True"): 1,
    ((KIS, "KISDomesticAdapter.cancel_order"), "True"): 1,
    ((KIS, "KISDomesticAdapter._cancel_once"), "True"): 1,
}
"표지를 세우는 자리와 그 값. 매수와 정정과 조회에는 없다."


def passing_sites(sources: _Sources) -> Counter[tuple[_Site, str]]:
    """표지를 세울 수 있는 자리와 그 값의 글.

    키워드, 속성의 대입, 이름의 문자열, 이름 없이 넘기는 인자와 펼친 인자를 센다.
    """
    found: Counter[tuple[_Site, str]] = Counter()
    for site, node in _nodes(sources):
        if isinstance(node, ast.keyword) and node.arg == MARK:
            found[site, ast.unparse(node.value)] += 1
        elif isinstance(node, ast.Attribute) and node.attr == MARK:
            if isinstance(node.ctx, ast.Store):
                found[site, "대입"] += 1
        elif isinstance(node, ast.Constant) and node.value == MARK:
            found[site, "이름"] += 1
        elif isinstance(node, ast.Call) and "_StopLimitCall" in ast.unparse(node.func):
            spread = any(isinstance(a, ast.Starred) for a in node.args)
            if (
                len(node.args) > 1
                or spread
                or any(k.arg is None for k in node.keywords)
            ):
                found[site, "이름 없는 인자"] += 1
    return found


def attribute_sites(sources: _Sources, name: str) -> Counter[_Site]:
    """그 이름의 속성을 읽거나 쓰는 자리."""
    return Counter(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr == name
    )


def test_only_the_sells_and_cancels_carry_the_mark() -> None:
    assert passing_sites(_sources()) == PASSING


def test_the_mark_is_read_in_one_place() -> None:
    assert attribute_sites(_sources(), MARK) == {CHECK: 1}
    assert attribute_sites(_sources(), "opened_by_queries") == {CHECK: 1}


def test_the_failures_of_the_orders_are_written_in_one_function() -> None:
    """적는 함수와 지우는 함수는 하나씩이고, 부르는 자리는 요청의 길뿐이다.

    답을 받지 못한 실패는 보내기 전과 보낸 뒤의 두 자리, 센다고 한 실패는 한 자리다.
    """
    sources = _sources()
    assert attribute_sites(sources, "record_order_failure") == {COUNTED: 1, LOST: 1}
    assert attribute_sites(sources, "forget_order_failure") == {SUCCESS: 1}
    assert attribute_sites(sources, "_record_lost") == {REQUEST: 2}
    assert attribute_sites(sources, "_count_success") == {REQUEST: 1}
    assert attribute_sites(sources, FAILED_AT) == {
        (BREAKER, f"CircuitBreaker.{name}"): 1
        for name in (
            "__init__",
            "opened_by_queries",
            "record_order_failure",
            "forget_order_failure",
        )
    }


# ── 대조군 ──


@pytest.mark.parametrize(
    ("path", "old", "new", "check"),
    [
        (
            KIS,
            'past_queries=side == "sell"',
            "past_queries=True",
            test_only_the_sells_and_cancels_carry_the_mark,
        ),
        (
            KIS,
            "_StopLimitCall(no_resend=True)",
            "_StopLimitCall(no_resend=True, past_queries=True)",
            test_only_the_sells_and_cancels_carry_the_mark,
        ),
        (
            KIS,
            "_StopLimitCall(no_resend=True)",
            "_StopLimitCall(lambda _: False, 0, False, True, False, True)",
            test_only_the_sells_and_cancels_carry_the_mark,
        ),
        (
            KIS,
            "        passed = self._check_breaker(call)\n",
            "        call.past_queries = True\n"
            "        passed = self._check_breaker(call)\n",
            test_only_the_sells_and_cancels_carry_the_mark,
        ),
        (
            KIS,
            "                self._record_lost(passed, call.in_doubt)\n",
            "",
            test_the_failures_of_the_orders_are_written_in_one_function,
        ),
        (
            BREAKER,
            "        self._failure_count = 0\n\n    def record_failure",
            "        self._failure_count = 0\n        self._order_failed_at = None\n\n"
            "    def record_failure",
            test_the_failures_of_the_orders_are_written_in_one_function,
        ),
    ],
    ids=["buys", "modifies", "positional", "assigned", "unwritten", "cleared"],
)
def test_a_changed_source_is_found(
    monkeypatch: pytest.MonkeyPatch, path: str, old: str, new: str, check: object
) -> None:
    changed = _changed(path, old, new)
    monkeypatch.setitem(globals(), "_sources", lambda: changed)
    assert callable(check)
    with pytest.raises(AssertionError):
        check()
