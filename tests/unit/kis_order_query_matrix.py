"""KIS 주문의 조회와 일별 체결의 출력의 입력 표·실행기·고정 자료 (#3576).

자리(행의 원소·필드)마다 값의 부류를 바꿔 세 조회(주문의 상태·미체결 목록·주문의
이력)를 200 가짜 세션으로 태우고 결과를 기록한다. 값은 모두 가짜다. 칸 이름은
``<조회>__<자리>__<부류>``이고 값의 부류는 ``kis_query_matrix.VALUES`` 그대로다.
고정 자료는 고치기 전의 코드에서 한 번 뽑고, 그 뒤에는 다시 뽑지 않는다::

    PYTHONPATH=src:. python -m tests.unit.kis_order_query_matrix --write

고정 파일이 이미 있으면 ``--write``는 거부하고 ``--force``가 있어야 덮어쓴다.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ante.broker.kis import KISDomesticAdapter
from tests.unit.kis_output_matrix import Run, _record, _with_warnings
from tests.unit.kis_query_matrix import (
    ABSENT,
    VALUES,
    Cell,
    _adapter,
    _body,
    _PagedSession,
    _with,
    dump,
    plain,
)

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "kis_order_query_baseline.json"
)

MARKER = "FAKE-MARKER-3576"
ORDER_ID = "0000000001"
FROM_DATE = "20261201"
TO_DATE = "20261210"

ORDER_AMOUNTS = ("ord_qty", "tot_ccld_qty", "rmn_qty")
ORDER_PRICES = ("ord_unpr", "avg_prvs")
ORDER_TEXTS = ("odno", "pdno", "sll_buy_dvsn_cd", "ord_stat_cd")
ORDER_FIELDS = (*ORDER_TEXTS, *ORDER_AMOUNTS, *ORDER_PRICES)

FILL_AMOUNTS = ("tot_ccld_qty", "tot_ccld_amt", "avg_prvs", "ord_unpr", "ord_qty")
FILL_TEXTS = ("odno", "ord_dt", "pdno", "sll_buy_dvsn_cd")
FILL_FIELDS = (*FILL_TEXTS, *FILL_AMOUNTS)

VALID_ORDER: dict[str, Any] = {
    "odno": ORDER_ID,
    "pdno": "000001",
    "sll_buy_dvsn_cd": "02",
    "ord_qty": "10",
    "tot_ccld_qty": "4",
    "rmn_qty": "6",
    "ord_stat_cd": "20",
    "ord_unpr": "50000",
    "avg_prvs": "49900",
}
OTHER_ORDER: dict[str, Any] = {
    **VALID_ORDER,
    "odno": "0000000002",
    "pdno": "000002",
    "sll_buy_dvsn_cd": "01",
    "ord_stat_cd": "30",
}
VALID_FILL: dict[str, Any] = {
    "odno": ORDER_ID,
    "ord_dt": "20261210",
    "pdno": "000001",
    "sll_buy_dvsn_cd": "02",
    "ord_qty": "10",
    "tot_ccld_qty": "4",
    "tot_ccld_amt": "199600",
    "avg_prvs": "49900",
    "ord_unpr": "50000",
}
OTHER_FILL: dict[str, Any] = {
    **VALID_FILL,
    "odno": "0000000002",
    "pdno": "000002",
    "sll_buy_dvsn_cd": "01",
}

BAD_ROWS: list[tuple[str, Any]] = [
    ("null", None),
    ("text", MARKER),
    ("number", 5),
    ("list", [MARKER]),
    ("empty_object", {}),
]

KINDS = ("status", "pending", "history")


def _page(kind: str, *rows: Any) -> bytes:
    key = "output1" if kind == "history" else "output"
    return _body(**{key: list(rows)})


def _one(kind: str, place: str, value_class: str, *rows: Any) -> Cell:
    return Cell(f"{kind}__{place}__{value_class}", kind, ((_page(kind, *rows), ""),))


def _order_cells() -> list[Cell]:
    table = [
        _one(kind, field, v, _with(VALID_ORDER, field, x), OTHER_ORDER)
        for kind in ("status", "pending")
        for field in ORDER_FIELDS
        for v, x in VALUES
    ]
    table += [
        _one(
            "status",
            f"after_match_{field}",
            v,
            VALID_ORDER,
            _with(OTHER_ORDER, field, x),
        )
        for field in ORDER_FIELDS
        for v, x in VALUES
    ]
    table += [
        _one(kind, "row", r, x, VALID_ORDER)
        for kind in ("status", "pending")
        for r, x in BAD_ROWS
    ]
    table += [
        _one("status", "match", "none", OTHER_ORDER),
        _one(
            "status",
            "match",
            "empty",
        ),
        _one("pending", "rows", "empty"),
        _one("pending", "rows", "two_valid", VALID_ORDER, OTHER_ORDER),
    ]
    return table


def _fill(**fields: Any) -> dict[str, Any]:
    return {**VALID_FILL, **fields}


def _history_cells() -> list[Cell]:
    table = [
        _one("history", field, v, _with(VALID_FILL, field, x), OTHER_FILL)
        for field in FILL_FIELDS
        for v, x in VALUES
    ]
    table += [_one("history", "row", r, x, VALID_FILL) for r, x in BAD_ROWS]
    bad = {k: [MARKER] for k in VALID_FILL if k != "odno"}
    table += [
        _one("history", "skipped", f"odno_{n}", _with(bad, "odno", x), OTHER_FILL)
        for n, x in (("empty", ""), ("absent", ABSENT))
    ]
    four = _fill(tot_ccld_qty="4", tot_ccld_amt="199600")
    six = _fill(tot_ccld_qty="6", tot_ccld_amt="300000")
    folds: list[tuple[str, tuple[Any, ...]]] = [
        ("empty", ()),
        ("same_odno_up", (four, six)),
        ("same_odno_down", (six, four)),
        ("same_qty_later_wins", (four, _fill(tot_ccld_amt="200000"))),
        ("two_dates", (four, _fill(ord_dt="20261209", tot_ccld_qty="2"))),
        ("price_avg_prvs", (_fill(tot_ccld_amt="0"),)),
        ("price_ord_unpr", (_fill(tot_ccld_amt="0", avg_prvs="0"),)),
        ("no_fill", (_fill(tot_ccld_qty="0", tot_ccld_amt="0", avg_prvs="0"),)),
        ("sell", (_fill(sll_buy_dvsn_cd="01"),)),
        ("side_unknown", (_fill(sll_buy_dvsn_cd="03"),)),
    ]
    table += [_one("history", "fold", n, *rows) for n, rows in folds]
    table.append(
        Cell(
            "history__fold__two_pages",
            "history",
            (
                (_body(output1=[four], ctx_area_fk100="FK3576"), "F"),
                (_page("history", six), "D"),
            ),
        )
    )
    return table


def cells() -> list[Cell]:
    """입력의 표 전부(칸 이름은 유일하다)."""
    table = _order_cells() + _history_cells()
    names = [c.name for c in table]
    if len(names) != len(set(names)):
        raise ValueError("칸 이름이 겹친다")
    return table


def _call(adapter: KISDomesticAdapter, kind: str) -> Callable[[], Awaitable[Any]]:
    if kind == "status":
        return lambda: adapter.get_order_status(ORDER_ID)
    if kind == "pending":
        return adapter.get_pending_orders
    return lambda: adapter.get_order_history(FROM_DATE, TO_DATE)


async def run_query(kind: str, pages: tuple[tuple[bytes, str], ...]) -> Run:
    """조회 하나를 쪽 목록의 가짜 세션으로 태운다."""
    adapter = _adapter()
    session = _PagedSession(pages)
    adapter._session = session
    value: Any = None
    exc: BaseException | None = None
    try:
        value = await _call(adapter, kind)()
    except Exception as error:
        exc = error
    return Run(
        value, exc, session.sends, {"breaker": adapter.circuit_breaker.failure_count}
    )


async def run_cell(cell: Cell) -> dict[str, Any]:
    """한 칸을 가짜 세션으로 태워 결과를 기록한다(외부 연결 없음)."""
    run = await _with_warnings(lambda: run_query(cell.kind, cell.pages))
    record: dict[str, Any] = plain(_record(run, "value"))
    return record


async def run_all() -> dict[str, dict[str, Any]]:
    """표의 모든 칸의 결과."""
    return {cell.name: await run_cell(cell) for cell in cells()}


def main(argv: list[str] | None = None, path: Path = FIXTURE) -> int:
    """``--write``로 고정 자료를 쓴다(있으면 ``--force`` 필요)."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if not args.write:
        parser.print_usage()
        return 2
    if path.exists() and not args.force:
        print(f"{path.name}가 이미 있다 — 덮어쓰려면 --force", file=sys.stderr)
        return 1
    path.write_text(dump(asyncio.run(run_all())), encoding="utf-8")
    print(f"{path.name}: {len(cells())}칸")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
