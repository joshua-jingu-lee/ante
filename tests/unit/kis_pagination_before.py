"""연속 조회의 고치기 전의 함수의 사본과 전후 비교의 실행기 (#3921).

사본은 제품의 상수와 도우미를 가져오지 않는다 — 다음 쪽의 표시, 최대 쪽의 수,
연속 키의 판정, 해석 오류를 값으로 옮겼다. 제품을 고칠 때 사본을 따라 고치지 않는다.
세션과 응답은 모두 가짜이고 값도 가짜다.
"""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from ante.broker.kis import KISBaseAdapter, KISDomesticAdapter
from ante.core.clock import use_clock
from tests.unit.test_kis_undecodable_body import _Resp

ROW_KEY = "output1"
URL = "https://example.invalid/uapi/domestic-stock/v1/trading/inquire-balance"
TR_ID = "VTTC8434R"
ACCOUNT_NO = "9988776655"
FK, NK = "ctx_area_fk100", "ctx_area_nk100"
PARAM_FK, PARAM_NK = "CTX_AREA_FK100", "CTX_AREA_NK100"
BASE_PARAMS = {"FAKE": "1", PARAM_FK: "", PARAM_NK: "", "LAST": "2"}

Reply = tuple[dict[str, Any], str] | Exception

_logger_before = logging.getLogger("ante.broker.kis")


def _malformed_before() -> json.JSONDecodeError:
    return json.JSONDecodeError("응답의 출력을 해석하지 못했다", "", 0)


def _cursor_before(value: Any) -> str:
    if not value:
        return ""
    if not isinstance(value, str):
        raise _malformed_before()
    return value.strip()


async def request_paginated_before(
    self: Any,
    method: str,
    url: str,
    tr_id: str,
    base_params: dict[str, str],
    row_key: str,
    *,
    cb_exempt_timeout: bool = False,
) -> list[dict[str, Any]]:
    """고치기 전의 ``_request_paginated``(쪽의 모델의 판정을 안에 풀었다)."""
    rows: list[dict[str, Any]] = []
    params = dict(base_params)
    cont_header = ""

    for page in range(1, 100 + 1):
        body, tr_cont = await self._request_with_cont(
            method,
            url,
            tr_id,
            params=params,
            cont_header=cont_header,
            cb_exempt_timeout=cb_exempt_timeout,
        )
        page_rows = body.get(row_key) or []
        if not isinstance(page_rows, list):
            raise _malformed_before()
        fk = body.get("ctx_area_fk100", "")
        nk = body.get("ctx_area_nk100", "")
        rows.extend(page_rows)

        if tr_cont not in ("F", "M"):
            break

        next_fk = _cursor_before(fk)
        next_nk = _cursor_before(nk)
        if not next_fk and not next_nk:
            _logger_before.warning(
                "KIS 연속조회 cursor 누락 [%s] tr_cont=%s page=%d "
                "(잔여 페이지 누락 가능)",
                tr_id,
                tr_cont,
                page,
            )
            break

        params["CTX_AREA_FK100"] = next_fk
        params["CTX_AREA_NK100"] = next_nk
        cont_header = "N"
    else:
        _logger_before.warning(
            "KIS 연속조회 최대 페이지(%d) 도달 [%s] (잔여 페이지 누락 가능)",
            100,
            tr_id,
        )

    return rows


class AdapterBefore(KISDomesticAdapter):
    """연속 조회만 고치기 전의 사본으로 덮은 국내 어댑터."""

    _request_paginated = request_paginated_before  # type: ignore[assignment]


def make_adapter(
    cls: type[KISDomesticAdapter], *, is_paper: bool = True, **config: Any
) -> KISDomesticAdapter:
    """가짜 값으로 만든 어댑터(재시도의 대기는 0초)."""
    return cls(
        config={
            "app_key": "fake-key",
            "app_secret": "fake-secret",
            "account_no": ACCOUNT_NO,
            "is_paper": is_paper,
            "retry.backoff_base_seconds": 0.0,
            **config,
        }
    )


def error_record(exc: Exception) -> dict[str, Any]:
    """오류의 종류와 글과 분류의 값."""
    return {
        "type": type(exc),
        "text": str(exc),
        "error_code": getattr(exc, "error_code", None),
        "status_code": getattr(exc, "status_code", None),
        "retryable": getattr(exc, "retryable", None),
        "cause": type(exc.__cause__),
    }


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[tuple[str, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.name, record.levelname, record.getMessage()))


@contextmanager
def captured_logs() -> Iterator[list[tuple[str, str, str]]]:
    """증권사 모듈의 로그를 DEBUG부터 모은다."""
    logger = logging.getLogger("ante.broker")
    handler = _Records()
    level, propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    try:
        yield handler.lines
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


