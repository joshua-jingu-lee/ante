"""KIS 조회(잔고·보유 종목·매수 가능·현재가)의 출력의 속성 테스트 (#3563).

출력의 자리와 필드의 값(타입·깊이·유무)을 생성해 불변식을 본다. 같은 불변식의 고정
변형 표는 ``tests/unit/test_kis_query_output_table.py``에 있다. 세션은 모두 가짜다.

- 네 조회는 성공이거나 ``json.JSONDecodeError``로 끝나고, 요청은 쪽 수 이하다.
- 응답에 심은 표식은 ``str(예외)``와 경고 로그에 없다.
- 맞는 꼴(유한한 수로 읽히는 문자열과 불리언이 아닌 수)로만 만든 응답의 결과는
  ``float()``로 계산한 값과 같다.
- 잔고의 합계의 자리가 첫 원소가 객체인 배열이 아니면 해석 오류다(#3568).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from hypothesis import find, given
from hypothesis import strategies as st

from ante.broker.exceptions import IncompleteListError
from tests.unit import kis_output_matrix as output_matrix
from tests.unit import kis_query_matrix as matrix

MARKER = matrix.MARKER
_FIELDS = [
    *matrix.SUMMARY_AMOUNTS,
    matrix.CASH_D2,
    *matrix.HOLDING_AMOUNTS,
    "hldg_qty",
    "pdno",
    "prdt_name",
    *matrix.BUYABLE_FIELDS,
    "stck_prpr",
]
_PLACES = ("output", "output1", "output2", "ctx_area_fk100", "ctx_area_nk100")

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
        "-1",
        "000001",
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
_records = st.fixed_dictionaries(
    {}, optional={field: _values for field in _FIELDS}
) | st.dictionaries(_keys, _values, max_size=4)
_places = _values | _records | st.lists(_records, min_size=1, max_size=3)
_bodies = st.fixed_dictionaries({}, optional={place: _places for place in _PLACES})


def _encode(body: dict[str, Any]) -> bytes:
    return json.dumps({"rt_cd": "0", **body}, ensure_ascii=False).encode()


def _run(kind: str, pages: tuple[tuple[bytes, str], ...]) -> output_matrix.Run:
    return asyncio.run(
        output_matrix._with_warnings(lambda: matrix.run_query(kind, pages))
    )


_pages = st.lists(
    st.tuples(_bodies.map(_encode), st.sampled_from(["D", "F", "M", ""])),
    min_size=1,
    max_size=3,
).map(tuple)


def _unsaid(body: dict[str, Any], tr_cont: str) -> bool:
    """행이 읽히는 쪽이 온전하다고 밝히지 않았는지(최대 건수는 넘지 않는다)."""
    rows = body.get("output1")
    if tr_cont in ("F", "M"):
        return not rows
    back = body.get("ctx_area_nk100")
    if not tr_cont and (back.strip() if isinstance(back, str) else back):
        return True
    return not isinstance(rows, list)


def _rows_read(pages: tuple[tuple[bytes, str], ...]) -> bool:
    """받은 쪽의 행이 모두 읽히는지. 표시만 끝 쪽으로 바꾼 한 쪽씩의 결과로 본다."""
    runs = [_run("positions", ((body, "D"),)) for body, _ in pages]
    return not any(type(run.exc) is json.JSONDecodeError for run in runs)


@given(kind=st.sampled_from(matrix.KINDS), pages=_pages)
def test_query_ends_in_success_or_the_parse_error(
    kind: str, pages: tuple[tuple[bytes, str], ...]
) -> None:
    run = _run(kind, pages)
    limit = output_matrix.MAX_PAGES if kind == "positions" else 1
    assert 1 <= run.sends <= limit
    last, tr_cont = pages[min(run.sends, len(pages)) - 1]
    seen = [(json.loads(body), mark) for body, mark in pages[: run.sends]]
    stuck = kind == "positions" and (
        tr_cont in ("F", "M") or any(_unsaid(*page) for page in seen)
    )
    if stuck and isinstance(json.loads(last).get("output1") or [], list):
        assert type(run.exc) in {IncompleteListError, json.JSONDecodeError}
        assert (type(run.exc) is IncompleteListError) == _rows_read(pages[: run.sends])
    elif run.exc is not None:
        assert type(run.exc) is json.JSONDecodeError, repr(run.exc)
    assert MARKER not in str(run.exc)
    assert not any(MARKER in line for line in run.extra["warnings"])


_numbers = st.integers(min_value=-(10**9), max_value=10**9) | st.floats(
    min_value=-1e12, max_value=1e12, allow_nan=False
)
_well_formed = (
    _numbers
    | _numbers.map(repr)
    | _numbers.map(lambda n: f"  {n!r} ")
    | st.integers(min_value=-999, max_value=999).map(lambda n: f"{n}e2")
)


def _amounts(fields: tuple[str, ...]) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({}, optional={f: _well_formed for f in fields})


def _f(record: dict[str, Any], key: str) -> float:
    return float(record[key]) if key in record else 0.0


@given(summary=_amounts((*matrix.SUMMARY_AMOUNTS, matrix.CASH_D2)))
def test_well_formed_summary_reads_as_float(summary: dict[str, Any]) -> None:
    run = _run("balance", ((_encode({"output2": [summary]}), ""),))
    assert run.exc is None
    expected = {"cash": _f(summary, "dnca_tot_amt")}
    if matrix.CASH_D2 in summary:
        expected["cash_d2"] = float(summary[matrix.CASH_D2])
    expected |= {
        "total_assets": _f(summary, "tot_evlu_amt"),
        "purchase_amount": _f(summary, "pchs_amt_smtl_amt"),
        "eval_amount": _f(summary, "evlu_amt_smtl_amt"),
        "total_profit_loss": _f(summary, "evlu_pfls_smtl_amt"),
        "substitute_amount": _f(summary, "psbl_sbst_amt"),
    }
    assert run.value == expected


def _is_summary_place(place: Any) -> bool:
    return isinstance(place, list) and bool(place) and isinstance(place[0], dict)


@given(body=_bodies)
def test_summary_place_not_a_list_with_an_object_first_is_the_parse_error(
    body: dict[str, Any],
) -> None:
    run = _run("balance", ((_encode(body), ""),))
    if not _is_summary_place(body.get("output2")):
        assert type(run.exc) is json.JSONDecodeError, repr(run.exc)


_rows = st.lists(
    st.tuples(
        _amounts((*matrix.HOLDING_AMOUNTS, "hldg_qty")),
        st.sampled_from(["000001", "Q500001", " 1 "]),
    ).map(lambda pair: {**pair[0], "pdno": pair[1], "prdt_name": "가짜"}),
    max_size=4,
)


@given(rows=_rows)
def test_well_formed_rows_read_as_float(rows: list[dict[str, Any]]) -> None:
    run = _run("positions", ((_encode({"output1": rows}), ""),))
    assert run.exc is None
    assert run.value == [
        {
            "symbol": row["pdno"],
            "name": "가짜",
            "quantity": _f(row, "hldg_qty"),
            "avg_price": _f(row, "pchs_avg_pric"),
            "current_price": _f(row, "prpr"),
            "eval_amount": _f(row, "evlu_amt"),
            "profit_loss": _f(row, "evlu_pfls_amt"),
            "profit_loss_rate": _f(row, "evlu_erng_rt"),
        }
        for row in rows
        if _f(row, "hldg_qty") > 0
    ]


@given(output=_amounts(matrix.BUYABLE_FIELDS))
def test_well_formed_buyable_reads_as_float(output: dict[str, Any]) -> None:
    run = _run("buyable", ((_encode({"output": output}), ""),))
    assert run.exc is None
    source = "nrcvb_buy_amt" if "nrcvb_buy_amt" in output else "ord_psbl_cash"
    assert run.value == {
        "order_buyable_amount": _f(output, source),
        "max_buyable_amount": _f(output, "max_buy_amt"),
        "order_cash": _f(output, "ord_psbl_cash"),
        "order_buyable_qty": _f(output, "nrcvb_buy_qty"),
        "max_buyable_qty": _f(output, "max_buy_qty"),
    }


@given(price=_well_formed)
def test_well_formed_price_reads_as_float(price: Any) -> None:
    run = _run("price", ((_encode({"output": {"stck_prpr": price}}), ""),))
    assert run.exc is None
    assert run.value == float(price)


def test_generator_reaches_a_well_formed_row() -> None:
    found = find(_rows, lambda rows: any(_f(r, "hldg_qty") > 0 for r in rows if r))
    assert any(_f(r, "hldg_qty") > 0 for r in found)


def test_generator_reaches_a_holding_with_fields() -> None:
    found = find(
        _bodies,
        lambda b: (
            isinstance(b.get("output1"), list)
            and any(
                isinstance(r, dict) and "hldg_qty" in r and "pdno" in r
                for r in b["output1"]
            )
        ),
    )
    assert isinstance(found["output1"], list)


def test_generator_reaches_a_summary_list() -> None:
    found = find(
        _bodies,
        lambda b: (
            isinstance(b.get("output2"), list)
            and any(isinstance(r, dict) and "dnca_tot_amt" in r for r in b["output2"])
        ),
    )
    assert isinstance(found["output2"], list)
