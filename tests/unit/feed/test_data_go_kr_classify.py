"""data.go.kr 응답 판정 ``classify_response`` 의 전수 행렬 (#3710).

본문의 변형마다 성공 상태와 오류 상태의 종류를 적고, 상태 열 개와 곱해
판정과 행동을 잠근다. 이슈의 「오류 판정 순서」 표 아홉 행은
``_ISSUE_ROWS`` 가 본문의 변형에 대응시킨다. 같은 불변식의 생성 테스트는
``tests/unit/property/test_data_go_kr_classify.py`` 에 있다.
"""

from __future__ import annotations

from typing import Any

import pytest

from ante.feed.sources.data_go_kr import (
    ErrorAction,
    ResponseDecision,
    ResponseKind,
    classify_error,
    classify_response,
)
from tests.unit.feed.datagokr_stub import gateway, legacy

K = ResponseKind
_STATUSES = (200, 400, 401, 403, 404, 422, 408, 429, 500, 503)
_NON_RETRYABLE = frozenset({400, 401, 403, 404, 422})
_HTML = "<html><body>Unauthorized access</body></html>"


def _text(value: str) -> tuple[Any, str]:
    return None, value


def _json(value: Any) -> tuple[Any, str]:
    return value, "{}"


# (id, (payload, 원문), 성공 상태의 종류, 오류 상태의 종류 — None이면 HTTP 상태)
_BODIES: list[tuple[str, tuple[Any, str], ResponseKind, ResponseKind | None]] = [
    ("gw-00", _json(gateway("00")), K.OK, None),
    ("legacy-00", _json(legacy("00")), K.OK, None),
    ("gw-20-null", _json(gateway("20", "SERVICE_KEY_IS_NULL")), K.AUTH, K.AUTH),
    (
        "gw-30",
        _json(gateway("30", "SERVICE_KEY_IS_NOT_REGISTERED_ERROR")),
        K.AUTH,
        K.AUTH,
    ),
    ("gw-31", _json(gateway("31", "DEADLINE_HAS_EXPIRED_ERROR")), K.AUTH, K.AUTH),
    ("legacy-30", _json(legacy("30")), K.AUTH, K.AUTH),
    ("legacy-31", _json(legacy("31")), K.AUTH, K.AUTH),
    (
        "both-formats-synthetic",
        _json({**legacy("00"), **gateway("30", "SERVICE_KEY_IS_NOT_REGISTERED_ERROR")}),
        K.AUTH,
        K.AUTH,
    ),
    (
        "gw-wrapper-not-object",
        _json({"OpenAPI_ServiceResponse": "x", **legacy("30")}),
        K.AUTH,
        K.AUTH,
    ),
    ("text-unauthorized", _text("Unauthorized"), K.UNKNOWN, K.AUTH),
    ("text-unauthorized-padded", _text("  Unauthorized\n"), K.UNKNOWN, K.AUTH),
    (
        "gw-nocode-not-registered",
        _json(gateway(None, "SERVICE_KEY_IS_NOT_REGISTERED_ERROR")),
        K.AUTH,
        K.AUTH,
    ),
    (
        "gw-nocode-unauthorized",
        _json(gateway(None, None, "Unauthorized")),
        K.AUTH,
        K.AUTH,
    ),
    (
        "gw-20-permission",
        _json(gateway("20", "PERMISSION_DENIED")),
        K.PERMISSION,
        K.PERMISSION,
    ),
    (
        "gw-20-access",
        _json(gateway("20", "SERVICE_ACCESS_DENIED_ERROR")),
        K.PERMISSION,
        K.PERMISSION,
    ),
    ("gw-20-bare", _json(gateway("20")), K.PERMISSION, K.PERMISSION),
    ("text-forbidden", _text("Forbidden"), K.UNKNOWN, K.PERMISSION),
    ("legacy-20", _json(legacy("20")), K.BAD_REQUEST, K.BAD_REQUEST),
    ("legacy-32", _json(legacy("32")), K.BAD_REQUEST, K.BAD_REQUEST),
    ("gw-22", _json(gateway("22")), K.DAILY_LIMIT, K.DAILY_LIMIT),
    ("legacy-22", _json(legacy("22")), K.DAILY_LIMIT, K.DAILY_LIMIT),
    ("text-quota", _text("API token quota exceeded"), K.UNKNOWN, K.DAILY_LIMIT),
    ("gw-23", _json(gateway("23")), K.RATE_LIMIT, K.RATE_LIMIT),
    ("text-rate", _text("API rate limit exceeded"), K.UNKNOWN, K.RATE_LIMIT),
    ("gw-10", _json(gateway("10")), K.BAD_REQUEST, K.BAD_REQUEST),
    (
        "gw-12",
        _json(gateway("12", "NO_OPENAPI_SERVICE_ERROR")),
        K.BAD_REQUEST,
        K.BAD_REQUEST,
    ),
    ("text-api-not-found", _text("API not found"), K.UNKNOWN, K.BAD_REQUEST),
    ("gw-29", _json(gateway("29")), K.BAD_REQUEST, K.BAD_REQUEST),
    ("legacy-29", _json(legacy("29")), K.BAD_REQUEST, K.BAD_REQUEST),
    ("gw-01", _json(gateway("01")), K.TRANSIENT, K.TRANSIENT),
    ("gw-05", _json(gateway("05")), K.TRANSIENT, K.TRANSIENT),
    (
        "text-forwarding",
        _text("Error forwarding request to backend server"),
        K.UNKNOWN,
        K.TRANSIENT,
    ),
    (
        "text-receiving",
        _text("Error receiving response from backend server"),
        K.UNKNOWN,
        K.TRANSIENT,
    ),
    ("gw-04", _json(gateway("04")), K.TRANSIENT, None),
    ("legacy-04", _json(legacy("04")), K.TRANSIENT, None),
    ("gw-99", _json(gateway("99")), K.UNKNOWN, K.UNKNOWN),
    ("text-unexpected", _text("Unexpected error"), K.UNKNOWN, K.UNKNOWN),
    ("legacy-unmapped", _json(legacy("77")), K.TRANSIENT, None),
    ("gw-leading-zero-022", _json(gateway("022")), K.TRANSIENT, None),
    ("gw-single-zero", _json(gateway("0")), K.TRANSIENT, None),
    ("gw-empty-header", _json(gateway(None)), K.UNKNOWN, None),
    ("empty-object", _json({}), K.UNKNOWN, None),
    ("list", _json([]), K.UNKNOWN, None),
    ("html", _text(_HTML), K.UNKNOWN, None),
    ("text-partial", _text("Unauthorized key"), K.UNKNOWN, None),
    ("text-lowercase", _text("unauthorized"), K.UNKNOWN, None),
    ("empty-text", _text(""), K.UNKNOWN, None),
]

