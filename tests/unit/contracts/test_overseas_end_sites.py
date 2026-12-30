"""「취소로 끝났다」의 정의가 기대는 자리를 소스에서 잠근다 (#3965).

- 정의는 함수 하나이고 시계도 기다림도 바깥의 모듈도 모른다.
- 그 함수를 부르는 자리는 해외 어댑터의 물음 하나이고, 그 물음을 부르는 제품의 자리는
  게이트웨이의 취소의 확인 하나다.
- 두 칸을 읽는 것은 행을 읽는 함수이고, 견주는 것은 정의뿐이다.
- 주문번호를 견주는 자리는 앞의 0을 떼는 함수를 지난다.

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

END, ADAPTER = "broker/kis_overseas_end.py", "broker/kis_overseas.py"
ASK = (ADAPTER, "KISOverseasAdapter.cancel_ends")
CONFIRM = ("gateway/cancel_confirm.py", "CancelConfirm._query")
IMPORTS = {
    "__future__",
    "collections.abc",
    "datetime",
    "ante.broker.kis_response",
    "ante.core.fill_report",
}
FROM_DATETIME = {"date"}
CLOCKS = {"now", "today", "utcnow", "monotonic", "time"}


def impurities(source: str) -> list[str]:
    """순수하지 않은 것: 목록 밖의 가져오기, 시계, 기다림, 모듈의 상태."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = {alias.name for alias in node.names}
            if node.module not in IMPORTS:
                found.append(str(node.module))
            elif node.module == "datetime" and not names <= FROM_DATETIME:
                found.append("datetime")
        elif isinstance(node, ast.Attribute) and node.attr in CLOCKS:
            found.append(node.attr)
        elif isinstance(
            node, ast.Await | ast.AsyncFunctionDef | ast.Global | ast.Nonlocal
        ):
            found.append(type(node).__name__)
    return found


def users(sources: _Sources, name: str) -> set[_Site]:
    """그 이름을 부르거나 값으로 쓰는 자리. 가져오기와 정의는 뺀다."""
    return {
        site
        for site, node in _nodes(sources)
        if (isinstance(node, ast.Name) and node.id == name)
        or (isinstance(node, ast.Attribute) and node.attr == name)
        or (isinstance(node, ast.Constant) and node.value == name)
    }


def definitions(sources: _Sources, name: str) -> list[_Site]:
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == name
    )


def raw_numbers(source: str) -> list[str]:
    """앞의 0을 떼지 않고 쓴 주문번호."""
    tree = ast.parse(source)
    keyed = {
        id(arg)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "order_number_key"
        for arg in node.args
    }
    return [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in ("order_id", "original_order_id")
        and id(node) not in keyed
    ]


def test_the_definition_is_one_pure_function() -> None:
    assert impurities(_sources()[END]) == []
    assert len(definitions(_sources(), "cancel_ended")) == 1
    assert raw_numbers(_sources()[END]) == []


def test_only_the_question_reads_the_definition() -> None:
    assert users(_sources(), "cancel_ended") == {ASK}


def test_only_the_confirm_asks() -> None:
    """묻기 앞에 나가 있는 취소가 없음을 보는 것은 ``test_cancel_confirm_sites`` 다."""
    assert users(_sources(), "cancel_ends") == {CONFIRM}


@pytest.mark.parametrize("cell", ["status", "reject_reason", "revises"])
def test_only_the_definition_reads_the_new_cells(cell: str) -> None:
    """어댑터와 정의의 파일에서 그 칸의 속성을 읽는 자리."""
    readers = {
        path
        for path in (ADAPTER, END)
        for node in ast.walk(ast.parse(_sources()[path]))
        if isinstance(node, ast.Attribute) and node.attr == cell
    }
    assert readers == {END}


@pytest.mark.parametrize(
    "line",
    [
        "from ante.core import clock",
        "import asyncio",
        "import aiosqlite",
        "import aiohttp",
        "from ante.trade.order_tracker import OrderTracker",
        "from ante.eventbus import EventBus",
        "from datetime import datetime",
        "TODAY = date.today()",
        "async def ask() -> None: ...",
    ],
)
def test_control_an_impure_line_is_seen(line: str) -> None:
    assert impurities(_sources()[END] + f"\n{line}\n") != []


def test_control_a_caller_and_a_raw_number_are_seen() -> None:
    line = "        self._let_go(rows, blocked)\n"
    poller = "broker/fill_scheduler.py"
    for name in ("cancel_ends", "cancel_ended"):
        for way in (f"self._broker.{name}(day)", f'getattr(self._broker, "{name}")'):
            changed = _changed(poller, line, line + f"        {way}\n")
            assert poller in {path for path, _ in users(changed, name)}
    source = _sources()[END] + "\n\ndef f(a, b):\n    return a.order_id == b.order_id\n"
    assert raw_numbers(source) == ["a.order_id", "b.order_id"]
