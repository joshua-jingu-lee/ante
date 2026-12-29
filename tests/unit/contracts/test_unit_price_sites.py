"""체결분의 단가가 한 자리에서 나와 거래와 이벤트에 함께 든다는 것을 잠근다 (#3989, V7).

- 추적의 평균(``avg_fill_price``)에 쓰는 문장은 닫힌 목록이다.
- 단가를 셈하는 함수는 하나이고 누적을 올리는 메서드만 부른다.
- 반영이 누적을 올린 뒤에 쓰는 가격은 그 결과의 칸뿐이다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast
import re

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _named,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

TRACKER, APPLIER = "trade/order_tracker.py", "trade/fill_applier.py"
RECORD = (TRACKER, "OrderTracker.record_fill")
APPLY = (APPLIER, "FillApplier._apply_locked")
WRITES = re.compile(r"\b(?:INSERT|UPDATE)\b[^;]*\bavg_fill_price\b", re.S)
SHOWN = {"TradeRecord", "_build_payload", "_publish_filled", "info"}
"거래, 발행 대기의 글, 직접 발행, 로그."


def _average_writers(sources: _Sources) -> set[_Site]:
    return {
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and WRITES.search(node.value)
        and not node.value.lstrip().startswith("CREATE")
    }


def _pricers(sources: _Sources) -> set[tuple[_Site, str]]:
    """단가를 셈하는 함수를 부르거나 단가를 실은 결과를 만드는 자리."""
    found = set()
    for site, node in _nodes(sources):
        if not isinstance(node, ast.Call):
            continue
        if _named(node.func) == "priced_fill":
            found.add((site, "priced_fill"))
        for given in node.keywords:
            if _named(node.func) == "RecordFillResult" and given.arg == "price":
                found.add((site, ast.unparse(given.value)))
    return found


def _shown_prices(sources: _Sources) -> list[tuple[str, str]]:
    """누적을 올린 뒤에 부르는 것마다 거기에 넘긴 가격."""
    [apply] = [
        node
        for (path, _), node in _nodes({APPLIER: sources[APPLIER]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_apply_locked"
    ]
    calls = [node for node in ast.walk(apply) if isinstance(node, ast.Call)]
    [record] = [c for c in calls if _named(c.func) == "record_fill"]
    after = sorted(
        (c for c in calls if c.lineno > record.lineno), key=lambda c: c.lineno
    )
    found = []
    for call in after:
        name = _named(call.func)
        values = [*call.args, *(k.value for k in call.keywords)]
        if name in SHOWN:
            found += [(name, t) for v in values if "price" in (t := ast.unparse(v))]
        elif any(ast.unparse(v) in ("price", "average") for v in values):
            assert call is record or call.lineno <= (record.end_lineno or 0), name
    return found


def test_the_average_is_written_in_a_closed_list() -> None:
    opened = (TRACKER, "OrderTracker.open.write")
    assert _average_writers(_sources()) == {opened, RECORD}


def test_the_unit_price_is_made_in_one_place() -> None:
    assert _pricers(_sources()) == {(RECORD, "priced_fill"), (RECORD, "unit")}


def test_the_trade_and_the_event_carry_the_price_of_the_result() -> None:
    assert _shown_prices(_sources()) == [
        ("TradeRecord", "result.price"),
        ("_build_payload", "result.price"),
        ("_publish_filled", "result.price"),
        ("info", "result.price"),
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "                    price=result.price,\n",
            "                    price=price,\n",
        ),
        (
            "                        delta,\n                        result.price,\n",
            "                        delta,\n                        price,\n",
        ),
        ("broker_order_id, delta, result.price\n", "broker_order_id, delta, price\n"),
    ],
)
def test_control_the_price_of_the_report_is_found(old: str, new: str) -> None:
    changed = _changed(APPLIER, old, new)
    assert _shown_prices(changed) != _shown_prices(_sources())


def test_control_another_writer_or_pricer_is_found() -> None:
    anchor = '        """그 번호의 보류를 푼다."""\n'
    writer = anchor + '        x = "UPDATE order_tracker SET avg_fill_price = 1"\n'
    pricer = anchor + "        priced_fill(1, 1, 1, 1, 1, PriceBasis.FILLED)\n"
    assert len(_average_writers(_changed(TRACKER, anchor, writer))) == 3
    assert len(_pricers(_changed(TRACKER, anchor, pricer))) == 3
