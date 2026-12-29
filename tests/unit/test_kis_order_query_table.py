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
import math
from typing import Any

import pytest

from ante.broker.exceptions import IncompleteListError, OrderNotFoundError
from tests.unit import kis_order_query_matrix as matrix
from tests.unit import kis_output_matrix as output_matrix
from tests.unit import kis_query_matrix as values

MARKERS = (matrix.MARKER, values.MARKER)
NAMELESS = "주문번호가 없는 체결의 행"
_CELLS = matrix.cells()


def check_closed(kind: str, run: output_matrix.Run, pages: int) -> None:
    """성공이거나 허용된 오류, 요청은 쪽 수와 같고 표식은 되비추지 않는다."""
    assert run.sends == pages
    assert run.extra["breaker"] == 0
    if run.exc is not None:
        allowed: tuple[type[BaseException], ...] = (json.JSONDecodeError,)
        if kind == "status":
            allowed += (OrderNotFoundError,)
        if kind == "history" and NAMELESS in str(run.exc):
            allowed += (IncompleteListError,)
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


def _read(item: dict[str, Any], name: str) -> float | None:
    """있는 유한한 수. 없거나 null이나 빈 글이면 모름이다."""
    value = item.get(name)
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def is_nameless(item: dict[str, Any]) -> bool:
    """누구의 체결인지 모르는 행인지(#3903)."""
    if str(item.get("odno") or "").strip(" ").lstrip("0"):
        return False
    filled = _read(item, "tot_ccld_qty")
    if filled is None:
        named = item.get("odno") or item.get("ord_dt")
        return bool(named) or _read(item, "tot_ccld_amt") is not None
    return filled != 0


def fold_expected(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """고치기 전의 접기의 식에, 온전하지 않은 행을 따로 내는 것(#3903)을 더한 것."""
    folded: dict[tuple[str, str], dict[bool, dict[str, Any]]] = {}
    for item in rows:
        odno, ord_dt = str(item.get("odno") or ""), str(item.get("ord_dt") or "")
        if not odno or is_nameless(item):
            continue
        cum_qty = _read(item, "tot_ccld_qty")
        ccld_amt = _read(item, "tot_ccld_amt") or 0.0
        avg_prvs = _read(item, "avg_prvs") or 0.0
        ord_unpr = _read(item, "ord_unpr") or 0.0
        filled = cum_qty or 0.0
        if filled > 0 and ccld_amt > 0:
            price = ccld_amt / filled
        elif avg_prvs > 0:
            price = avg_prvs
        else:
            price = 0.0 if filled > 0 else ord_unpr
        blank = {
            "filled_quantity": cum_qty is None or cum_qty < 0,
            "price": filled > 0 and price == 0.0,
            "timestamp": not ord_dt,
            "symbol": not item.get("pdno"),
            "side": item.get("sll_buy_dvsn_cd") not in ("01", "02"),
        }
        whole = not (blank["filled_quantity"] or blank["price"])
        lot = folded.setdefault((odno, ord_dt), {})
        if whole not in lot or filled >= lot[whole]["filled_quantity"]:
            quantity = _read(item, "ord_qty")
            blank["quantity"] = quantity is None or quantity <= 0
            lot[whole] = {
                "order_id": odno,
                "symbol": item.get("pdno") or "",
                "side": "buy" if item.get("sll_buy_dvsn_cd") == "02" else "sell",
                "quantity": quantity or 0.0,
                "filled_quantity": filled,
                "price": price,
                "status": "filled" if filled > 0 else "pending",
                "timestamp": ord_dt,
                "original_order_id": "",
                "stop_price": None,
                "rejected_quantity": None,
                "cancelled": None,
                "unread": tuple(name for name, missing in blank.items() if missing),
                "order_price": ord_unpr if ord_unpr > 0 else None,
            }
    return [lot[w] for lot in folded.values() for w in (True, False) if w in lot]


def check_fold(run: Any, rows: list[dict[str, Any]]) -> None:
    """이력의 조회가 접은 목록을 주거나, 번호 없는 체결이 있으면 그것을 실은 오류다."""
    wanted = fold_expected(rows)
    if any(map(is_nameless, rows)):
        assert type(run.exc).__name__ == "IncompleteListError"
        assert repr(run.exc.received) == repr(wanted)
    else:
        assert run.exc is None
        assert repr(run.value) == repr(wanted)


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
    check_fold(history, [fill])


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
    bad["tot_ccld_qty"] = "0"
    run = await matrix.run_query("history", pages_of("history", bad))
    assert run.exc is None and run.value == []


@pytest.mark.parametrize("field", matrix.FILL_TEXTS)
async def test_a_null_text_of_a_fill_is_unread(field: str) -> None:
    fill = {**matrix.VALID_FILL, field: None}
    run = await matrix.run_query("history", pages_of("history", fill))
    check_fold(run, [fill])


@pytest.mark.parametrize("field", matrix.FILL_TEXTS)
@pytest.mark.parametrize("value", [20261210, 0], ids=repr)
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
