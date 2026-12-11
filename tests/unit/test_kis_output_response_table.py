"""KIS 신규 주문의 출력·연속 조회·토큰·접속키의 불변식을 변형의 표로 잠근다 (#3560).

같은 불변식의 속성 테스트(``tests/unit/property/test_kis_output_response.py``)는
hypothesis가 있어야 돈다. 이 표는 hypothesis 없이 돈다. 세션은 모두 가짜다.

- 신규 주문: 반환은 비어 있지 않은 문자열이거나 ``APIError``(결과 미상)이고 요청은
  한 번이다. 출력 어디에 심은 표식도 ``str(예외)``에 없다.
- 토큰: 성공이거나 ``AuthenticationError``·``TokenRateLimitError``다. 실패했을 때
  「응답의 코드가 한도 초과의 코드」와 「한도 초과의 예외」와 「쿨다운의 기록」은 같다.
- 접속키: 성공이거나 ``RuntimeError``다.
- 토큰·접속키: 최상위의 문자열 ``msg1``·``error_description``·``msg_cd``·``error_code``
  밖에 심은 표식은 ``str(예외)``에 없다.
- 연속 조회: 예외는 ``json.JSONDecodeError``뿐이고(#3563), 요청 수는 최대 쪽 수를
  넘지 않는다.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from ante.broker.error_codes import TOKEN_RATE_LIMIT_MSG_CODE
from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    AuthenticationError,
    TokenRateLimitError,
)
from tests.unit import kis_output_matrix as matrix

MARKER = matrix.MARKER
JSON_CT = matrix.JSON_CT
HTML_CT = matrix.HTML_CT
RATE = TOKEN_RATE_LIMIT_MSG_CODE


def _jb(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


_ORDER_OUTPUTS: list[tuple[str, Any]] = [
    ("absent", matrix._ABSENT),
    ("null", None),
    ("string", MARKER),
    ("list", [MARKER, {"ODNO": MARKER}]),
    ("number", 3560),
    ("odno_absent", {"echo": MARKER, "KRX_FWDG_ORD_ORGNO": MARKER}),
    ("odno_null", {"ODNO": None, "echo": MARKER}),
    ("odno_empty", {"ODNO": "", "echo": MARKER}),
    ("odno_list", {"ODNO": [MARKER]}),
    ("odno_object", {"ODNO": {"k": MARKER}}),
    ("odno_int", {"ODNO": 1, "KRX_FWDG_ORD_ORGNO": [MARKER]}),
    ("odno_true", {"ODNO": True}),
    ("odno_text", {"ODNO": "0000001", "KRX_FWDG_ORD_ORGNO": {"k": MARKER}}),
    ("odno_marker", {"ODNO": f"0000001-{MARKER}"}),
]


@pytest.mark.parametrize(
    ("case", "output"), _ORDER_OUTPUTS, ids=[c[0] for c in _ORDER_OUTPUTS]
)
@pytest.mark.parametrize("side", matrix.SIDES)
async def test_order_returns_a_number_or_the_unknown_outcome(
    case: str, output: Any, side: str
) -> None:
    run = await matrix.run_order(side, matrix.order_body(output))
    assert run.sends == 1
    if run.exc is None:
        assert isinstance(run.value, str) and run.value
    else:
        assert type(run.exc) is APIError, repr(run.exc)
        assert run.exc.error_code == ORDER_OUTCOME_UNKNOWN
        assert MARKER not in str(run.exc)


_TOKEN_BODIES: list[tuple[str, bytes]] = [
    ("not_json", f"<html>{MARKER}</html>".encode()),
    ("empty", b""),
    ("array", _jb([MARKER, {"msg_cd": RATE}])),
    ("string", _jb(MARKER)),
    ("null", b"null"),
    ("number", b"3560"),
    ("echo", _jb({"echo": MARKER})),
    ("rate", _jb({"msg_cd": RATE, "echo": MARKER})),
    ("error_code_rate", _jb({"error_code": RATE, "echo": MARKER})),
    ("other_then_rate", _jb({"msg_cd": "FAKE3560", "error_code": RATE})),
    ("int_then_rate", _jb({"msg_cd": 3560, "error_code": RATE})),
    ("empty_then_rate", _jb({"msg_cd": "", "error_code": RATE})),
    ("list_code", _jb({"msg_cd": [RATE], "error_code": [MARKER]})),
    ("object_msg1", _jb({"msg1": {"k": MARKER}, "msg_cd": "FAKE3560"})),
    ("nested", _jb({"output": {"msg1": MARKER, "msg_cd": RATE}})),
    ("marker_key", _jb({MARKER: "x", "msg_cd": "FAKE3560"})),
    ("token_null", _jb({"access_token": None, "msg_cd": RATE})),
    ("token_int", _jb({"access_token": 3560, "echo": MARKER})),
    ("token_empty", _jb({"access_token": "", "error_code": RATE})),
    ("token_list", _jb({"access_token": [MARKER]})),
    ("token_ok", _jb({"access_token": "FAKE-TOKEN-3560"})),
    ("token_ok_rate", _jb({"access_token": "FAKE-TOKEN-3560", "msg_cd": RATE})),
]
_TOKEN_CASES = [
    (f"{name}_{status}_{ct.split('/')[1]}", status, body, ct)
    for name, body in _TOKEN_BODIES
    for status in (200, 400, 403, 500)
    for ct in (JSON_CT, HTML_CT)
]


def _reported_code(status: int, body: bytes, content_type: str) -> str:
    if status == 200 and content_type != JSON_CT:
        return ""
    try:
        parsed = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    for key in ("msg_cd", "error_code"):
        value = parsed.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


@pytest.mark.parametrize(
    ("case", "status", "body", "content_type"),
    _TOKEN_CASES,
    ids=[c[0] for c in _TOKEN_CASES],
)
async def test_token_rate_limit_iff_rate_code_iff_cooldown(
    case: str, status: int, body: bytes, content_type: str
) -> None:
    run = await matrix.run_token(status, body, content_type)
    assert run.sends == 1
    if run.exc is None:
        assert isinstance(run.value, str) and run.value
        return
    assert type(run.exc) in {AuthenticationError, TokenRateLimitError}, repr(run.exc)
    rate_code = _reported_code(status, body, content_type) == RATE
    assert rate_code == (type(run.exc) is TokenRateLimitError)
    assert rate_code == run.extra["cooldown_recorded"]
    assert MARKER not in str(run.exc)


_APPROVAL_BODIES: list[tuple[str, bytes]] = [
    *((name, body) for name, body in _TOKEN_BODIES if not name.startswith("token_")),
    ("key_null", _jb({"approval_key": None, "echo": MARKER})),
    ("key_int", _jb({"approval_key": 3560})),
    ("key_empty", _jb({"approval_key": "", "echo": MARKER})),
    ("key_list", _jb({"approval_key": [MARKER]})),
    ("key_ok", _jb({"approval_key": "FAKE-APPROVAL-3560"})),
]
_APPROVAL_CASES = [
    (f"{name}_{status}_{ct.split('/')[1]}", status, body, ct)
    for name, body in _APPROVAL_BODIES
    for status in (200, 400, 500)
    for ct in (JSON_CT, HTML_CT)
]


@pytest.mark.parametrize(
    ("case", "status", "body", "content_type"),
    _APPROVAL_CASES,
    ids=[c[0] for c in _APPROVAL_CASES],
)
async def test_approval_key_ends_in_runtime_error_without_echo(
    case: str,
    status: int,
    body: bytes,
    content_type: str,
    kis_stream_external_guard: Any,
) -> None:
    run = await matrix.run_approval(
        kis_stream_external_guard.original_get_approval_key, status, body, content_type
    )
    assert run.sends == 1
    if run.exc is None:
        assert isinstance(run.value, str) and run.value
    else:
        assert type(run.exc) is RuntimeError, repr(run.exc)
        assert MARKER not in str(run.exc)


async def test_pagination_ends_in_the_closed_exception_set() -> None:
    raised: set[type[BaseException]] = set()
    specs = [
        (r, tc, k, k)
        for r, _ in matrix.ROWS
        for tc in matrix.TR_CONT
        for k, _ in matrix.KEYS
    ]
    specs += [("rows", "F", "absent", k) for k, _ in matrix.KEYS]
    for spec in specs:
        run = await matrix.run_pages(matrix._spec_pages((spec,)))
        assert run.sends <= matrix.MAX_PAGES
        if run.exc is not None:
            raised.add(type(run.exc))
    assert raised == {json.JSONDecodeError}


async def test_pagination_stops_at_the_page_limit() -> None:
    run = await matrix.run_pages(
        matrix._spec_pages((("rows", "F", "text", "text"),) * (matrix.MAX_PAGES + 5))
    )
    assert run.exc is None
    assert run.sends == matrix.MAX_PAGES


async def test_rows_fail_before_the_key_on_one_page() -> None:
    run = await matrix.run_pages(matrix._spec_pages((("int", "F", "deep", "deep"),)))
    assert type(run.exc) is json.JSONDecodeError
    assert run.sends == 1
