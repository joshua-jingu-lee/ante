"""KIS의 HTTP 200 본문이 JSON 객체가 아니면 해석하지 못한 응답으로 끝난다 (#3460).

가짜는 #3415의 테스트 파일에서 가져온다 — aiohttp의 실제 ``ClientResponse.json``을
빌려 빈 본문·공백 본문의 실제 동작(``None``)을 재현한다. 세션은 모두 가짜라 외부
주소에 닿지 않는다. 각 칸은 같은 TR의 「UTF-8의 JSON이 아닌 200」 대조와 예외의
종류·오류 코드·상태 코드·재시도 가능 여부·요청 수·차단기 기록 수가 같은지 본다.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

import pytest

from ante.broker.exceptions import APIError
from ante.broker.kis import KISDomesticAdapter
from tests.unit.test_kis_undecodable_body import (
    BUY_TR,
    CANCEL_TR,
    JSON_CT,
    QUERY_TR,
    UNKNOWN,
    URL,
    UTF_NOT_JSON,
    _Session,
)

MARKER = "FAKE-MARKER-3460"
NOT_OBJECT = "응답 본문이 JSON 객체가 아니다: line 1 column 1 (char 0)"
UNKNOWN_PREFIX = "주문 접수 여부 미상 — 다시 보내지 않음: "

_NON_OBJECT_BODIES: dict[str, bytes] = {
    "null": b"null",
    "list": json.dumps([MARKER]).encode(),
    "string": json.dumps(MARKER).encode(),
    "number": b"1",
    "bool": b"true",
    "empty": b"",
    "blank": b"  \n\t ",
}

_TRS = {"buy": BUY_TR, "modify_cancel": CANCEL_TR, "query": QUERY_TR}


@dataclass(frozen=True)
class Run:
    value: Any
    exc: BaseException | None
    sends: int
    breaker: int

    @property
    def signature(self) -> tuple[Any, ...]:
        return (
            type(self.exc),
            getattr(self.exc, "error_code", None),
            getattr(self.exc, "status_code", None),
            getattr(self.exc, "retryable", None),
            self.sends,
            self.breaker,
        )


async def _run(tr_id: str, body: bytes) -> Run:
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
    session = _Session(200, body, JSON_CT)
    adapter._session = session
    method = "GET" if tr_id == QUERY_TR else "POST"
    value: Any = None
    exc: BaseException | None = None
    try:
        value = await adapter._request_with_cont(
            method, URL, tr_id, json_data={"fake": 1}
        )
    except Exception as e:
        exc = e
    return Run(value, exc, session.sends, adapter.circuit_breaker.failure_count)


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    stack = [exc]
    while stack:
        cur = stack.pop()
        if any(cur is s for s in seen):
            continue
        seen.append(cur)
        stack.extend(e for e in (cur.__cause__, cur.__context__) if e is not None)
    return seen


def _assert_clean(exc: BaseException) -> None:
    for link in _chain(exc):
        assert not isinstance(link, AttributeError), repr(link)
        assert MARKER not in str(link)
        assert MARKER not in repr(link)
        assert all(MARKER not in repr(a) for a in link.args)
        assert MARKER not in repr(getattr(link, "doc", ""))
        assert MARKER not in repr(getattr(link, "__notes__", ""))


@pytest.fixture
def _log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG)
    return caplog


_CELLS = [
    (tr_name, tr_id, body_name, body)
    for tr_name, tr_id in _TRS.items()
    for body_name, body in _NON_OBJECT_BODIES.items()
]

_EXPECTED = {
    BUY_TR: (APIError, UNKNOWN, 0, False, 1, 0),
    CANCEL_TR: (json.JSONDecodeError, None, None, None, 1, 0),
    QUERY_TR: (json.JSONDecodeError, None, None, None, 1, 0),
}


class TestNonObjectBody:
    async def test_new_order_null_body_is_unknown_without_attribute_error(
        self, _log: pytest.LogCaptureFixture
    ) -> None:
        got = await _run(BUY_TR, b"null")
        assert isinstance(got.exc, APIError)
        assert got.exc.error_code == UNKNOWN
        assert got.sends == 1
        _assert_clean(got.exc)
        assert "AttributeError" not in _log.text

    @pytest.mark.parametrize(
        ("tr_name", "tr_id", "body_name", "body"),
        _CELLS,
        ids=[f"{c[0]}-{c[2]}" for c in _CELLS],
    )
    async def test_same_as_non_json_control(
        self,
        tr_name: str,
        tr_id: str,
        body_name: str,
        body: bytes,
        _log: pytest.LogCaptureFixture,
    ) -> None:
        got = await _run(tr_id, body)
        assert got.exc is not None
        _assert_clean(got.exc)
        assert MARKER not in _log.text
        assert "AttributeError" not in _log.text
        want = await _run(tr_id, UTF_NOT_JSON)
        assert got.signature == want.signature
        assert got.signature == _EXPECTED[tr_id]
        if tr_id == BUY_TR:
            assert str(got.exc) == UNKNOWN_PREFIX + NOT_OBJECT
            cause = got.exc.__cause__
            assert isinstance(cause, json.JSONDecodeError)
            assert cause.doc == ""
            assert cause.pos == 0
        else:
            assert isinstance(got.exc, json.JSONDecodeError)
            assert str(got.exc) == NOT_OBJECT
            assert got.exc.doc == ""
            assert got.exc.__cause__ is None
            assert got.exc.__context__ is None


_SUCCESS = {
    "rt_cd": "0",
    "msg_cd": "APBK0013",
    "msg1": "주문 전송 완료 되었습니다.",
    "echo": MARKER,
    "output": {"ODNO": "0000001"},
}
_OBJECT_BODIES: dict[str, dict[str, Any]] = {
    "success": _SUCCESS,
    "reject": {
        "rt_cd": "1",
        "msg_cd": "APBK0013",
        "msg1": "가짜 한글 사업 오류",
        "echo": MARKER,
    },
    "transient": {
        "rt_cd": "1",
        "msg_cd": "EGW00201",
        "msg1": "초당 거래건수를 초과하였습니다.",
        "echo": MARKER,
    },
    "empty_object": {},
    "null_rt_cd": {"rt_cd": None, "msg_cd": "", "msg1": ""},
}

_REJECT = ("KIS API Error [APBK0013]: 가짜 한글 사업 오류", "APBK0013", 0, False)
_TRANSIENT = (
    "KIS API Error [EGW00201]: 초당 거래건수를 초과하였습니다.",
    "EGW00201",
    0,
    True,
)
_NO_CODE = "KIS API Error []: 알 수 없는 에러 ()"
_OBJECT_EXPECTED: dict[tuple[str, str], tuple[Any, ...]] = {
    (BUY_TR, "reject"): (*_REJECT, 1, 0),
    (BUY_TR, "transient"): (*_TRANSIENT, 4, 4),
    (BUY_TR, "empty_object"): (UNKNOWN_PREFIX + _NO_CODE, UNKNOWN, 0, False, 1, 1),
    (BUY_TR, "null_rt_cd"): (UNKNOWN_PREFIX + _NO_CODE, UNKNOWN, 0, False, 1, 1),
    (CANCEL_TR, "reject"): (*_REJECT, 1, 0),
    (CANCEL_TR, "transient"): (*_TRANSIENT, 4, 4),
    (CANCEL_TR, "empty_object"): (_NO_CODE, "", 0, True, 4, 4),
    (CANCEL_TR, "null_rt_cd"): (_NO_CODE, "", 0, True, 4, 4),
    (QUERY_TR, "reject"): (*_REJECT, 1, 0),
    (QUERY_TR, "transient"): (*_TRANSIENT, 3, 3),
    (QUERY_TR, "empty_object"): (_NO_CODE, "", 0, True, 3, 3),
    (QUERY_TR, "null_rt_cd"): (_NO_CODE, "", 0, True, 3, 3),
}

_OBJECT_CELLS = [
    (tr_id, body_name) for tr_id in _TRS.values() for body_name in _OBJECT_BODIES
]


class TestObjectBodyUnchanged:
    @pytest.mark.parametrize(
        ("tr_id", "body_name"),
        _OBJECT_CELLS,
        ids=[f"{c[0]}-{c[1]}" for c in _OBJECT_CELLS],
    )
    async def test_classification_and_message_unchanged(
        self, tr_id: str, body_name: str
    ) -> None:
        body = json.dumps(_OBJECT_BODIES[body_name], ensure_ascii=False).encode()
        got = await _run(tr_id, body)
        if body_name == "success":
            assert got.exc is None
            assert got.value == (_SUCCESS, "")
            assert (got.sends, got.breaker) == (1, 0)
            return
        assert isinstance(got.exc, APIError)
        assert (
            str(got.exc),
            got.exc.error_code,
            got.exc.status_code,
            got.exc.retryable,
            got.sends,
            got.breaker,
        ) == _OBJECT_EXPECTED[(tr_id, body_name)]

    @pytest.mark.parametrize("tr_id", list(_TRS.values()))
    async def test_clear_rejection_is_not_unknown(self, tr_id: str) -> None:
        body = json.dumps(_OBJECT_BODIES["reject"], ensure_ascii=False).encode()
        got = await _run(tr_id, body)
        assert isinstance(got.exc, APIError)
        assert got.exc.error_code == "APBK0013"
        assert "주문 접수 여부 미상" not in str(got.exc)
        assert got.sends == 1
