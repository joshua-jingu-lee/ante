"""KIS 주문의 조회와 일별 체결의 출력의 속성 테스트 (#3576).

행의 원소와 필드의 값(타입·깊이·유무)을 생성해 불변식을 본다. 같은 불변식의 고정
변형 표는 ``tests/unit/test_kis_order_query_table.py``에 있다. 세션은 모두 가짜다.

- 세 조회는 성공이거나 ``json.JSONDecodeError``로 끝난다(주문의 상태는 찾지 못한
  주문의 ``OrderNotFoundError``도). 요청은 쪽 수와 같고 차단기의 실패는 0이다.
- 응답에 심은 표식은 ``str(예외)``와 경고 로그에 없다.
- 맞는 꼴로만 만든 행의 결과는 고치기 전의 식(``float()``·``str``)으로 계산한 값과
  같다 — 접기의 결과를 포함한다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from hypothesis import find, given
from hypothesis import strategies as st

from tests.unit import kis_order_query_matrix as matrix
from tests.unit import kis_output_matrix as output_matrix
from tests.unit.test_kis_order_query_table import (
    check_closed,
    fold_expected,
    order_expected,
    pages_of,
)

MARKER = matrix.MARKER
_FIELDS = sorted({*matrix.ORDER_FIELDS, *matrix.FILL_FIELDS})

_texts = st.sampled_from(
    [
        MARKER,
        f"x{MARKER}",
        "",
        "   ",
        "nan",
        "-Infinity",
        "1e400",
        "12",
        " 12 ",
        "1e3",
        "１２",
        "1_000",
        "0",
        "02",
        "20",
        matrix.ORDER_ID,
        "20261210",
    ]
) | st.text(max_size=6)
_leaves = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**12), max_value=10**12)
    | st.just(10**400)
    | st.floats(allow_nan=False, allow_infinity=False)
    | _texts
)
_keys = st.sampled_from([*_FIELDS, MARKER]) | st.text(max_size=4)
_values = st.recursive(
    _leaves,
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(_keys, children, max_size=4)
    ),
    max_leaves=12,
)
_records = st.fixed_dictionaries({}, optional={f: _values for f in _FIELDS})
_elements = _records | _values


def _run(kind: str, pages: tuple[tuple[bytes, str], ...]) -> output_matrix.Run:
    return asyncio.run(
        output_matrix._with_warnings(lambda: matrix.run_query(kind, pages))
    )


@given(kind=st.sampled_from(matrix.KINDS), rows=st.lists(_elements, max_size=4))
def test_query_ends_in_success_or_the_parse_error(kind: str, rows: list[Any]) -> None:
    run = _run(kind, pages_of(kind, *rows))
    check_closed(kind, run, 1)


_numbers = st.integers(min_value=-(10**9), max_value=10**9) | st.floats(
    min_value=-1e12, max_value=1e12, allow_nan=False
)
_well_formed = (
    _numbers
    | _numbers.map(repr)
    | _numbers.map(lambda n: f"  {n!r} ")
    | st.integers(min_value=-999, max_value=999).map(lambda n: f"{n}e2")
)
_codes = st.sampled_from(["", "01", "02", "03", " 02", "10", "20", "30", "99"])
_ids = st.sampled_from([matrix.ORDER_ID, "0000000002", "0000000003"])


def _strings(fields: dict[str, Any]) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({}, optional=fields)


_order_rows = st.tuples(
    _strings({k: _well_formed for k in (*matrix.ORDER_AMOUNTS, *matrix.ORDER_PRICES)}),
    _strings(
        {
            "odno": _ids,
            "pdno": st.sampled_from(["000001", "Q500001", ""]),
            "sll_buy_dvsn_cd": _codes,
            "ord_stat_cd": _codes,
        }
    ),
).map(lambda pair: {**pair[0], **pair[1]})


@given(rows=st.lists(_order_rows, max_size=4))
def test_well_formed_order_rows_read_as_before(rows: list[dict[str, Any]]) -> None:
    pending = _run("pending", pages_of("pending", *rows))
    assert pending.exc is None
    assert repr(pending.value) == repr(
        [order_expected(r, with_prices=False) for r in rows]
    )
    status = _run("status", pages_of("status", *rows))
    match = [r for r in rows if r.get("odno") == matrix.ORDER_ID]
    if match:
        assert status.exc is None
        assert repr(status.value) == repr(order_expected(match[0], with_prices=True))
    else:
        assert type(status.exc).__name__ == "OrderNotFoundError"


_unread = st.sampled_from(["", None, "   ", f"x{MARKER}"]) | _values
_pending_rows = st.tuples(
    _order_rows, _strings({k: _unread for k in matrix.ORDER_PRICES})
).map(lambda pair: {**pair[0], **pair[1]})


@given(rows=st.lists(_pending_rows, max_size=4))
def test_pending_reads_no_price(rows: list[dict[str, Any]]) -> None:
    pending = _run("pending", pages_of("pending", *rows))
    assert pending.exc is None
    assert repr(pending.value) == repr(
        [order_expected(r, with_prices=False) for r in rows]
    )


_fill_numbers = _well_formed | st.sampled_from([None, ""])
_fill_rows = st.tuples(
    _strings({k: _fill_numbers for k in matrix.FILL_AMOUNTS}),
    _strings(
        {
            "odno": _ids | st.just(""),
            "ord_dt": st.sampled_from(["20261210", "20261209", ""]),
            "pdno": st.sampled_from(["000001", ""]),
            "sll_buy_dvsn_cd": _codes,
        }
    ),
).map(lambda pair: {**pair[0], **pair[1]})


@given(rows=st.lists(_fill_rows, max_size=5), split=st.integers(0, 5))
def test_well_formed_fill_rows_fold_as_before(
    rows: list[dict[str, Any]], split: int
) -> None:
    first, second = rows[:split], rows[split:]
    if first and second:
        head = {"rt_cd": "0", "output1": first, "ctx_area_fk100": "FK3576"}
        pages = (
            (json.dumps(head).encode(), "F"),
            (pages_of("history", *second)[0][0], "D"),
        )
    else:
        pages = pages_of("history", *rows)
    run = _run("history", pages)
    assert run.exc is None
    assert run.sends == len(pages)
    assert repr(run.value) == repr(fold_expected(rows))


_DETAILS = ("pdno", "sll_buy_dvsn_cd", "ord_qty")


@given(
    rows=st.lists(_fill_rows, min_size=1, max_size=4),
    pick=st.integers(0, 3),
    detail=_strings({k: _unread for k in _DETAILS}),
)
def test_an_unchosen_fill_row_reads_no_detail(
    rows: list[dict[str, Any]], pick: int, detail: dict[str, Any]
) -> None:
    base = rows[pick % len(rows)]
    chosen = {**base, "odno": base.get("odno") or matrix.ORDER_ID}
    chosen["tot_ccld_qty"] = "5"
    smaller = {**chosen, "tot_ccld_qty": "4", **detail}
    everything = [*rows, chosen, smaller]
    run = _run("history", pages_of("history", *everything))
    assert run.exc is None
    assert repr(run.value) == repr(fold_expected(everything))


def test_generator_reaches_a_fold_of_two_rows() -> None:
    found = find(
        st.lists(_fill_rows, max_size=5),
        lambda rows: (
            len({(r.get("odno"), r.get("ord_dt")) for r in rows if r.get("odno")})
            < len([r for r in rows if r.get("odno")])
        ),
    )
    assert len(found) >= 2


def test_generator_reaches_a_record_with_fields() -> None:
    found = find(
        st.lists(_elements, min_size=1, max_size=4),
        lambda rows: any(
            isinstance(r, dict) and "odno" in r and "tot_ccld_qty" in r for r in rows
        ),
    )
    assert found
