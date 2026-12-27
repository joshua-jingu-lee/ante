"""KIS 신규 주문의 출력·연속 조회·토큰의 속성 테스트 (#3560).

응답의 변형(본문의 타입과 깊이, 필드의 유무와 타입, 상태 코드, Content-Type)을
생성해 불변식을 본다. 같은 불변식의 고정 변형 표는
``tests/unit/test_kis_output_response_table.py``에 있다. 세션은 모두 가짜다.

- 신규 주문: 반환은 비어 있지 않은 문자열이거나 ``APIError``(결과 미상)이고 요청은
  한 번이다. 출력 어디에 심은 표식도 ``str(예외)``에 없다.
- 토큰: 성공이거나 ``AuthenticationError``·``TokenRateLimitError``다. 실패했을 때
  「응답의 코드가 한도 초과의 코드」와 「한도 초과의 예외」와 「쿨다운의 기록」은 같다.
- 토큰: 최상위의 문자열 ``msg1``·``error_description``·``msg_cd``·``error_code``
  밖에 심은 표식은 ``str(예외)``에 없다.
- 연속 조회: 예외는 해석 오류(#3563)와 ``IncompleteListError``(#3933, #3939)뿐이고
  요청 수는 최대 쪽 수 이하다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from hypothesis import find, given
from hypothesis import strategies as st

from ante.broker.error_codes import TOKEN_RATE_LIMIT_MSG_CODE
from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    AuthenticationError,
    IncompleteListError,
    TokenRateLimitError,
)
from tests.unit import kis_output_matrix as matrix

MARKER = matrix.MARKER
JSON_CT = matrix.JSON_CT
RATE = TOKEN_RATE_LIMIT_MSG_CODE
_ECHOED = ("msg1", "msg_cd", "error_description", "error_code")
_MAX_DEPTH = 6

_texts = st.sampled_from(
    [MARKER, f"앞 {MARKER} 뒤", "", "   ", "가짜 한글 문구", "0", "0000001", RATE]
) | st.text(max_size=8)
_leaves = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**12), max_value=10**12)
    | st.floats(allow_nan=False, allow_infinity=False)
    | _texts
)
_keys = st.sampled_from(
    [
        "ODNO",
        "KRX_FWDG_ORD_ORGNO",
        "output",
        "access_token",
        *_ECHOED,
        "echo",
        MARKER,
    ]
) | st.text(max_size=6)


def _depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 0


_json_values = st.recursive(
    _leaves,
    lambda children: (
        st.lists(children, max_size=5) | st.dictionaries(_keys, children, max_size=5)
    ),
    max_leaves=20,
).filter(lambda v: _depth(v) <= _MAX_DEPTH)


def _without_echoed_marker(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    cleaned = dict(value)
    for key in _ECHOED:
        field = cleaned.get(key)
        if isinstance(field, str) and MARKER in field:
            cleaned[key] = field.replace(MARKER, "가짜")
    return cleaned


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


_raw_bodies = st.sampled_from(
    [b"", b"   ", f"<html>{MARKER}</html>".encode(), b"{", b"[1, 2", b"nul"]
)
_codes = st.sampled_from([RATE, "", "FAKE3560"]) | _leaves
_auth_values = _json_values | st.fixed_dictionaries(
    {},
    optional={
        "access_token": _json_values | st.just("FAKE-TOKEN-3560"),
        "msg_cd": _codes,
        "error_code": _codes,
        "msg1": _json_values,
        "echo": _json_values,
    },
)
_auth_bodies = _auth_values.map(_without_echoed_marker).map(_encode) | _raw_bodies
_content_types = st.sampled_from([JSON_CT, JSON_CT, "text/html", "text/plain"])
_auth_statuses = st.sampled_from([200, 200, 200, 400, 401, 403, 429, 500, 503])

_outputs = _json_values | st.fixed_dictionaries(
    {},
    optional={
        "ODNO": _json_values | st.just("0000001"),
        "KRX_FWDG_ORD_ORGNO": _json_values,
        "echo": _json_values,
    },
)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@given(output=_outputs, side=st.sampled_from(matrix.SIDES))
def test_order_returns_a_number_or_the_unknown_outcome(output: Any, side: str) -> None:
    run = _run(matrix.run_order(side, matrix.order_body(output)))
    assert run.sends == 1
    if run.exc is None:
        assert isinstance(run.value, str) and run.value
    else:
        assert type(run.exc) is APIError, repr(run.exc)
        assert run.exc.error_code == ORDER_OUTCOME_UNKNOWN
        assert MARKER not in str(run.exc)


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


@given(status=_auth_statuses, body=_auth_bodies, content_type=_content_types)
def test_token_rate_limit_iff_rate_code_iff_cooldown(
    status: int, body: bytes, content_type: str
) -> None:
    run = _run(matrix.run_token(status, body, content_type))
    assert run.sends == 1
    if run.exc is None:
        assert isinstance(run.value, str) and run.value
        return
    assert type(run.exc) in {AuthenticationError, TokenRateLimitError}, repr(run.exc)
    rate_code = _reported_code(status, body, content_type) == RATE
    assert rate_code == (type(run.exc) is TokenRateLimitError)
    assert rate_code == run.extra["cooldown_recorded"]
    assert MARKER not in str(run.exc)


_cursor = _json_values | st.sampled_from(["", "   ", " FK3560 "])
_page = st.builds(
    lambda rows, fk, nk, extra: ({**extra, matrix.ROW_KEY: rows, **fk, **nk}),
    _json_values,
    st.fixed_dictionaries({}, optional={"ctx_area_fk100": _cursor}),
    st.fixed_dictionaries({}, optional={"ctx_area_nk100": _cursor}),
    st.dictionaries(st.sampled_from(["rt_cd", "echo"]), _json_values, max_size=2),
)
_pages = st.lists(
    st.tuples(_page, st.sampled_from(["D", "F", "M", ""])), min_size=1, max_size=3
)


def _unsaid(body: dict[str, Any], tr_cont: str) -> bool:
    """행이 읽히는 쪽이 온전하다고 밝히지 않았는지(최대 건수는 넘지 않는다)."""
    rows = body[matrix.ROW_KEY]
    if tr_cont in ("F", "M"):
        return not rows
    back = body.get("ctx_area_nk100")
    if not tr_cont and (back.strip() if isinstance(back, str) else back):
        return True
    return not isinstance(rows, list)


@given(pages=_pages)
def test_pagination_ends_in_the_closed_exception_set(
    pages: list[tuple[dict[str, Any], str]],
) -> None:
    """마지막에 읽은 쪽의 행이 읽히는지와, 받은 쪽 모두가 온전한지가 끝을 정한다."""
    run = _run(matrix.run_pages(pages))
    assert run.sends <= matrix.MAX_PAGES
    unsaid = any(_unsaid(*page) for page in pages[: run.sends])
    if run.sends > len(pages):
        assert type(run.exc) is (IncompleteListError if unsaid else type(None))
        return
    body, tr_cont = pages[run.sends - 1]
    if not isinstance(body[matrix.ROW_KEY] or [], list):
        assert type(run.exc) is json.JSONDecodeError, repr(run.exc)
    elif tr_cont in ("F", "M") or unsaid:
        assert type(run.exc) is IncompleteListError, repr(run.exc)
    else:
        assert run.exc is None, repr(run.exc)


def test_generator_reaches_nested_values() -> None:
    assert _depth(find(_json_values, lambda v: _depth(v) >= 3)) >= 3


def test_generator_reaches_a_valid_order_number() -> None:
    found = find(_outputs, lambda v: isinstance(v, dict) and v.get("ODNO") == "0000001")
    assert found["ODNO"] == "0000001"


def test_generator_reaches_the_rate_code() -> None:
    found = find(
        _auth_values, lambda v: isinstance(v, dict) and v.get("msg_cd") == RATE
    )
    assert found["msg_cd"] == RATE


def test_generator_reaches_a_valid_token() -> None:
    found = find(
        _auth_values,
        lambda v: isinstance(v, dict) and v.get("access_token") == "FAKE-TOKEN-3560",
    )
    assert found["access_token"] == "FAKE-TOKEN-3560"


def test_generator_reaches_a_page_with_a_cursor() -> None:
    found = find(_page, lambda p: p.get("ctx_area_fk100") == " FK3560 ")
    assert found["ctx_area_fk100"] == " FK3560 "