@dataclass
class Outcome:
    """한 번의 조회의 결과. ``exc``는 견주지 않는다(``error``가 그 내용이다)."""

    value: Any
    error: dict[str, Any] | None
    calls: list[Any]
    logs: list[tuple[str, str, str]]
    extra: dict[str, Any] = field(default_factory=dict)
    exc: Exception | None = field(default=None, compare=False)

    def seen(self) -> str:
        """견주는 글자(1과 True, 인자의 순서까지 가른다)."""
        return repr((self.value, self.error, self.calls, self.logs, self.extra))


async def run_core(
    adapter: KISBaseAdapter,
    replies: list[Reply],
    *,
    base_params: dict[str, str] | None = None,
    options: dict[str, Any] | None = None,
) -> Outcome:
    """``_request_paginated``를 쪽 목록으로 태운다(목록이 끝나면 마지막 쪽)."""
    calls: list[Any] = []

    async def fake(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], str]:
        calls.append(copy.deepcopy((args, sorted(kwargs.items()))))
        if len(calls) > len(replies):
            return {"rt_cd": "0", ROW_KEY: [{"id": "end"}]}, "D"
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    adapter._request_with_cont = fake  # type: ignore[method-assign]
    base = dict(BASE_PARAMS if base_params is None else base_params)
    kept = list(base.items())
    value: Any = None
    caught: Exception | None = None
    with captured_logs() as logs:
        try:
            value = await adapter._request_paginated(
                "GET", URL, TR_ID, base, ROW_KEY, **(options or {})
            )
        except Exception as exc:
            caught = exc
    return Outcome(
        value,
        None if caught is None else error_record(caught),
        calls,
        logs,
        {
            "base_params_kept": list(base.items()) == kept,
            "same_exception": any(caught is reply for reply in replies),
        },
        caught,
    )


class FixedClock:
    """벽시계와 단조 시계가 멈춘 시계."""

    def now(self, tz: tzinfo | None) -> datetime:
        """고정된 순간."""
        return datetime(2026, 5, 29, 3, 0, tzinfo=UTC).astimezone(tz)

    def monotonic(self) -> float:
        """고정된 단조 값."""
        return 1_000.0


@dataclass(frozen=True)
class Wire:
    """세션이 돌려줄 응답 하나(``tr_cont``가 ``None``이면 그 머리말이 없다)."""

    body: dict[str, Any]
    tr_cont: str | None = "D"
    status: int = 200


class WireSession:
    """받은 요청을 글자로 적고 응답을 차례로 돌려주는 가짜 세션."""

    def __init__(self, replies: Callable[[int], Wire | Exception]) -> None:
        self._replies = replies
        self.requests: list[Any] = []

    def get(self, url: str, *, headers: Any, params: Any) -> _Resp:
        """요청의 주소, 머리말, 인자를 순서까지 적는다."""
        self.requests.append((url, list(headers.items()), list(params.items())))
        reply = self._replies(len(self.requests))
        if isinstance(reply, Exception):
            raise reply
        payload = json.dumps(reply.body, ensure_ascii=False).encode()
        resp = _Resp(reply.status, payload, "application/json")
        if reply.tr_cont is not None:
            headers_out = resp.headers.copy()
            headers_out["tr_cont"] = reply.tr_cont
            resp.headers = headers_out  # type: ignore[assignment]
        return resp


async def run_wire(
    cls: type[KISDomesticAdapter],
    replies: Callable[[int], Wire | Exception],
    call: Callable[[Any], Any],
    *,
    is_paper: bool,
    **config: Any,
) -> Outcome:
    """어댑터의 메서드를 가짜 세션으로 태운다(세션과 요청의 창만 가짜다)."""
    adapter = make_adapter(cls, is_paper=is_paper, **config)
    session = WireSession(replies)
    waits = 0

    async def wait() -> None:
        nonlocal waits
        waits += 1

    value: Any = None
    caught: Exception | None = None
    fixed = FixedClock()
    with use_clock(fixed), captured_logs() as logs:
        adapter._session = session
        adapter.access_token = "fake-token"
        adapter.token_expires_at = fixed.now(UTC) + timedelta(hours=12)
        adapter._rate_limit_wait = wait  # type: ignore[method-assign]
        try:
            value = await call(adapter)
        except Exception as exc:
            caught = exc
        breaker = adapter.circuit_breaker
        extra = {
            "rate_limit_waits": waits,
            "failures": breaker.failure_count,
            "breaker": str(breaker.state),
        }
    return Outcome(
        value,
        None if caught is None else error_record(caught),
        session.requests,
        logs,
        extra,
        caught,
    )
