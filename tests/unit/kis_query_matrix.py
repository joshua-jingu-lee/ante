"""KIS 조회의 출력(잔고·보유 종목·매수 가능·현재가)의 입력 표·실행기·고정 자료 (#3563).

자리(출력의 자리·필드)마다 값의 부류를 바꿔 네 조회를 200 가짜 세션으로 태우고
결과를 기록한다. 값은 모두 가짜다. 칸 이름은 ``<조회>__<자리>__<부류>``다.
고정 자료는 고치기 전의 코드에서 한 번 뽑고, 그 뒤에는 다시 뽑지 않는다::

    PYTHONPATH=src:. python -m tests.unit.kis_query_matrix --write

고정 파일이 이미 있으면 ``--write``는 거부하고 ``--force``가 있어야 덮어쓴다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from multidict import CIMultiDict, CIMultiDictProxy

from ante.broker.kis import KISDomesticAdapter
from tests.unit.kis_output_matrix import Run, _record, _with_warnings
from tests.unit.kis_response_matrix import _TrackedSession
from tests.unit.test_kis_undecodable_body import _Resp

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "kis_query_output_baseline.json"
)

MARKER = "FAKE-MARKER-3563"
JSON_CT = "application/json"
SYMBOL = "000001"

ABSENT = object()

NUMBERS: list[tuple[str, Any]] = [
    ("int_str", "12345"),
    ("dec_str", "1234.5"),
    ("neg_str", "-12.5"),
    ("zero_str", "0"),
    ("spaced_str", " 12 "),
    ("exp_str", "1e3"),
    ("underscore_str", "1_000"),
    ("fullwidth_str", "１２"),
    ("json_int", 12345),
    ("json_float", 1234.5),
    ("json_zero", 0),
]
PLAIN_BAD: list[tuple[str, Any]] = [
    ("empty", ""),
    ("blank", "   "),
    ("alpha", f"x{MARKER}"),
]
NONFINITE: list[tuple[str, Any]] = [
    ("nan_str", "nan"),
    ("inf_str", "inf"),
    ("ninf_str", "-Infinity"),
    ("big_exp_str", "1e400"),
    ("big_int", 10**400),
]
TYPED: list[tuple[str, Any]] = [
    ("true", True),
    ("false", False),
    ("list", [MARKER]),
    ("object", {"k": MARKER}),
]
VALUES: list[tuple[str, Any]] = [
    *NUMBERS,
    ("absent", ABSENT),
    ("null", None),
    *PLAIN_BAD,
    *NONFINITE,
    *TYPED,
]

SUMMARY_AMOUNTS = (
    "dnca_tot_amt",
    "tot_evlu_amt",
    "pchs_amt_smtl_amt",
    "evlu_amt_smtl_amt",
    "evlu_pfls_smtl_amt",
    "psbl_sbst_amt",
)
CASH_D2 = "prvs_rcdl_excc_amt"
HOLDING_AMOUNTS = (
    "pchs_avg_pric",
    "prpr",
    "evlu_amt",
    "evlu_pfls_amt",
    "evlu_erng_rt",
)
BUYABLE_FIELDS = (
    "nrcvb_buy_amt",
    "ord_psbl_cash",
    "max_buy_amt",
    "nrcvb_buy_qty",
    "max_buy_qty",
)

VALID_SUMMARY: dict[str, Any] = {
    "dnca_tot_amt": "1000000",
    "tot_evlu_amt": "1500000",
    "pchs_amt_smtl_amt": "480000",
    "evlu_amt_smtl_amt": "500000",
    "evlu_pfls_smtl_amt": "20000",
    "psbl_sbst_amt": "300000",
    CASH_D2: "990000",
}
VALID_HOLDING: dict[str, Any] = {
    "pdno": SYMBOL,
    "prdt_name": "가짜종목",
    "hldg_qty": "10",
    "pchs_avg_pric": "48000",
    "prpr": "50000",
    "evlu_amt": "500000",
    "evlu_pfls_amt": "20000",
    "evlu_erng_rt": "4.17",
}
OTHER_HOLDING: dict[str, Any] = {**VALID_HOLDING, "pdno": "000002", "hldg_qty": "3"}
VALID_BUYABLE: dict[str, Any] = {
    "nrcvb_buy_amt": "900000",
    "ord_psbl_cash": "950000",
    "max_buy_amt": "1900000",
    "nrcvb_buy_qty": "18",
    "max_buy_qty": "38",
}

FORMS: list[tuple[str, Any]] = [
    ("absent", ABSENT),
    ("null", None),
    ("empty_str", ""),
    ("empty_list", []),
    ("empty_object", {}),
    ("zero", 0),
    ("false", False),
    ("true", True),
    ("number", 5),
    ("text", "ab"),
]

KINDS = ("balance", "positions", "buyable", "price")


@dataclass(frozen=True)
class Cell:
    name: str
    kind: str
    pages: tuple[tuple[bytes, str], ...]


def _with(base: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    out = dict(base)
    if value is ABSENT:
        out.pop(key, None)
    else:
        out[key] = value
    return out


def _body(**fields: Any) -> bytes:
    body: dict[str, Any] = {"rt_cd": "0", "msg_cd": "FAKE0000", "msg1": "가짜 정상"}
    body.update({k: v for k, v in fields.items() if v is not ABSENT})
    return json.dumps(body, ensure_ascii=False).encode()


def _one(kind: str, name: str, body: bytes) -> Cell:
    return Cell(f"{kind}__{name}", kind, ((body, ""),))


def _balance_cells() -> list[Cell]:
    table = [
        _one(
            "balance", f"{field}__{v}", _body(output2=[_with(VALID_SUMMARY, field, x)])
        )
        for field in (*SUMMARY_AMOUNTS, CASH_D2)
        for v, x in VALUES
    ]
    forms: list[tuple[str, Any]] = [
        *FORMS,
        ("object", {"dnca_tot_amt": "1"}),
        ("valid", [VALID_SUMMARY]),
        ("first_empty_object", [{}]),
        ("first_null", [None]),
        ("first_text", ["x"]),
        ("first_list", [[VALID_SUMMARY]]),
        ("valid_then_text", [VALID_SUMMARY, MARKER]),
    ]
    table += [_one("balance", f"output2__{f}", _body(output2=x)) for f, x in forms]
    table.append(
        _one("balance", "output2__valid_empty_output1", _body(output1=[], output2=[]))
    )
    return table


def _holding_page(*rows: Any) -> bytes:
    return _body(output1=list(rows), output2=[VALID_SUMMARY])


def _positions_cells() -> list[Cell]:
    table = [
        _one(
            "positions",
            f"hldg_qty__{v}",
            _holding_page(_with(VALID_HOLDING, "hldg_qty", x), OTHER_HOLDING),
        )
        for v, x in VALUES
    ]
    table += [
        _one(
            "positions",
            f"{field}__{v}",
            _holding_page(_with(VALID_HOLDING, field, x), OTHER_HOLDING),
        )
        for field in (*HOLDING_AMOUNTS, "pdno", "prdt_name")
        for v, x in VALUES
    ]
    bad = {k: [MARKER] for k in VALID_HOLDING if k != "hldg_qty"}
    for qty_name, qty in (("zero", "0"), ("neg", "-1"), ("absent", ABSENT)):
        table.append(
            _one(
                "positions",
                f"skipped_row__{qty_name}",
                _holding_page(_with(bad, "hldg_qty", qty), OTHER_HOLDING),
            )
        )
    table += [
        _one("positions", f"output1__{f}", _body(output1=x, output2=[]))
        for f, x in [*FORMS, ("object", {"k": MARKER}), ("valid", [VALID_HOLDING])]
    ]
    table += [
        _one("positions", f"row__{r}", _holding_page(OTHER_HOLDING, x))
        for r, x in (
            ("null", None),
            ("text", MARKER),
            ("number", 5),
            ("list", [MARKER]),
            ("empty_object", {}),
        )
    ]
    first = _body(output1=[OTHER_HOLDING], ctx_area_fk100="FK3563", ctx_area_nk100="")
    table += [
        Cell(
            "positions__pages__two_valid",
            "positions",
            ((first, "F"), (_holding_page(VALID_HOLDING), "D")),
        ),
        Cell(
            "positions__pages__second_bad_row",
            "positions",
            ((first, "F"), (_holding_page({**VALID_HOLDING, "prpr": [MARKER]}), "D")),
        ),
    ]
    for key_name, key in (("int", 7), ("list", [MARKER]), ("text", " FK3563 ")):
        for tc in ("F", "D"):
            page = _body(output1=[OTHER_HOLDING], ctx_area_fk100=key)
            table.append(
                Cell(
                    f"positions__pages__key_{key_name}_{tc}",
                    "positions",
                    ((page, tc), (_holding_page(VALID_HOLDING), "D")),
                )
            )
    return table


def _buyable_cells() -> list[Cell]:
    table = [
        _one("buyable", f"{field}__{v}", _body(output=_with(VALID_BUYABLE, field, x)))
        for field in BUYABLE_FIELDS
        for v, x in VALUES
    ]
    fallback = _with(VALID_BUYABLE, "nrcvb_buy_amt", ABSENT)
    table += [
        _one(
            "buyable",
            f"fallback_ord_psbl_cash__{v}",
            _body(output=_with(fallback, "ord_psbl_cash", x)),
        )
        for v, x in VALUES
    ]
    table += [
        _one("buyable", f"output__{f}", _body(output=x))
        for f, x in [
            *FORMS,
            ("list", [VALID_BUYABLE]),
            ("valid", VALID_BUYABLE),
        ]
    ]
    return table


def _price_cells() -> list[Cell]:
    table = [
        _one(
            "price",
            f"stck_prpr__{v}",
            _body(output=_with({"stck_prpr": "50000"}, "stck_prpr", x)),
        )
        for v, x in VALUES
    ]
    table += [
        _one("price", f"output__{f}", _body(output=x))
        for f, x in [
            *FORMS,
            ("list", [{"stck_prpr": "50000"}]),
            ("valid", {"stck_prpr": "50000", "echo": MARKER}),
        ]
    ]
    return table


def cells() -> list[Cell]:
    """입력의 표 전부(칸 이름은 유일하다)."""
    table = _balance_cells() + _positions_cells() + _buyable_cells() + _price_cells()
    names = [c.name for c in table]
    if len(names) != len(set(names)):
        raise ValueError("칸 이름이 겹친다")
    return table


class _PagedSession(_TrackedSession):
    """쪽마다 본문과 ``tr_cont`` 헤더를 차례로 돌려준다(목록이 끝나면 마지막 쪽)."""

    def __init__(self, pages: tuple[tuple[bytes, str], ...]) -> None:
        super().__init__(200, pages[0][0], JSON_CT)
        self._pages = pages

    def _next(self) -> _Resp:
        index = min(self.sends, len(self._pages) - 1)
        body, tr_cont = self._pages[index]
        self._spec = (200, body, JSON_CT)
        resp = super()._next()
        resp.headers = CIMultiDictProxy(
            CIMultiDict({"Content-Type": JSON_CT, "tr_cont": tr_cont})
        )
        return resp


def _adapter() -> KISDomesticAdapter:
    adapter = KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )

    async def _noop() -> None:
        return None

    adapter._ensure_authenticated = _noop  # type: ignore[method-assign]
    adapter._rate_limit_wait = _noop  # type: ignore[method-assign]
    adapter._retry_handler._backoff_base = 0.0
    return adapter


def _call(adapter: KISDomesticAdapter, kind: str) -> Callable[[], Awaitable[Any]]:
    if kind == "balance":
        return adapter.get_account_balance
    if kind == "positions":
        return adapter.get_positions
    if kind == "buyable":
        return lambda: adapter.get_buyable(SYMBOL, price=50000.0, order_type="limit")
    return lambda: adapter.get_current_price(SYMBOL)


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


def plain(value: Any) -> Any:
    """유한하지 않은 수를 비교할 수 있는 문자열로 바꾼다(그 밖은 그대로)."""
    if isinstance(value, float) and not math.isfinite(value):
        return f"<float {value!r}>"
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


async def run_cell(cell: Cell) -> dict[str, Any]:
    """한 칸을 가짜 세션으로 태워 결과를 기록한다(외부 연결 없음)."""
    run = await _with_warnings(lambda: run_query(cell.kind, cell.pages))
    record: dict[str, Any] = plain(_record(run, "value"))
    return record


async def run_all() -> dict[str, dict[str, Any]]:
    """표의 모든 칸의 결과."""
    return {cell.name: await run_cell(cell) for cell in cells()}


def dump(results: dict[str, dict[str, Any]]) -> str:
    """한 줄에 한 칸, 이름 순(유한하지 않은 수는 없다)."""
    lines = [
        json.dumps(name)
        + ": "
        + json.dumps(results[name], ensure_ascii=False, sort_keys=True, allow_nan=False)
        for name in sorted(results)
    ]
    return "{\n" + ",\n".join(lines) + "\n}\n"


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