# 이슈의 「오류 판정 순서」 표의 행 → 그 행을 잠그는 본문의 변형.
_ISSUE_ROWS: dict[str, tuple[str, ...]] = {
    "성공 HTTP + 00": ("gw-00", "legacy-00"),
    "20 + SERVICE_KEY_IS_NULL, 30 미등록, 31 만료, Unauthorized": (
        "gw-20-null",
        "gw-30",
        "gw-31",
        "legacy-30",
        "legacy-31",
        "text-unauthorized",
        "gw-nocode-not-registered",
        "gw-nocode-unauthorized",
    ),
    "20 + PERMISSION_DENIED / SERVICE_ACCESS_DENIED_ERROR, Forbidden": (
        "gw-20-permission",
        "gw-20-access",
        "gw-20-bare",
        "text-forbidden",
    ),
    "22 / API token quota exceeded": ("gw-22", "legacy-22", "text-quota"),
    "23 / API rate limit exceeded": ("gw-23", "text-rate"),
    "10, 12 / API not found, 29": (
        "gw-10",
        "gw-12",
        "text-api-not-found",
        "gw-29",
        "legacy-29",
    ),
    "01, 05, 백엔드 전달·수신 오류": (
        "gw-01",
        "gw-05",
        "text-forwarding",
        "text-receiving",
    ),
    "04 HTTP 오류": ("gw-04", "legacy-04"),
    "99 / Unexpected error": ("gw-99", "text-unexpected"),
}

_CASES = [
    (b_id, status, body, on_success, on_error)
    for b_id, body, on_success, on_error in _BODIES
    for status in _STATUSES
]


