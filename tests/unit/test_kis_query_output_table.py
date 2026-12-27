"""KIS 조회(잔고·보유 종목·매수 가능·현재가)의 불변식을 변형의 표로 잠근다 (#3563).

같은 불변식의 속성 테스트는 ``tests/unit/property/test_kis_query_output.py``에 있다.
세션은 모두 가짜다.

- 네 조회는 성공이거나 ``json.JSONDecodeError``로 끝나고 요청은 한 번이다(보유 종목은
  쪽 수만큼).
- 응답에 심은 표식은 ``str(예외)``와 경고 로그에 없다.
- 맞는 꼴(유한한 수로 읽히는 문자열과 불리언이 아닌 수)로만 만든 응답의 결과는
  ``float()``로 계산한 값과 같다.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from ante.broker.exceptions import IncompleteListError
from tests.unit import kis_output_matrix as output_matrix
from tests.unit import kis_query_matrix as matrix

MARKER = matrix.MARKER
_CELLS = matrix.cells()


INCOMPLETE = frozenset(
    {"positions__pages__key_int_F", "positions__pages__key_list_F"}
    | {
        f"positions__output1__{slot}"
        for slot in ("absent", "null", "empty_str", "empty_object", "zero", "false")
    }
)
"끝까지 받지 못한 목록의 오류로 끝나야 하는 칸(#3933)과 행의 자리가 없는 칸(#3939)."


def _check_closed(run: output_matrix.Run, pages: int, name: str = "") -> None:
    assert 1 <= run.sends <= pages
    if name in INCOMPLETE:
        assert type(run.exc) is IncompleteListError, repr(run.exc)
        assert MARKER not in str(run.exc)
    elif run.exc is not None:
        assert type(run.exc) is json.JSONDecodeError, repr(run.exc)
        assert MARKER not in str(run.exc)
    assert not any(MARKER in line for line in run.extra.get("warnings", []))


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_query_ends_in_success_or_the_parse_error(cell: matrix.Cell) -> None:
    run = await output_matrix._with_warnings(
        lambda: matrix.run_query(cell.kind, cell.pages)
    )
    _check_closed(run, len(cell.pages), cell.name)
    assert run.extra["breaker"] == 0


def test_the_unfinished_cells_are_in_the_table() -> None:
    assert INCOMPLETE <= {cell.name for cell in _CELLS}


def _body(**fields: Any) -> tuple[tuple[bytes, str], ...]:
    body = {"rt_cd": "0", **fields}
    return ((json.dumps(body, ensure_ascii=False).encode(), ""),)


_WELL_FORMED = ["12345", " 7 ", "1e3", "-12.5", "１２", "1_000", 42, 1234.5, "0"]


@pytest.mark.parametrize("value", _WELL_FORMED, ids=[repr(v) for v in _WELL_FORMED])
async def test_well_formed_values_read_as_float(value: Any) -> None:
    expected = float(value)
    summary = {k: value for k in matrix.SUMMARY_AMOUNTS} | {matrix.CASH_D2: value}
    balance = await matrix.run_query("balance", _body(output2=[summary]))
    assert balance.exc is None
    assert balance.value == {
        "cash": expected,
        "cash_d2": expected,
        "total_assets": expected,
        "purchase_amount": expected,
        "eval_amount": expected,
        "total_profit_loss": expected,
        "substitute_amount": expected,
    }
    row = {k: value for k in (*matrix.HOLDING_AMOUNTS, "hldg_qty")}
    positions = await matrix.run_query(
        "positions", _body(output1=[{**row, "pdno": "000001", "prdt_name": "가짜"}])
    )
    assert positions.exc is None
    assert positions.value == (
        []
        if expected <= 0
        else [
            {
                "symbol": "000001",
                "name": "가짜",
                "quantity": expected,
                "avg_price": expected,
                "current_price": expected,
                "eval_amount": expected,
                "profit_loss": expected,
                "profit_loss_rate": expected,
            }
        ]
    )
    buyable = await matrix.run_query(
        "buyable", _body(output={k: value for k in matrix.BUYABLE_FIELDS})
    )
    assert buyable.exc is None
    assert set(buyable.value.values()) == {expected}
    price = await matrix.run_query("price", _body(output={"stck_prpr": value}))
    assert price.exc is None and price.value == expected


_MARKED_OUTPUTS: list[tuple[str, Any]] = [
    ("summary_text", {"output2": [{"dnca_tot_amt": f"x{MARKER}"}]}),
    ("summary_list", {"output2": [{"tot_evlu_amt": [MARKER]}]}),
    ("summary_place", {"output2": {MARKER: MARKER}}),
    ("summary_first", {"output2": [MARKER]}),
    ("row_text", {"output1": [{"hldg_qty": f"x{MARKER}", "pdno": MARKER}]}),
    ("row_pdno", {"output1": [{"hldg_qty": "1", "pdno": {"k": MARKER}}]}),
    ("row_amount", {"output1": [{"hldg_qty": "1", "pdno": "1", "prpr": MARKER}]}),
    ("rows_place", {"output1": MARKER}),
    ("rows_item", {"output1": [MARKER]}),
    ("buyable_place", {"output": [MARKER]}),
    ("buyable_object", {"output": {"max_buy_amt": {"k": MARKER}}}),
    ("price_text", {"output": {"stck_prpr": f"x{MARKER}"}}),
    ("price_place", {"output": MARKER}),
]


@pytest.mark.parametrize(
    ("case", "fields"), _MARKED_OUTPUTS, ids=[c[0] for c in _MARKED_OUTPUTS]
)
@pytest.mark.parametrize("kind", matrix.KINDS)
async def test_marker_is_not_echoed(
    case: str, fields: dict[str, Any], kind: str
) -> None:
    pages = _body(**fields)
    run = await output_matrix._with_warnings(lambda: matrix.run_query(kind, pages))
    if kind == "positions" and "output1" not in fields:
        assert type(run.exc) is IncompleteListError
        assert MARKER not in str(run.exc)
        return
    _check_closed(run, 1)


async def test_zero_quantity_row_reads_no_other_field() -> None:
    bad = {"hldg_qty": "0", "pdno": [MARKER], "prpr": [MARKER], "evlu_amt": True}
    run = await matrix.run_query("positions", _body(output1=[bad]))
    assert run.exc is None and run.value == []


async def test_the_key_is_judged_only_when_a_next_page_follows() -> None:
    last = await output_matrix.run_pages(
        output_matrix._spec_pages((("rows", "D", "int", "deep"),))
    )
    assert last.exc is None
    rows_first = await output_matrix.run_pages(
        output_matrix._spec_pages((("string", "F", "int", "int"),))
    )
    assert type(rows_first.exc) is json.JSONDecodeError
    assert rows_first.sends == 1
