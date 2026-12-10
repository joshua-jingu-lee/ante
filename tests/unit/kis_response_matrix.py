"""KIS 공통 응답 처리의 입력 표·실행기·고정 자료 생성 도우미 (#3548).

입력의 표(상태 코드, 본문의 꼴, ``rt_cd``·``msg_cd``·``msg1``, 명령의 종류)마다
``_request_with_cont``를 가짜 세션으로 태워 결과를 기록한다. 값은 모두 가짜다.
고정 자료는 고치기 전의 코드에서 한 번 뽑고, 그 뒤에는 다시 뽑지 않는다::

    PYTHONPATH=src:. python -m tests.unit.kis_response_matrix --write

고정 파일이 이미 있으면 ``--write``는 거부하고 ``--force``가 있어야 덮어쓴다.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

import ante.broker.kis as kis_module
from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN
from ante.broker.kis import KISDomesticAdapter
from tests.unit.test_kis_undecodable_body import _Resp, _Session

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "kis_common_response_baseline.json"
)

MARKER = "FAKE-MARKER-3548"
BUY_TR = "VTTC0012U"
QUERY_TR = "VTTC8434R"
URL = "https://example.invalid/uapi/domestic-stock/v1/trading/order-cash"
JSON_CT = "application/json"
HTML_CT = "text/html"

STATUSES = (200, 400, 429, 500, 503, 504)
TRS = {"buy": BUY_TR, "query": QUERY_TR}

_ABSENT = object()

RT_CD: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("null", None),
    ("empty", ""),
    ("zero", "0"),
    ("one", "1"),
    ("int0", 0),
    ("list", ["x"]),
]
MSG_CD: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("empty", ""),
    ("perm", "APBK0013"),
    ("trans", "EGW00201"),
    ("unreg", "FAKE3548"),
    ("int_reg", 40910000),
    ("int_unreg", 3548),
    ("null", None),
]
MSG1: list[tuple[str, Any]] = [
    ("absent", _ABSENT),
    ("text", "가짜 한글 거부 문구"),
    ("blank", "   "),
    ("int", 7),
]
_MSG_CD = dict(MSG_CD)
_MSG1 = dict(MSG1)

BODY_FORMS: list[tuple[str, bytes]] = [
    ("null", b"null"),
    ("array", json.dumps([MARKER]).encode()),
    ("string", json.dumps(MARKER).encode()),
    ("number", b"3548"),
    ("empty", b""),
    ("not_json", f"<html>{MARKER}</html>".encode()),
]
DEEP_DEPTHS = (1000, 9000, 20000)
DEEP_STATUSES = (400, 500, 503)


@dataclass(frozen=True)
class Cell:
    name: str
    tr_id: str
    status: int
    body: bytes
    content_type: str


def _obj(rt_cd: Any, msg_cd: Any, msg1: Any, **extra: Any) -> bytes:
    body: dict[str, Any] = {}
    for key, value in (("rt_cd", rt_cd), ("msg_cd", msg_cd), ("msg1", msg1)):
        if value is not _ABSENT:
            body[key] = value
    body.update(extra)
    return json.dumps(body, ensure_ascii=False).encode()


def _deep(depth: int) -> bytes:
    nested = "[" * depth + json.dumps(MARKER) + "]" * depth
    head = '{"rt_cd": "1", "msg1": "가짜 깊은 코드", "msg_cd": '
    return (head + nested + "}").encode()


def _rt_cells() -> list[Cell]:
    return [
        Cell(
            f"rt_{rt}_{code}_{status}_{tr}",
            tr_id,
            status,
            _obj(rt_value, _MSG_CD[code], _MSG1["text"], output={"ODNO": "0000001"}),
            JSON_CT,
        )
        for rt, rt_value in RT_CD
        for code in ("perm", "trans")
        for status in STATUSES
        for tr, tr_id in TRS.items()
    ]


def _code_cells() -> list[Cell]:
    return [
        Cell(
            f"code_{code}_{status}_{tr}",
            tr_id,
            status,
            _obj("1", code_value, _MSG1["text"]),
            JSON_CT,
        )
        for code, code_value in MSG_CD
        for status in STATUSES
        for tr, tr_id in TRS.items()
    ]


def _msg1_cells() -> list[Cell]:
    return [
        Cell(
            f"msg1_{m1}_{code}_{status}_{tr}",
            tr_id,
            status,
            _obj("1", _MSG_CD[code], m1_value),
            JSON_CT,
        )
        for m1, m1_value in MSG1
        if m1 != "text"
        for code in ("perm", "unreg")
        for status in STATUSES
        for tr, tr_id in TRS.items()
    ]


def _cross_cells() -> list[Cell]:
    return [
        Cell(
            f"cross_{rt}_{code}_{status}_{tr}",
            tr_id,
            status,
            _obj(rt_value, code_value, _MSG1["text"], echo=MARKER),
            JSON_CT,
        )
        for rt, rt_value in RT_CD
        for code, code_value in MSG_CD
        for status, tr, tr_id in ((200, "query", QUERY_TR), (504, "buy", BUY_TR))
    ]


def _form_cells() -> list[Cell]:
    return [
        Cell(f"form_{form}_{status}_{tr}", tr_id, status, body, JSON_CT)
        for form, body in BODY_FORMS
        for status in STATUSES
        for tr, tr_id in TRS.items()
    ]


def _html_cells() -> list[Cell]:
    bodies = [
        ("reject", _obj("1", "APBK0013", "가짜 거부")),
        ("success", _obj("0", "FAKE0000", "가짜 정상")),
        ("page", f"<html>{MARKER}</html>".encode()),
    ]
    return [
        Cell(f"html_{kind}_{status}_{tr}", tr_id, status, body, HTML_CT)
        for kind, body in bodies
        for status in STATUSES
        for tr, tr_id in TRS.items()
    ]


def _deep_cells() -> list[Cell]:
    return [
        Cell(f"deep_{depth}_{status}_{tr}", tr_id, status, _deep(depth), JSON_CT)
        for depth in DEEP_DEPTHS
        for status in DEEP_STATUSES
        for tr, tr_id in TRS.items()
    ]


def _unknown_field_cells() -> list[Cell]:
    extra = {
        "output": {"ODNO": "0000002", "ORD_TMD": "090000"},
        "extra_field": [1, 2, {"k": MARKER}],
        "ctx_area_fk100": "",
    }
    bodies = [
        ("success", _obj("0", "FAKE0000", "가짜 정상", **extra)),
        ("reject", _obj("1", "APBK0013", "가짜 거부", **extra)),
    ]
    return [
        Cell(f"extra_{kind}_{status}_{tr}", tr_id, status, body, JSON_CT)
        for kind, body in bodies
        for status in STATUSES
        for tr, tr_id in TRS.items()
    ]


def cells() -> list[Cell]:
    """입력의 표 전부(칸 이름은 유일하다)."""
    table = (
        _rt_cells()
        + _code_cells()
        + _msg1_cells()
        + _cross_cells()
        + _form_cells()
        + _html_cells()
        + _deep_cells()
        + _unknown_field_cells()
    )
    names = [c.name for c in table]
    if len(names) != len(set(names)):
        raise ValueError("칸 이름이 겹친다")
    return table


class _TrackedSession(_Session):
    def __init__(self, status: int, body: bytes, content_type: str) -> None:
        super().__init__(status, body, content_type)
        self.parsed: list[Any] = []

    def _next(self) -> _Resp:
        self.sends += 1
        parsed = self.parsed

        class _Tracked(_Resp):
            async def json(self, *args: Any, **kwargs: Any) -> Any:
                value = await _Resp.json(self, *args, **kwargs)
                parsed.append(value)
                return value

        return _Tracked(*self._spec)


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and not any(cur is s for s in seen):
        seen.append(cur)
        cur = cur.__cause__ or cur.__context__
    return seen


def _message(exc: BaseException) -> str:
    text = str(exc)
    for link in _chain(exc):
        if isinstance(link, aiohttp.ContentTypeError):
            text = text.replace(str(link), "<ContentTypeError>")
    return text


def _error_record(exc: BaseException) -> dict[str, Any]:
    cause = exc.__cause__
    return {
        "type": type(exc).__name__,
        "error_code": getattr(exc, "error_code", None),
        "status_code": getattr(exc, "status_code", None),
        "retryable": getattr(exc, "retryable", None),
        "rt_cd_missing": getattr(exc, kis_module._RT_CD_MISSING_ATTR, False),
        "cause_type": None if cause is None else type(cause).__name__,
        "cause_rt_cd_missing": (
            None
            if cause is None
            else getattr(cause, kis_module._RT_CD_MISSING_ATTR, False)
        ),
        "message": _message(exc),
        "unknown": getattr(exc, "error_code", None) == ORDER_OUTCOME_UNKNOWN,
    }


async def run_cell(cell: Cell) -> dict[str, Any]:
    """한 칸을 가짜 세션으로 태워 결과를 기록한다(외부 연결 없음)."""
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
    session = _TrackedSession(cell.status, cell.body, cell.content_type)
    adapter._session = session
    method = "GET" if cell.tr_id == QUERY_TR else "POST"
    record: dict[str, Any]
    try:
        body, tr_cont = await adapter._request_with_cont(
            method, URL, cell.tr_id, json_data={"fake": 1}
        )
    except Exception as exc:
        record = {"outcome": "error", **_error_record(exc)}
    else:
        record = {
            "outcome": "ok",
            "body": body,
            "body_is_parsed_object": any(body is p for p in session.parsed),
            "tr_cont": tr_cont,
        }
    record["sends"] = session.sends
    record["breaker"] = adapter.circuit_breaker.failure_count
    return record


async def run_all() -> dict[str, dict[str, Any]]:
    """표의 모든 칸의 결과."""
    return {cell.name: await run_cell(cell) for cell in cells()}


def dump(results: dict[str, dict[str, Any]]) -> str:
    """한 줄에 한 칸, 이름 순."""
    lines = [
        json.dumps(name)
        + ": "
        + json.dumps(results[name], ensure_ascii=False, sort_keys=True)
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
