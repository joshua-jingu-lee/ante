"""증권사를 거친 체결의 수수료가 한 자리에서 나와 거래와 이벤트에 함께 든다 (#3962, V7).

- 반영을 만드는 제품의 자리는 하나이고 계좌의 요율의 함수를 받는다.
- 수수료는 그 거래에 적힌 수량과 단가로 한 번 셈하고, 거래의 행과 발행 대기의 글과 바로
  발행하는 이벤트가 그 값을 싣는다.
- 요율은 트랜잭션의 밖에서 한 번 읽는다.

뒤쪽 대조군은 실제 소스를 한 곳 바꾼 사본에서 검사가 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _named,
    _nodes,
    _Sources,
    _sources,
)

APPLIER, MAIN = "trade/fill_applier.py", "main.py"
AMOUNT = "delta * result.price"
FEE = "fees.calculate(record.side, amount) if fees else 0.0"
WAITING = "{'commission': commission} if commission else {}"
MADE = {(MAIN, "partial(_account_fees, s.account_service)")}
CARRIED = {
    "amount": [AMOUNT],
    "commission": [FEE],
    "payload": [WAITING],
    "TradeRecord": ["commission"],
    "_publish_filled": ["commission"],
    "OrderFilledEvent": ["commission"],
}


def _makers(sources: _Sources) -> set[tuple[str, str]]:
    """``FillApplier`` 를 만드는 자리와 거기에 준 요율의 함수."""
    return {
        (
            path,
            next((ast.unparse(k.value) for k in node.keywords if k.arg == "fees"), ""),
        )
        for (path, _), node in _nodes(sources)
        if isinstance(node, ast.Call) and _named(node.func) == "FillApplier"
    }


def _method(sources: _Sources, name: str) -> ast.AsyncFunctionDef:
    [found] = [
        node
        for _, node in _nodes({APPLIER: sources[APPLIER]})
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    ]
    return found


def _carried(sources: _Sources) -> dict[str, list[str]]:
    """수수료를 정하는 자리와 싣는 자리마다의 식."""
    found: dict[str, list[str]] = {}
    apply, publish = (
        _method(sources, name) for name in ("_apply_locked", "_publish_filled")
    )
    for node in ast.walk(apply):
        if isinstance(node, ast.Assign | ast.AugAssign):
            target = node.target if isinstance(node, ast.AugAssign) else node.targets[0]
            name = ast.unparse(target)
            fresh = isinstance(node, ast.Assign) and name == "payload"
            if name in CARRIED and not fresh:
                found.setdefault(name, []).append(ast.unparse(node.value))
        if isinstance(node, ast.Call) and _named(node.func) == "_publish_filled":
            found["_publish_filled"] = [ast.unparse(node.args[1])]
    for scope, name in ((apply, "TradeRecord"), (publish, "OrderFilledEvent")):
        [call] = [
            node
            for node in ast.walk(scope)
            if isinstance(node, ast.Call) and _named(node.func) == name
        ]
        found[name] = [
            ast.unparse(k.value) for k in call.keywords if k.arg == "commission"
        ]
    assert publish.args.args[2].arg == "commission"
    return found


def _reads_inside(sources: _Sources) -> tuple[int, int]:
    """요율을 읽는 횟수와, 그 가운데 ``async with`` 안의 것."""

    def reads(node: ast.AST) -> int:
        return sum(
            isinstance(n, ast.Call) and _named(n.func) == "_read_fees"
            for n in ast.walk(node)
        )

    apply = _method(sources, "_apply_locked")
    blocks = [n for n in ast.walk(apply) if isinstance(n, ast.AsyncWith)]
    return reads(apply), sum(map(reads, blocks))


def test_the_product_gives_the_rates_of_the_account() -> None:
    assert _makers(_sources()) == MADE


def test_the_trade_and_both_events_carry_one_fee() -> None:
    assert _carried(_sources()) == CARRIED


def test_the_rates_are_read_once_before_the_transaction() -> None:
    assert _reads_inside(_sources()) == (1, 0)


def test_control_an_applier_without_the_rates_is_found() -> None:
    line = "        fees=partial(_account_fees, s.account_service),\n"
    assert _makers(_changed(MAIN, line, "")) == {(MAIN, "")}


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("fees.calculate(record.side, amount)", "amount * 0.00015"),
        ("amount = delta * result.price", "amount = counted * average"),
        ("fees.calculate(record.side, amount)", "round(amount * 0.00015)"),
        ("                    commission=commission,\n", ""),
        ('{"commission": commission} if commission else {}', "{}"),
        ("record, commission, order_id,", "record, 0.0, order_id,"),
        (
            "                commission=commission,\n                order_type",
            "order_type",
        ),
    ],
    ids=["요율의 글자", "누적", "반올림", "행", "대기의 글", "바로 발행", "이벤트"],
)
def test_control_another_fee_is_found(old: str, new: str) -> None:
    assert _carried(_changed(APPLIER, old, new)) != CARRIED
