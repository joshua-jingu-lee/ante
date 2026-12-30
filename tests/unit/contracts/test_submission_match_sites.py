"""짝의 함수가 순수하다는 것과 부르는 자리를 소스에서 잠근다 (#3945).

- 시계, 비동기, DB, 추적, 이벤트를 import하지 않는다. 자료형만의 import도 든다.
- 제품에서 부르는 자리는 닫힌 목록이다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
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
from tests.unit.contracts.test_stop_limit_watch_sites import history_rows

MATCH = "broker/submission_match.py"
IMPORTS = {
    "__future__",
    "ante.broker.fill_rows",
    "ante.core.fill_report",
    "collections.abc",
    "dataclasses",
    "enum",
    "math",
    "typing",
}
CALLERS: list[_Site] = [
    ("broker/unanswered_orders.py", ""),
    ("broker/unanswered_orders.py", "UnansweredOrders.settle"),
]


def imports(sources: _Sources) -> set[str]:
    found: set[str] = set()
    for _, node in _nodes({MATCH: sources[MATCH]}):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
    return found


def waits(sources: _Sources) -> int:
    kinds = ast.Await | ast.AsyncFunctionDef | ast.AsyncFor | ast.AsyncWith
    return sum(isinstance(n, kinds) for _, n in _nodes({MATCH: sources[MATCH]}))


def users(sources: _Sources) -> list[_Site]:
    """함수의 이름이 나오는 자리. import와 별명도 든다."""
    return [
        site
        for site, node in _nodes(sources)
        if "match_submissions" in (getattr(node, "id", ""), getattr(node, "attr", ""))
        or (isinstance(node, ast.alias) and node.name == "match_submissions")
    ]


def test_the_match_is_pure() -> None:
    assert imports(_sources()) == IMPORTS
    assert waits(_sources()) == 0


def test_the_product_asks_for_a_match_in_one_place() -> None:
    assert users(_sources()) == CALLERS


def test_a_history_row_does_not_say_its_order_type() -> None:
    """그래서 주문가가 없는 행이 시장가인지 가를 수 없다(스펙 18 §4.6)."""
    for path in ("broker/kis.py", "broker/mock.py"):
        [columns] = history_rows(_sources(), path)
        assert "order_price" in columns
        assert not {name for name in columns if "type" in name or "dvsn" in name}


@pytest.mark.parametrize(
    "line",
    [
        "from ante.core import clock\n",
        "import asyncio\n",
        "from ante.trade.order_tracker import OrderTracker\n",
        "from ante.eventbus.events import NotificationEvent\n",
        "import aiosqlite\n",
        "from datetime import datetime\n",
    ],
)
def test_control_another_import_is_found(line: str) -> None:
    old = "from enum import Enum, auto\n"
    assert imports(_changed(MATCH, old, old + line)) - IMPORTS


def test_control_a_caller_is_found() -> None:
    more = dict(_sources())
    more["new.py"] = (
        "from ante.broker.submission_match import match_submissions\n"
        "def f():\n    return match_submissions()\n"
    )
    assert users(more) == [*CALLERS, ("new.py", ""), ("new.py", "f")]
