"""KIS 공통 응답 처리의 속성 테스트 (#3548).

응답의 변형(본문의 타입과 깊이, 필드의 유무와 타입, 상태 코드, Content-Type)을
생성해 두 불변식을 본다. 같은 불변식의 고정 변형 표는
``tests/unit/test_kis_common_response_table.py``에 있다.

- (가) ``_handle_response``는 성공 반환이거나 ``APIError``·``json.JSONDecodeError``로
  끝난다. Content-Type이 JSON이 아닌 200에서는 ``aiohttp.ContentTypeError``도 든다.
- (나) 최상위의 문자열 ``msg1``·``msg_cd``·``error_description``·``error_code`` 밖에
  심은 표식은 ``str(예외)``에 되비치지 않는다.

세션은 없다 — 가짜 응답을 ``_handle_response``에 바로 넘긴다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
from hypothesis import find, given
from hypothesis import strategies as st

from ante.broker.exceptions import APIError
from ante.broker.kis import KISDomesticAdapter
from tests.unit.test_kis_undecodable_body import _Resp

MARKER = "FAKE-MARKER-3548"
JSON_CT = "application/json"
_ECHOED = ("msg1", "msg_cd", "error_description", "error_code")
_MAX_DEPTH = 6

_texts = st.sampled_from(
    [MARKER, f"앞 {MARKER} 뒤", "", "   ", "가짜 한글 문구", "0", "1", "APBK0013"]
) | st.text(max_size=8)
_leaves = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**12), max_value=10**12)
    | st.floats(allow_nan=False, allow_infinity=False)
    | _texts
)
_keys = st.sampled_from(["rt_cd", *_ECHOED, "output", "echo", MARKER]) | st.text(
    max_size=6
)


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


_json_bodies = _json_values.map(_without_echoed_marker).map(
    lambda v: json.dumps(v, ensure_ascii=False).encode()
)
_raw_bodies = st.sampled_from(
    [b"", b"   ", f"<html>{MARKER}</html>".encode(), b"{", b"[1, 2", b"nul"]
)
_statuses = st.sampled_from(
    [200, 200, 200, 301, 302, 304, 400, 401, 403, 404, 429, 500, 502, 503, 504]
)
_content_types = st.sampled_from([JSON_CT, JSON_CT, "text/html", "text/plain"])


def _adapter() -> KISDomesticAdapter:
    return KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )


async def _handle(status: int, body: bytes, content_type: str) -> Any:
    return await _adapter()._handle_response(_Resp(status, body, content_type))


@given(
    status=_statuses,
    body=_json_bodies | _raw_bodies,
    content_type=_content_types,
)
def test_common_response_ends_in_the_known_set_without_echo(
    status: int, body: bytes, content_type: str
) -> None:
    allowed: set[type[BaseException]] = {APIError, json.JSONDecodeError}
    if status == 200 and content_type != JSON_CT:
        allowed.add(aiohttp.ContentTypeError)
    try:
        result = asyncio.run(_handle(status, body, content_type))
    except Exception as exc:
        assert type(exc) in allowed, repr(exc)
        assert MARKER not in str(exc)
    else:
        assert status == 200
        assert isinstance(result, dict)


def _has_common_field(value: Any) -> bool:
    return isinstance(value, dict) and any(
        key in value for key in ("rt_cd", "msg_cd", "msg1")
    )


def test_generator_reaches_nested_values() -> None:
    assert _depth(find(_json_values, lambda v: _depth(v) >= 3)) >= 3


def test_generator_reaches_objects() -> None:
    assert isinstance(find(_json_values, lambda v: isinstance(v, dict)), dict)


def test_generator_reaches_objects_with_a_common_field() -> None:
    assert _has_common_field(find(_json_values, _has_common_field))
