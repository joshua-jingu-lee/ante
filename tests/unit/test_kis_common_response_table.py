"""KIS 공통 응답 처리의 불변식을 고정 변형의 표로 잠근다 (#3548).

같은 불변식의 속성 테스트(``tests/unit/property/test_kis_common_response.py``)는
hypothesis가 있어야 돈다. 이 표는 hypothesis 없이 돈다.

- (가) ``_handle_response``는 성공 반환이거나 ``APIError``·``json.JSONDecodeError``로
  끝난다. Content-Type이 JSON이 아닌 200에서는 ``aiohttp.ContentTypeError``도 든다.
- (나) 최상위의 문자열 ``msg1``·``msg_cd``·``error_description``·``error_code`` 밖에
  심은 표식은 ``str(예외)``에 되비치지 않는다.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

import ante.broker.kis as kis_module
from ante.broker.exceptions import APIError
from ante.broker.kis import KISDomesticAdapter
from tests.unit.test_kis_undecodable_body import _Resp

MARKER = "FAKE-MARKER-3548"
JSON_CT = "application/json"
HTML_CT = "text/html"
STATUSES = (200, 301, 400, 404, 429, 500, 503)


def _jb(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


BODIES: list[tuple[str, bytes]] = [
    ("other_key", _jb({"rt_cd": "1", "msg_cd": "APBK0013", "x": MARKER})),
    ("msg_cd_list", _jb({"rt_cd": "1", "msg_cd": [MARKER]})),
    ("msg_cd_object", _jb({"rt_cd": "1", "msg_cd": {"k": MARKER}, "msg1": 7})),
    ("msg1_list", _jb({"rt_cd": "1", "msg1": [MARKER]})),
    ("msg1_object", _jb({"rt_cd": "1", "msg1": {"k": MARKER}, "msg_cd": "FAKE3548"})),
    ("rt_cd_text", _jb({"rt_cd": MARKER, "msg_cd": "APBK0013"})),
    ("rt_cd_list", _jb({"rt_cd": [MARKER], "msg_cd": "EGW00201"})),
    ("error_fields", _jb({"error_description": [MARKER], "error_code": {"k": MARKER}})),
    ("nested", _jb({"rt_cd": "1", "output": {"msg1": MARKER, "msg_cd": MARKER}})),
    ("int_code", _jb({"rt_cd": "1", "msg_cd": 40910000, "echo": MARKER})),
    ("deep_code", _jb({"rt_cd": "1", "msg_cd": [[[[[MARKER]]]]]})),
    ("marker_key", _jb({MARKER: "x", "rt_cd": "1", "msg_cd": "APBK0013"})),
    ("success", _jb({"rt_cd": "0", "msg_cd": "FAKE0000", "echo": MARKER})),
    ("array", _jb([MARKER, {"msg1": MARKER}])),
    ("string", _jb(MARKER)),
    ("not_json", f"<html>{MARKER}</html>".encode()),
]

_CASES = [
    (f"{name}_{status}_{ct.split('/')[1]}", status, body, ct)
    for name, body in BODIES
    for status in STATUSES
    for ct in (JSON_CT, HTML_CT)
]


def _adapter() -> KISDomesticAdapter:
    return KISDomesticAdapter(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": "0000000001",
            "is_paper": True,
        }
    )


def _allowed(status: int, content_type: str) -> set[type[BaseException]]:
    allowed: set[type[BaseException]] = {APIError, json.JSONDecodeError}
    if status == 200 and content_type != JSON_CT:
        allowed.add(aiohttp.ContentTypeError)
    return allowed


@pytest.mark.parametrize(
    ("case", "status", "body", "content_type"), _CASES, ids=[c[0] for c in _CASES]
)
async def test_ends_in_the_known_set_without_echoing_the_marker(
    case: str, status: int, body: bytes, content_type: str
) -> None:
    try:
        result = await _adapter()._handle_response(_Resp(status, body, content_type))
    except Exception as exc:
        assert type(exc) in _allowed(status, content_type), repr(exc)
        assert MARKER not in str(exc)
    else:
        assert status == 200
        assert isinstance(result, dict)


async def test_code_whose_text_form_fails_reads_as_no_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Unprintable:
        def __str__(self) -> str:
            raise RecursionError

    payload = {"rt_cd": "1", "msg_cd": _Unprintable(), "msg1": "가짜 거부"}
    fake_json = SimpleNamespace(
        loads=lambda text: payload, JSONDecodeError=json.JSONDecodeError
    )
    monkeypatch.setattr(kis_module, "json", fake_json)
    with pytest.raises(APIError) as ei:
        await _adapter()._handle_response(_Resp(500, b"{}", JSON_CT))
    assert str(ei.value) == "HTTP 500: 응답 본문 생략"
    assert ei.value.error_code == ""
    assert ei.value.retryable is True
