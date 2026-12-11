"""KIS 신규 주문의 출력·연속 조회·토큰·접속키의 입력 표·실행기·고정 자료 도우미 (#3560).

네 자리(``place_order``·``_request_paginated``·``_authenticate``·
``_get_approval_key``)를 가짜 세션으로 태워 결과를 기록한다. 값은 모두 가짜다.
고정 자료는 고치기 전의 코드에서 한 번 뽑고, 그 뒤에는 다시 뽑지 않는다::

    PYTHONPATH=src:. python -m tests.unit.kis_output_matrix --write

고정 파일이 이미 있으면 ``--write``는 거부하고 ``--force``가 있어야 덮어쓴다.
접속키의 원래 함수는 인자로 받는다 — pytest 안에서는 conftest의 차단을 피해
``kis_stream_external_guard.original_get_approval_key``를 넘긴다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import aiohttp

import ante.broker.kis as kis_module
from ante.broker.kis import KISDomesticAdapter
from ante.broker.kis_stream import KISStreamClient
from tests.unit.kis_response_matrix import _error_record, _TrackedSession, dump

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "kis_output_response_baseline.json"
)

MARKER = "FAKE-MARKER-3560"
JSON_CT = "application/json"
HTML_CT = "text/html"
RATE = "EGW00133"
ROW_KEY = "output1"
APP_KEY = "fake-key"
URL = "https://example.invalid/uapi/domestic-stock/v1/trading/inquire-balance"
BASE_PARAMS = {"CTX_AREA_FK100": "", "CTX_AREA_NK100": "", "FAKE": "1"}
MAX_PAGES = kis_module.DEFAULT_MAX_PAGINATION_PAGES

ApprovalFn = Callable[[KISStreamClient], Awaitable[str]]

_ABSENT = object()
DEEP = object()
_DEEP_DEPTH = 100_000

OUTPUT_FORMS: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("array", [{"ODNO": "0000001"}]),
    ("string", MARKER),
    ("number", 3560),
]
ODNO: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("empty", ""),
    ("text", "0000001"),
    ("int", 1),
    ("list", ["0000001"]),
]
ORGNO: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("empty", ""),
    ("text", "00950"),
    ("zero", 0),
    ("int", 950),
    ("list", ["00950"]),
]
ORGNO_EXTRA: list[tuple[str, Any]] = [
    ("empty_list", []),
    ("empty_object", {}),
    ("true", True),
    ("false", False),
]
SIDES = ("buy", "sell")

ROWS: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("empty", []),
    ("rows", [{"id": "a"}, {"id": "b"}]),
    ("string", "ab"),
    ("object", {"k": "v"}),
    ("zero", 0),
    ("int", 5),
]
TR_CONT = ("D", "F", "M", "")
KEYS: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("empty", ""),
    ("blank", "   "),
    ("text", " FK3560 "),
    ("int", 7),
    ("deep", DEEP),
]
_ROWS = dict(ROWS)
_KEYS = dict(KEYS)

TOKEN_STATUSES = (400, 403, 500)
TOKEN_ERROR_BODIES: list[tuple[str, bytes]] = [
    ("not_json", f"<html>{MARKER}</html>".encode()),
    ("array", json.dumps([MARKER]).encode()),
    ("null", b"null"),
    ("rate", json.dumps({"msg_cd": RATE, "msg1": "가짜 한도"}).encode()),
    (
        "error_code_rate",
        json.dumps({"error_code": RATE, "error_description": "가짜 한도"}).encode(),
    ),
    (
        "other_then_rate",
        json.dumps({"msg_cd": "FAKE3560", "error_code": RATE}).encode(),
    ),
    ("int_code", json.dumps({"msg_cd": 3560, "msg1": "가짜 거부"}).encode()),
    (
        "msg1_marker",
        json.dumps({"msg_cd": "FAKE3560", "msg1": f"가짜 {MARKER}"}).encode(),
    ),
    ("int_then_rate", json.dumps({"msg_cd": 3560, "error_code": RATE}).encode()),
    ("empty_then_rate", json.dumps({"msg_cd": "", "error_code": RATE}).encode()),
]
ACCESS_TOKEN: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("empty", ""),
    ("text", "FAKE-TOKEN-3560"),
    ("int", 3560),
]
_VALID_TOKEN = json.dumps({"access_token": "FAKE-TOKEN-3560"}).encode()
TOKEN_OK_FORMS: list[tuple[str, bytes, str]] = [
    ("array", json.dumps([{"access_token": "FAKE-TOKEN-3560"}]).encode(), JSON_CT),
    ("string", json.dumps("FAKE-TOKEN-3560").encode(), JSON_CT),
    ("null", b"null", JSON_CT),
    ("not_json", f"<html>{MARKER}</html>".encode(), JSON_CT),
    ("html", _VALID_TOKEN, HTML_CT),
]

APPROVAL_STATUSES = (400, 500)
APPROVAL_ERROR_BODIES: list[tuple[str, bytes]] = [
    ("not_json", f"<html>{MARKER}</html>".encode()),
    ("array", json.dumps([MARKER]).encode()),
    ("null", b"null"),
    ("empty", b""),
    ("string", json.dumps(MARKER).encode()),
    (
        "object",
        json.dumps(
            {"msg_cd": "FAKE3560", "msg1": "가짜 접속키 거부", "echo": MARKER},
            ensure_ascii=False,
        ).encode(),
    ),
]
APPROVAL_KEY: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("empty", ""),
    ("text", "FAKE-APPROVAL-3560"),
    ("int", 3560),
    ("list", ["FAKE-APPROVAL-3560"]),
]
_VALID_APPROVAL = json.dumps({"approval_key": "FAKE-APPROVAL-3560"}).encode()
APPROVAL_OK_FORMS: list[tuple[str, bytes, str]] = [
    ("array", json.dumps([{"approval_key": "FAKE-APPROVAL-3560"}]).encode(), JSON_CT),
    ("string", json.dumps("FAKE-APPROVAL-3560").encode(), JSON_CT),
    ("null", b"null", JSON_CT),
    ("not_json", f"<html>{MARKER}</html>".encode(), JSON_CT),
    ("html", _VALID_APPROVAL, HTML_CT),
]


PageSpec = tuple[str, str, str, str]


@dataclass(frozen=True)
class Cell:
    name: str
    kind: str
    status: int = 200
    body: bytes = b""
    content_type: str = JSON_CT
    side: str = "buy"
    pages: tuple[PageSpec, ...] = ()
    cooled: bool = False


@dataclass
class Run:
    """한 번 태운 결과: 반환값이나 예외, 요청 수, 자리마다의 덧붙인 기록."""

    value: Any
    exc: BaseException | None
    sends: int
    extra: dict[str, Any] = field(default_factory=dict)


def _jb(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


def _obj(**fields: Any) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not _ABSENT}


def order_body(output: Any) -> bytes:
    """성공(``rt_cd`` ``"0"``) 본문에 ``output``을 싣는다(``_ABSENT``면 키 없음)."""
    return _jb(_obj(rt_cd="0", msg_cd="FAKE0000", msg1="가짜 정상", output=output))


def _order_cells() -> list[Cell]:
    bodies: list[tuple[str, bytes]] = [
        (f"output_{name}", order_body(value)) for name, value in OUTPUT_FORMS
    ]
    bodies += [
        (f"odno_{o}_orgno_{g}", order_body(_obj(ODNO=ov, KRX_FWDG_ORD_ORGNO=gv)))
        for o, ov in ODNO
        for g, gv in ORGNO
    ]
    bodies += [
        (
            f"odno_text_orgno_{g}",
            order_body({"ODNO": "0000001", "KRX_FWDG_ORD_ORGNO": gv}),
        )
        for g, gv in ORGNO_EXTRA
    ]
    return [
        Cell(f"order_{name}_{side}", "order", body=body, side=side)
        for name, body in bodies
        for side in SIDES
    ]


def _page_cells() -> list[Cell]:
    table = [
        Cell(f"page_rows_{r}_{tc or 'blank'}_key_{k}", "page", pages=((r, tc, k, k),))
        for r, _ in ROWS
        for tc in TR_CONT
        for k, _ in KEYS
    ]
    table += [
        Cell(f"page_nk_only_{k}", "page", pages=(("rows", "F", "absent", k),))
        for k, _ in KEYS
    ]
    table += [
        Cell(
            "page_two_pages",
            "page",
            pages=(("rows", "F", "text", "text"), ("rows", "D", "absent", "absent")),
        ),
        Cell(
            "page_second_page_key_missing",
            "page",
            pages=(("rows", "F", "text", "text"), ("rows", "M", "absent", "absent")),
        ),
        Cell(
            "page_max_pages",
            "page",
            pages=(("rows", "F", "text", "text"),) * (MAX_PAGES + 1),
        ),
        Cell(
            "page_int_rows_with_deep_key", "page", pages=(("int", "F", "deep", "deep"),)
        ),
    ]
    return table


def _token_cells() -> list[Cell]:
    table = [
        Cell(f"token_{status}_{name}", "token", status=status, body=body)
        for status in TOKEN_STATUSES
        for name, body in TOKEN_ERROR_BODIES
    ]
    table += [
        Cell(
            f"token_200_access_{a}_{code}",
            "token",
            body=_jb(_obj(access_token=av, msg_cd=cv)),
        )
        for a, av in ACCESS_TOKEN
        for code, cv in (("none", _ABSENT), ("rate", RATE))
    ]
    table += [
        Cell(f"token_200_form_{name}", "token", body=body, content_type=ct)
        for name, body, ct in TOKEN_OK_FORMS
    ]
    table.append(Cell("token_cooled", "token", body=_VALID_TOKEN, cooled=True))
    return table


def _approval_cells() -> list[Cell]:
    table = [
        Cell(f"approval_{status}_{name}", "approval", status=status, body=body)
        for status in APPROVAL_STATUSES
        for name, body in APPROVAL_ERROR_BODIES
    ]
    table += [
        Cell(
            f"approval_200_key_{k}",
            "approval",
            body=_jb(_obj(approval_key=kv, echo=MARKER)),
        )
        for k, kv in APPROVAL_KEY
    ]
    table += [
        Cell(f"approval_200_form_{name}", "approval", body=body, content_type=ct)
        for name, body, ct in APPROVAL_OK_FORMS
    ]
    table.append(
        Cell(
            "approval_200_no_key_msg1_marker",
            "approval",
            body=_jb({"msg_cd": "FAKE3560", "msg1": f"가짜 {MARKER}"}),
        )
    )
    return table


def cells() -> list[Cell]:
    """입력의 표 전부(칸 이름은 유일하다)."""
    table = _order_cells() + _page_cells() + _token_cells() + _approval_cells()
    names = [c.name for c in table]
    if len(names) != len(set(names)):
        raise ValueError("칸 이름이 겹친다")
    return table


def deep_value(depth: int = _DEEP_DEPTH) -> Any:
    """``str()``이 ``RecursionError``를 내는 깊게 중첩된 리스트."""
    value: Any = MARKER
    for _ in range(depth):
        value = [value]
    return value


def page_body(rows: Any, fk: Any, nk: Any) -> dict[str, Any]:
    """연속 조회의 한 쪽(``_ABSENT``는 키 없음, ``DEEP``은 깊은 중첩)."""
    values = {ROW_KEY: rows, "ctx_area_fk100": fk, "ctx_area_nk100": nk}
    body: dict[str, Any] = {"rt_cd": "0"}
    for key, value in values.items():
        if value is DEEP:
            body[key] = deep_value()
        elif value is not _ABSENT:
            body[key] = value
    return body


def _adapter() -> KISDomesticAdapter:
    adapter = KISDomesticAdapter(
        config={
            "app_key": APP_KEY,
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )
    adapter._retry_handler._backoff_base = 0.0
    return adapter


async def _noop() -> None:
    return None


class _Warnings(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname}:{record.getMessage()}")


async def _with_warnings(run: Callable[[], Awaitable[Run]]) -> Run:
    logger = kis_module.logger
    handler = _Warnings()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        result = await run()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    result.extra["warnings"] = handler.lines
    return result


async def run_order(side: str, body: bytes) -> Run:
    """``place_order``를 200 가짜 세션으로 태운다."""
    adapter = _adapter()
    adapter._ensure_authenticated = _noop  # type: ignore[method-assign]
    adapter._rate_limit_wait = _noop  # type: ignore[method-assign]
    session = _TrackedSession(200, body, JSON_CT)
    adapter._session = session
    value: Any = None
    exc: BaseException | None = None
    try:
        value = await adapter.place_order("005930", side, 1, "market")
    except Exception as error:
        exc = error
    cached = adapter._krx_fwdg_orgno_cache.get(value) if value is not None else None
    orgno = None if cached is None else cached[0]
    return Run(
        value,
        exc,
        session.sends,
        {
            "breaker": adapter.circuit_breaker.failure_count,
            "cached_orgno": orgno,
            "cached_orgno_type": None if cached is None else type(orgno).__name__,
            "cache_size": len(adapter._krx_fwdg_orgno_cache),
        },
    )


async def run_pages(pages: list[tuple[dict[str, Any], str]]) -> Run:
    """``_request_paginated``를 쪽 목록으로 태운다(목록이 끝나면 마지막 쪽 ``D``)."""
    adapter = _adapter()
    calls: list[dict[str, Any]] = []

    async def _fake(
        method: str,
        url: str,
        tr_id: str,
        *,
        params: dict[str, str],
        cont_header: str,
        cb_exempt_timeout: bool,
    ) -> tuple[dict[str, Any], str]:
        calls.append({"params": dict(params), "cont_header": cont_header})
        index = len(calls) - 1
        if index < len(pages):
            return pages[index]
        return {"rt_cd": "0", ROW_KEY: [{"id": "end"}]}, "D"

    adapter._request_with_cont = _fake  # type: ignore[method-assign,assignment]
    value: Any = None
    exc: BaseException | None = None
    try:
        value = await adapter._request_paginated(
            "GET", URL, "VTTC8434R", dict(BASE_PARAMS), ROW_KEY
        )
    except Exception as error:
        exc = error
    return Run(value, exc, len(calls), {"calls": calls})


def _spec_pages(specs: tuple[PageSpec, ...]) -> list[tuple[dict[str, Any], str]]:
    return [(page_body(_ROWS[r], _KEYS[fk], _KEYS[nk]), tc) for r, tc, fk, nk in specs]


async def run_token(
    status: int, body: bytes, content_type: str = JSON_CT, *, cooled: bool = False
) -> Run:
    """``_authenticate``를 토큰 캐시를 비운 채 가짜 세션으로 태운다."""
    kis_module._reset_token_cache()
    try:
        if cooled:
            kis_module._record_token_cooldown(APP_KEY)
        adapter = _adapter()
        session = _TrackedSession(status, body, content_type)
        adapter._session = session
        exc: BaseException | None = None
        try:
            await adapter._authenticate()
        except Exception as error:
            exc = error
        return Run(
            adapter.access_token if exc is None else None,
            exc,
            session.sends,
            {
                "cooldown_until_set": getattr(exc, "cooldown_until", None) is not None,
                "cooldown_recorded": APP_KEY in kis_module._token_cooldowns,
                "cached": bool(kis_module._token_cache),
            },
        )
    finally:
        kis_module._reset_token_cache()


async def run_approval(
    get_approval_key: ApprovalFn, status: int, body: bytes, content_type: str = JSON_CT
) -> Run:
    """접속키의 원래 함수를 ``aiohttp.ClientSession``을 바꿔 끼운 채 태운다."""
    sessions: list[_TrackedSession] = []

    def _factory(*args: Any, **kwargs: Any) -> _TrackedSession:
        session = _TrackedSession(status, body, content_type)
        sessions.append(session)
        return session

    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="fake-key",
        app_secret="fake-secret",
        eventbus=MagicMock(),
    )
    original = aiohttp.ClientSession
    aiohttp.ClientSession = _factory  # type: ignore[assignment,misc]
    value: Any = None
    exc: BaseException | None = None
    try:
        value = await get_approval_key(client)
    except Exception as error:
        exc = error
    finally:
        aiohttp.ClientSession = original  # type: ignore[misc]
    return Run(value, exc, sum(s.sends for s in sessions))


def _record(run: Run, ok_key: str) -> dict[str, Any]:
    record: dict[str, Any]
    if run.exc is None:
        record = {"outcome": "ok", ok_key: run.value}
    else:
        record = {"outcome": "error", **_error_record(run.exc)}
    record["sends"] = run.sends
    record.update(run.extra)
    return record


async def run_cell(cell: Cell, get_approval_key: ApprovalFn) -> dict[str, Any]:
    """한 칸을 가짜 세션으로 태워 결과를 기록한다(외부 연결 없음)."""
    if cell.kind == "order":
        run = await _with_warnings(lambda: run_order(cell.side, cell.body))
        return _record(run, "order_id")
    if cell.kind == "page":
        pages = _spec_pages(cell.pages)
        run = await _with_warnings(lambda: run_pages(pages))
        return _record(run, "rows")
    if cell.kind == "token":
        run = await _with_warnings(
            lambda: run_token(
                cell.status, cell.body, cell.content_type, cooled=cell.cooled
            )
        )
        return _record(run, "access_token")
    run = await run_approval(
        get_approval_key, cell.status, cell.body, cell.content_type
    )
    return _record(run, "approval_key")


async def run_all(get_approval_key: ApprovalFn) -> dict[str, dict[str, Any]]:
    """표의 모든 칸의 결과."""
    return {cell.name: await run_cell(cell, get_approval_key) for cell in cells()}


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
    results = asyncio.run(run_all(KISStreamClient._get_approval_key))
    path.write_text(dump(results), encoding="utf-8")
    print(f"{path.name}: {len(cells())}칸")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