def _status_kind(status: int) -> ResponseKind:
    return K.BAD_REQUEST if status in _NON_RETRYABLE else K.TRANSIENT


@pytest.mark.parametrize(
    ("status", "body", "on_success", "on_error"),
    [c[1:] for c in _CASES],
    ids=[f"{c[0]}-{c[1]}" for c in _CASES],
)
def test_matrix(
    status: int,
    body: tuple[Any, str],
    on_success: ResponseKind,
    on_error: ResponseKind | None,
) -> None:
    payload, text = body
    decision = classify_response(status, payload, text if status >= 400 else None)
    if status < 400:
        expected, from_body = on_success, True
    elif on_error is None:
        expected, from_body = _status_kind(status), False
    else:
        expected, from_body = on_error, True
    assert (decision.kind, decision.from_body) == (expected, from_body)
    assert decision.status == status


def test_matrix_size() -> None:
    assert len(_BODIES) == 47
    assert len(_CASES) == 470
    assert len({b for b, *_ in _BODIES}) == len(_BODIES)


def test_issue_rows_cover_bodies() -> None:
    """아홉 행이 모두 있고, 행이 가리키는 변형은 행렬에 있다."""
    assert len(_ISSUE_ROWS) == 9
    known = {b for b, *_ in _BODIES}
    for ids in _ISSUE_ROWS.values():
        assert set(ids) <= known


_ACTIONS = {
    K.OK: ErrorAction.OK,
    K.AUTH: ErrorAction.CRITICAL,
    K.PERMISSION: ErrorAction.CRITICAL,
    K.DAILY_LIMIT: ErrorAction.DAILY_LIMIT,
    K.RATE_LIMIT: ErrorAction.RETRY,
    K.BAD_REQUEST: ErrorAction.SKIP,
    K.TRANSIENT: ErrorAction.RETRY,
    K.UNKNOWN: ErrorAction.RETRY_ONCE,
}


@pytest.mark.parametrize("kind", list(ResponseKind))
def test_kind_action(kind: ResponseKind) -> None:
    decision = ResponseDecision(kind, None, None, "", 200, True)
    assert decision.action == _ACTIONS[kind]


@pytest.mark.parametrize(
    ("code", "action"),
    [
        ("00", ErrorAction.OK),
        ("01", ErrorAction.RETRY),
        ("04", ErrorAction.RETRY),
        ("05", ErrorAction.RETRY),
        ("10", ErrorAction.SKIP),
        ("12", ErrorAction.SKIP),
        ("20", ErrorAction.SKIP),
        ("22", ErrorAction.DAILY_LIMIT),
        ("23", ErrorAction.RETRY),
        ("29", ErrorAction.SKIP),
        ("30", ErrorAction.CRITICAL),
        ("31", ErrorAction.CRITICAL),
        ("32", ErrorAction.SKIP),
        ("99", ErrorAction.RETRY_ONCE),
        ("55", ErrorAction.RETRY),
    ],
)
def test_classify_error_is_derived_from_kinds(code: str, action: ErrorAction) -> None:
    """기존 형식의 숫자 코드 분류(레거시 20·32는 SKIP 그대로)."""
    assert classify_error(code) == action


def test_code_keeps_leading_zero() -> None:
    assert classify_response(200, gateway("022"), None).code == "022"
    assert classify_response(200, legacy("01"), None).code == "01"


def test_gateway_message_prefers_auth_msg() -> None:
    decision = classify_response(
        403, gateway("30", "SERVICE_KEY_IS_NOT_REGISTERED_ERROR", "등록되지 않은"), "x"
    )
    assert (decision.code, decision.name, decision.message) == (
        "30",
        "SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
        "등록되지 않은",
    )


@pytest.mark.parametrize(
    "payload",
    [{"response": []}, {"response": {"header": None}}],
    ids=["response-list", "header-null"],
)
def test_success_nested_shape_raises_error_status_does_not(payload: dict) -> None:
    """성공 상태의 안쪽 모양은 지금처럼 예외(#2906 범위 밖), 오류 상태는 HTTP 정책."""
    with pytest.raises(AttributeError):
        classify_response(200, payload, None)
    decision = classify_response(403, payload, "{}")
    assert (decision.kind, decision.from_body) == (K.BAD_REQUEST, False)
