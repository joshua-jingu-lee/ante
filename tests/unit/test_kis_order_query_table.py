"""KIS 주문의 조회와 일별 체결의 불변식을 변형의 표로 잠근다 (#3576).

같은 불변식의 속성 테스트는 ``tests/unit/property/test_kis_order_query.py``에 있다.
세션은 모두 가짜다.

- 세 조회는 성공이거나 ``json.JSONDecodeError``로 끝난다(주문의 상태는 찾지 못한
  주문의 ``OrderNotFoundError``도). 요청은 쪽 수와 같고 차단기의 실패는 0이다.
- 응답에 심은 표식은 ``str(예외)``와 경고 로그에 없다.
- 맞는 꼴로만 만든 응답의 결과는 고치기 전의 식(``float()``·``str``)으로 계산한 값과
  같다 — 접기의 결과를 포함한다.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from ante.broker.exceptions import OrderNotFoundError
from tests.unit import kis_order_query_matrix as matrix
from tests.unit import kis_output_matrix as output_matrix
from tests.unit import kis_query_matrix as values

MARKERS = (matrix.MARKER, values.MARKER)
_CELLS = matrix.cells()


def check_closed(kind: str, run: output_matrix.Run, pages: int) -> None:
    """성공이거나 허용된 오류, 요청은 쪽 수와 같고 표식은 되비추지 않는다."""
    assert run.sends == pages
    assert run.extra["breaker"] == 0
    if run.exc is not None:
        allowed: tuple[type[BaseException], ...] = (json.JSONDecodeError,)
        if kind == "status":
            allowed += (OrderNotFoundError,)
        assert type(run.exc) in allowed, repr(run.exc)
        assert not any(m in str(run.exc) for m in MARKERS)
    lines = run.extra.get("warnings", [])
    assert not any(m in line for line in lines for m in MARKERS)


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_query_ends_in_success_or_the_parse_error(cell: values.Cell) -> None:
    run = await output_matrix._with_warnings(
        lambda: matrix.run_query(cell.kind, cell.pages)
    )
    check_closed(cell.kind, run, len(cell.pages))


def pages_of(kind: str, *rows: Any) -> tuple[tuple[bytes, str], ...]:
    """행들을 실은 한 쪽짜리 응답."""
    key = "output1" if kind == "history" else "output"
    body = {"rt_cd": "0", key: list(rows)}
    return ((json.dumps(body, ensure_ascii=False).encode(), ""),)


def order_expected(row: dict[str, Any], with_prices: bool) -> dict[str, Any]:
    """고치기 전의 ``get_order_status``·``get_pending_orders``의 식."""
    mapping = {"10": "pending", "11": "confirmed", "20": "partial_filled"}
    mapping |= {"30": "filled", "40": "cancelled", "50": "rejected"}
    out = {
        "order_id": row.get("odno", ""),
        "symbol": row.get("pdno", ""),
        "side": "buy" if row.get("sll_buy_dvsn_cd") == "02" else "sell",
        "quantity": float(row.get("ord_qty", 0)),
        "filled_quantity": float(row.get("tot_ccld_qty", 0)),
        "remaining_quantity": float(row.get("rmn_qty", 0)),
        "status": mapping.get(row.get("ord_stat_cd", ""), "unknown"),
    }
    if with_prices:
        out["price"] = float(row.get("ord_unpr", 0)) or None
        out["avg_fill_price"] = float(row.get("avg_prvs", 0)) or None
    return out


def fold_expected(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """고치기 전의 ``_fold_order_history``의 식과, 원시 칸이 없는 네 칸(#3858)."""
    folded: dict[tuple[str, str], dict[str, Any]] = {}
    for item in rows:
        odno = str(item.get("odno", ""))
        ord_dt = str(item.get("ord_dt", ""))
        if not odno:
            continue
        cum_qty = float(item.get("tot_ccld_qty", 0) or 0)
        ccld_amt = float(item.get("tot_ccld_amt", 0) or 0)
        avg_prvs = float(item.get("avg_prvs", 0) or 0)
        ord_unpr = float(item.get("ord_unpr", 0) or 0)
        if cum_qty > 0 and ccld_amt > 0:
            price = ccld_amt / cum_qty
        elif avg_prvs > 0:
            price = avg_prvs
        else:
            price = ord_unpr
        key = (odno, ord_dt)
        existing = folded.get(key)
        if existing is None or cum_qty >= existing["filled_quantity"]:
            folded[key] = {
                "order_id": odno,
                "symbol": item.get("pdno", ""),
                "side": "buy" if item.get("sll_buy_dvsn_cd") == "02" else "sell",
                "quantity": float(item.get("ord_qty", 0) or 0),
                "filled_quantity": cum_qty,
                "price": price,
                "status": "filled" if cum_qty > 0 else "pending",
                "timestamp": ord_dt,
                "original_order_id": "",
                "stop_price": None,
                "rejected_quantity": None,
                "cancelled": None,
            }
    return list(folded.values())


_WELL_FORMED = ["12345", " 7 ", "1e3", "-12.5", "１２", "1_000", 42, 1234.5, "0", 0]


@pytest.mark.parametrize("value", _WELL_FORMED, ids=[repr(v) for v in _WELL_FORMED])
async def test_well_formed_values_read_as_before(value: Any) -> None:
    order = {**matrix.VALID_ORDER}
    order |= {k: value for k in (*matrix.ORDER_AMOUNTS, *matrix.ORDER_PRICES)}
    status = await matrix.run_query("status", pages_of("status", order))
    assert status.exc is None
    assert status.value == order_expected(order, with_prices=True)
    pending = await matrix.run_query("pending", pages_of("pending", order))
    assert pending.exc is None
    assert pending.value == [order_expected(order, with_prices=False)]
    fill = {**matrix.VALID_FILL, **{k: value for k in matrix.FILL_AMOUNTS}}
    history = await matrix.run_query("history", pages_of("history", fill))
    assert history.exc is None
    assert history.value == fold_expected([fill])


@pytest.mark.parametrize("blank", [None, ""], ids=["null", "empty"])
async def test_fill_blank_numbers_read_as_zero(blank: Any) -> None:
    fill = {**matrix.VALID_FILL, **{k: blank for k in matrix.FILL_AMOUNTS}}
    run = await matrix.run_query("history", pages_of("history", fill))
    assert run.exc is None
    assert run.value == fold_expected([fill])
    assert run.value[0]["filled_quantity"] == 0.0
    assert run.value[0]["status"] == "pending"


async def test_absent_fields_read_as_the_defaults() -> None:
    only_id = {"odno": matrix.ORDER_ID}
    status = await matrix.run_query("status", pages_of("status", only_id))
    assert status.exc is None
    assert status.value == order_expected(only_id, with_prices=True)
    pending = await matrix.run_query("pending", pages_of("pending", {}))
    assert pending.value == [order_expected({}, with_prices=False)]
    history = await matrix.run_query("history", pages_of("history", {"odno": "1"}))
    assert history.value == fold_expected([{"odno": "1"}])


async def test_true_quantity_is_not_read_as_one_share() -> None:
    fill = {**matrix.VALID_FILL, "tot_ccld_qty": True, "tot_ccld_amt": "50000"}
    run = await matrix.run_query("history", pages_of("history", fill))
    assert type(run.exc) is json.JSONDecodeError


@pytest.mark.parametrize("kind", matrix.KINDS)
@pytest.mark.parametrize("element", [None, "x", 5, ["x"]], ids=repr)
async def test_a_row_that_is_not_an_object_is_the_parse_error(
    kind: str, element: Any
) -> None:
    valid = matrix.VALID_FILL if kind == "history" else matrix.VALID_ORDER
    run = await matrix.run_query(kind, pages_of(kind, valid, element))
    assert type(run.exc) is json.JSONDecodeError


@pytest.mark.parametrize("odno", ["", None], ids=["empty", "absent"])
async def test_a_skipped_fill_row_reads_no_other_field(odno: Any) -> None:
    bad: dict[str, Any] = {k: [matrix.MARKER] for k in matrix.FILL_FIELDS}
    bad.pop("odno")
    if odno is not None:
        bad["odno"] = odno
    run = await matrix.run_query("history", pages_of("history", bad))
    assert run.exc is None and run.value == []


@pytest.mark.parametrize("field", matrix.FILL_TEXTS)
@pytest.mark.parametrize("value", [None, 20261210, 0], ids=repr)
async def test_a_fill_text_that_is_not_a_string_is_the_parse_error(
    field: str, value: Any
) -> None:
    fill = {**matrix.VALID_FILL, field: value}
    run = await matrix.run_query("history", pages_of("history", fill))
    assert type(run.exc) is json.JSONDecodeError


async def test_the_status_reads_the_rows_after_the_match() -> None:
    later = {**matrix.OTHER_ORDER, "ord_qty": True}
    run = await matrix.run_query(
        "status", pages_of("status", matrix.VALID_ORDER, later)
    )
    assert type(run.exc) is json.JSONDecodeError


async def test_the_fold_keeps_the_larger_cumulative_across_pages() -> None:
    cell = next(c for c in matrix.cells() if c.name == "history__fold__two_pages")
    run = await matrix.run_query("history", cell.pages)
    assert run.exc is None
    assert [r["filled_quantity"] for r in run.value] == [6.0]
    assert run.sends == 2


async def test_json_negative_zero_reads_as_before() -> None:
    zeros = {k: -0.0 for k in matrix.FILL_AMOUNTS}
    fill = {**matrix.VALID_FILL, **zeros}
    run = await matrix.run_query("history", pages_of("history", fill))
    assert repr(run.value) == repr(fold_expected([fill]))
    order = {**matrix.VALID_ORDER, "ord_unpr": -0.0, "ord_qty": -0.0}
    status = await matrix.run_query("status", pages_of("status", order))
    assert repr(status.value) == repr(order_expected(order, with_prices=True))


_UNREAD = [None, "", "   ", "x", True, [1], {"k": 1}, "nan"]


@pytest.mark.parametrize("value", _UNREAD, ids=repr)
async def test_pending_does_not_read_the_prices(value: Any) -> None:
    order = {**matrix.VALID_ORDER, "ord_unpr": value, "avg_prvs": value}
    run = await matrix.run_query("pending", pages_of("pending", order))
    assert run.exc is None
    assert repr(run.value) == repr([order_expected(order, with_prices=False)])


@pytest.mark.parametrize("value", _UNREAD, ids=repr)
async def test_an_unchosen_fill_row_reads_no_detail(value: Any) -> None:
    six = {**matrix.VALID_FILL, "tot_ccld_qty": "6", "tot_ccld_amt": "300000"}
    detail = {"pdno": value, "sll_buy_dvsn_cd": value, "ord_qty": value}
    four = {**matrix.VALID_FILL, **detail}
    run = await matrix.run_query("history", pages_of("history", six, four))
    assert run.exc is None
    assert repr(run.value) == repr(fold_expected([six, four]))
