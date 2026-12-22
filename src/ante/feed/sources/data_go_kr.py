"""data.go.kr 주식시세 API 소스 어댑터."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

import aiohttp

from ante.feed.config import KEY_CHECK_FORMAT_UNKNOWN
from ante.feed.sources.base import (
    RateLimiter,
    describe_source_error,
    describe_unreadable_response,
    redact_source_text,
)

logger = logging.getLogger(__name__)


BASE_URL = (
    "https://apis.data.go.kr/1160100/GetStockSecuritiesInfoService_V3"
    "/getStockPriceInfo_V3"
)
TPS_LIMIT = 25.0
DAILY_LIMIT = 10_000
NUM_OF_ROWS = 1000
REQUEST_TIMEOUT = 30

_NON_RETRYABLE_HTTP_STATUS = frozenset({400, 401, 403, 404, 422})
_PERMISSION_HINT = "활용신청 승인과 접근 권한을 확인한다"


class ErrorAction(StrEnum):
    """API 에러 코드에 따른 행동 분류."""

    OK = "ok"
    RETRY = "retry"
    RETRY_ONCE = "retry_once"
    SKIP = "skip"
    DAILY_LIMIT = "daily_limit"
    CRITICAL = "critical"


class ResponseKind(StrEnum):
    """응답 판정의 종류."""

    OK = "ok"
    AUTH = "auth"
    PERMISSION = "permission"
    DAILY_LIMIT = "daily_limit"
    RATE_LIMIT = "rate_limit"
    BAD_REQUEST = "bad_request"
    TRANSIENT = "transient"
    UNKNOWN = "unknown"


KIND_ACTIONS: dict[ResponseKind, ErrorAction] = {
    ResponseKind.OK: ErrorAction.OK,
    ResponseKind.AUTH: ErrorAction.CRITICAL,
    ResponseKind.PERMISSION: ErrorAction.CRITICAL,
    ResponseKind.DAILY_LIMIT: ErrorAction.DAILY_LIMIT,
    ResponseKind.RATE_LIMIT: ErrorAction.RETRY,
    ResponseKind.BAD_REQUEST: ErrorAction.SKIP,
    ResponseKind.TRANSIENT: ErrorAction.RETRY,
    ResponseKind.UNKNOWN: ErrorAction.RETRY_ONCE,
}

CODE_KINDS: dict[str, ResponseKind] = {
    "00": ResponseKind.OK,
    "01": ResponseKind.TRANSIENT,
    "05": ResponseKind.TRANSIENT,
    "10": ResponseKind.BAD_REQUEST,
    "12": ResponseKind.BAD_REQUEST,
    "20": ResponseKind.BAD_REQUEST,
    "22": ResponseKind.DAILY_LIMIT,
    "23": ResponseKind.RATE_LIMIT,
    "29": ResponseKind.BAD_REQUEST,
    "30": ResponseKind.AUTH,
    "31": ResponseKind.AUTH,
    "32": ResponseKind.BAD_REQUEST,
    "99": ResponseKind.UNKNOWN,
}

STATUS_DEFINED_CODES = frozenset({"04"})

GATEWAY_NULL_KEY_NAME = "SERVICE_KEY_IS_NULL"

NAME_KINDS: dict[str, ResponseKind] = {
    GATEWAY_NULL_KEY_NAME: ResponseKind.AUTH,
    "SERVICE_KEY_IS_NOT_REGISTERED_ERROR": ResponseKind.AUTH,
    "DEADLINE_HAS_EXPIRED_ERROR": ResponseKind.AUTH,
    "PERMISSION_DENIED": ResponseKind.PERMISSION,
    "SERVICE_ACCESS_DENIED_ERROR": ResponseKind.PERMISSION,
    "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR": ResponseKind.DAILY_LIMIT,
    "INVALID_REQUEST_PARAMETER_ERROR": ResponseKind.BAD_REQUEST,
    "NO_OPENAPI_SERVICE_ERROR": ResponseKind.BAD_REQUEST,
    "UNREGISTERED_IP_ERROR": ResponseKind.BAD_REQUEST,
    "APPLICATION_ERROR": ResponseKind.TRANSIENT,
    "UNKNOWN_ERROR": ResponseKind.UNKNOWN,
}

GUIDE_MESSAGE_KINDS: dict[str, ResponseKind] = {
    "Unauthorized": ResponseKind.AUTH,
    "Forbidden": ResponseKind.PERMISSION,
    "API token quota exceeded": ResponseKind.DAILY_LIMIT,
    "API rate limit exceeded": ResponseKind.RATE_LIMIT,
    "API not found": ResponseKind.BAD_REQUEST,
    "Error forwarding request to backend server": ResponseKind.TRANSIENT,
    "Error receiving response from backend server": ResponseKind.TRANSIENT,
    "Unexpected error": ResponseKind.UNKNOWN,
}

_MISSING = object()


def classify_error(result_code: str) -> ErrorAction:
    """resultCode를 행동으로 분류한다."""
    return KIND_ACTIONS[CODE_KINDS.get(result_code, ResponseKind.TRANSIENT)]


@dataclass(frozen=True)
class ResponseDecision:
    """응답 판정. ``from_body`` 가 False면 HTTP 상태로만 정했다."""

    kind: ResponseKind
    code: str | None
    name: str | None
    message: str
    status: int
    from_body: bool

    @property
    def action(self) -> ErrorAction:
        """판정의 종류에서 끌어낸 행동."""
        return KIND_ACTIONS[self.kind]


@dataclass(frozen=True)
class _Fields:
    """본문에서 읽은 코드·오류명·메시지."""

    code: str | None
    name: str | None
    message: str
    gateway: bool


def _optional_str(header: dict[str, Any], key: str) -> str | None:
    """키가 없으면 None, 있으면 문자열로 바꾼 값."""
    value = header.get(key, _MISSING)
    return None if value is _MISSING else str(value)


def _gateway_fields(payload: dict[str, Any]) -> _Fields | None:
    """게이트웨이 형식(``OpenAPI_ServiceResponse.cmmMsgHeader``)을 읽는다."""
    wrapper = payload.get("OpenAPI_ServiceResponse")
    header = wrapper.get("cmmMsgHeader") if isinstance(wrapper, dict) else None
    if not isinstance(header, dict):
        return None
    name = _optional_str(header, "errMsg")
    message = _optional_str(header, "returnAuthMsg") or name or ""
    return _Fields(_optional_str(header, "returnReasonCode"), name, message, True)


def _legacy_fields(payload: dict[str, Any], strict: bool) -> _Fields | None:
    """기존 형식(``response.header``)을 읽는다. strict면 모양이 다를 때 예외다."""
    if strict:
        header = payload.get("response", {}).get("header", {})
    else:
        response = payload.get("response")
        header = response.get("header") if isinstance(response, dict) else None
        if not isinstance(header, dict):
            return None
    code = _optional_str(header, "resultCode")
    return _Fields(code, None, str(header.get("resultMsg", "UNKNOWN")), False)


def _kind_of_code(fields: _Fields) -> ResponseKind | None:
    """코드의 종류. 게이트웨이의 ``20`` 은 누락이면 인증, 그 밖은 권한이다."""
    if fields.gateway and fields.code == "20":
        if fields.name == GATEWAY_NULL_KEY_NAME:
            return ResponseKind.AUTH
        return ResponseKind.PERMISSION
    return CODE_KINDS.get(fields.code or "")


def _kind_of_words(*words: str | None) -> ResponseKind | None:
    """알려진 오류명이나 가이드 메시지와 완전히 같은 낱말의 종류."""
    for word in words:
        if word is None:
            continue
        kind = NAME_KINDS.get(word) or GUIDE_MESSAGE_KINDS.get(word)
        if kind is not None:
            return kind
    return None


def _from_status(status: int) -> ResponseDecision:
    """분류할 본문이 없을 때 HTTP 상태로 정한 판정."""
    kind = (
        ResponseKind.BAD_REQUEST
        if status in _NON_RETRYABLE_HTTP_STATUS
        else ResponseKind.TRANSIENT
    )
    return ResponseDecision(kind, None, None, f"HTTP {status}", status, False)


def _from_fields(fields: _Fields, status: int) -> ResponseDecision | None:
    """본문의 칸으로 정한 판정(정하지 못하면 None)."""
    success = status < 400
    code = fields.code
    kind: ResponseKind | None
    if code is None:
        kind = _kind_of_words(fields.name, fields.message)
        if kind is None and success:
            return ResponseDecision(
                ResponseKind.UNKNOWN, "99", fields.name, fields.message, status, True
            )
    elif code in STATUS_DEFINED_CODES:
        kind = ResponseKind.TRANSIENT if success else None
    else:
        kind = _kind_of_code(fields)
        if kind is None and success:
            kind = ResponseKind.TRANSIENT
        if kind is ResponseKind.OK and not success:
            kind = None
    if kind is None:
        return None
    return ResponseDecision(kind, code, fields.name, fields.message, status, True)


def classify_response(status: int, payload: Any, text: str | None) -> ResponseDecision:
    """HTTP 상태와 본문으로 응답을 판정한다(수집과 키 검증이 함께 쓴다).

    본문에 게이트웨이 형식이 있으면 그 칸만, 없으면 기존 형식의 칸을 읽는다.
    코드가 있으면 코드로, 없으면 알려진 오류명·가이드 메시지의 완전 일치로
    정한다. 오류 상태에서는 본문 전체(앞뒤 공백 제외)의 완전 일치도 본다.
    오류 상태의 ``00`` 과 표에 없는 코드, 분류할 수 없는 본문은 HTTP 상태로
    정한다.
    성공 상태의 기존 형식에서 ``response``·``header`` 가 객체가 아니면 예외다.
    """
    success = status < 400
    if isinstance(payload, dict):
        fields = _gateway_fields(payload) or _legacy_fields(payload, strict=success)
        decided = _from_fields(fields, status) if fields is not None else None
        if decided is not None:
            return decided
    elif success:
        message = f"객체가 아닌 응답: {type(payload).__name__}"
        return ResponseDecision(ResponseKind.UNKNOWN, "99", None, message, status, True)
    if not success and text is not None:
        stripped = text.strip()
        kind = GUIDE_MESSAGE_KINDS.get(stripped)
        if kind is not None:
            return ResponseDecision(kind, None, None, stripped, status, True)
    return _from_status(status)


@dataclass(frozen=True)
class _HttpFailure:
    """오류 상태의 응답: 상태, 해석한 본문, 원문, ``raise_for_status`` 와 같은 예외."""

    status: int
    payload: Any
    text: str | None
    error: aiohttp.ClientResponseError


class DataGoKrError(Exception):
    """data.go.kr API 에러 기본 예외."""

    pass


class DailyLimitExceededError(DataGoKrError):
    """일일 호출 한도 초과."""

    pass


class CriticalApiError(DataGoKrError):
    """서비스키 미등록/만료 등 복구 불가능 에러."""

    pass


class DataGoKrSource:
    """data.go.kr 주식시세 API 소스 어댑터.

    fetch_by_date(date)로 해당 날짜 전 종목 데이터를 수집한다.
    페이지네이션, Rate Limiting, 에러 코드 처리를 담당한다.
    """

    def __init__(
        self,
        api_key: str,
        rate_limiter: RateLimiter | None = None,
        session: aiohttp.ClientSession | None = None,
        *,
        max_retries: int = 3,
        base_url: str = BASE_URL,
    ) -> None:
        """DataGoKrSource를 초기화한다.

        Args:
            api_key: data.go.kr 공공데이터포털 서비스키 (디코딩된 원본).
            rate_limiter: Rate Limiter 인스턴스. None이면 기본값 생성.
            session: aiohttp 세션. None이면 fetch 시 생성.
            max_retries: 최대 재시도 횟수.
            base_url: API 엔드포인트 URL.
        """
        self._api_key = api_key
        self._rate_limiter = rate_limiter or RateLimiter(
            tps_limit=TPS_LIMIT, daily_limit=DAILY_LIMIT
        )
        self._session = session
        self._max_retries = max_retries
        self._base_url = base_url

    @property
    def rate_limiter(self) -> RateLimiter:
        """Rate Limiter 인스턴스."""
        return self._rate_limiter

    async def fetch(self, date: str, **kwargs: Any) -> list[dict[str, Any]]:
        """DataSource 프로토콜 구현. fetch_by_date에 위임한다.

        Args:
            date: 수집 대상 날짜 (YYYY-MM-DD 형식).
            **kwargs: 미사용.

        Returns:
            수집된 레코드 딕셔너리 목록.
        """
        return await self.fetch_by_date(date)

    async def fetch_by_date(self, date: str) -> list[dict[str, Any]]:
        """해당 날짜 전 종목 데이터를 수집한다.

        Args:
            date: 수집 대상 날짜 (YYYY-MM-DD 형식).

        Raises:
            DailyLimitExceededError: 일일 한도 초과 시.
            CriticalApiError: 서비스키 미등록/만료 등 복구 불가능 에러.
            DataGoKrError: 빈 페이지인데 totalCount 미달(부분 수집) 시.
        """
        bas_dt = date.replace("-", "")
        all_items: list[dict[str, Any]] = []
        page_no = 1

        own_session = self._session is None
        session = self._session or aiohttp.ClientSession()

        try:
            while True:
                if self._rate_limiter.is_daily_limit_reached():
                    msg = (
                        f"일일 한도 90% 도달 "
                        f"({self._rate_limiter.daily_count}/{DAILY_LIMIT})"
                    )
                    logger.critical(msg)
                    raise DailyLimitExceededError(msg)

                items, total_count = await self._fetch_page(session, bas_dt, page_no)
                all_items.extend(items)

                logger.debug(
                    "data.go.kr 수집: date=%s page=%d items=%d total=%d",
                    date,
                    page_no,
                    len(items),
                    total_count,
                )

                if len(all_items) >= total_count:
                    break
                if len(items) == 0:
                    msg = (
                        f"부분 수집 감지: date={date} "
                        f"collected={len(all_items)} total={total_count} "
                        f"(page={page_no} 빈 페이지)"
                    )
                    logger.error(msg)
                    raise DataGoKrError(msg)

                page_no += 1
        finally:
            if own_session:
                await session.close()

        logger.info("data.go.kr 수집 완료: date=%s records=%d", date, len(all_items))
        return all_items

    async def validate_credentials(self) -> tuple[bool | None, str | None]:
        """서비스키 유효성을 경량 요청 1회로 검증한다.

        인증·권한 실패만 False다. 그 밖의 오류 상태와 네트워크 예외·타임아웃,
        해석할 수 없거나 객체가 아닌 성공 응답은 unknown으로 흡수하며 예외를
        전파하지 않는다. config check가 오프라인에서도 graceful하게 동작한다.

        Returns:
            (valid, reason) 튜플. valid는 True/False/None.
        """
        params = {
            "serviceKey": self._api_key,
            "numOfRows": "1",
            "pageNo": "1",
            "resultType": "json",
            "basDt": "20240102",
        }

        own_session = self._session is None
        session = self._session or aiohttp.ClientSession()

        try:
            await self._rate_limiter.acquire()
            self._rate_limiter.increment_daily()
            data, decode_error = await self._request_decoded(session, params)
        except (TimeoutError, aiohttp.ClientError) as exc:
            return self._key_check_network(exc)
        finally:
            if own_session:
                await session.close()

        if isinstance(data, _HttpFailure):
            decision = classify_response(data.status, data.payload, data.text)
            if decision.from_body and decision.action == ErrorAction.CRITICAL:
                return False, self._key_failure(decision)
            return self._key_check_network(data.error)

        unreadable = describe_unreadable_response(data, decode_error)
        if unreadable is not None:
            logger.info("data.go.kr 키 검증 불가 (응답 형식): %s", unreadable)
            return None, f"{KEY_CHECK_FORMAT_UNKNOWN}: {unreadable}"

        decision = classify_response(200, data, None)
        if decision.action == ErrorAction.CRITICAL:
            return False, self._key_failure(decision)
        return True, None

    def _key_check_network(self, exc: BaseException) -> tuple[None, str]:
        """네트워크 예외·오류 상태를 「검증 불가 (네트워크)」로 바꾼다."""
        reason = describe_source_error(exc, self._api_key)
        logger.info("data.go.kr 키 검증 불가 (네트워크): %s", reason)
        return None, f"검증 불가 (네트워크): {reason}"

    def _key_failure(self, decision: ResponseDecision) -> str:
        """키 검증의 인증·권한 실패 사유."""
        label, message = self._redacted(decision)
        if decision.kind is ResponseKind.PERMISSION:
            return f"권한 거부 ({label}): {message}. {_PERMISSION_HINT}"
        return f"인증 실패 ({label}): {message}"

    def _redacted(self, decision: ResponseDecision) -> tuple[str, str]:
        """판정의 꼬리표(코드·오류명)와 메시지를 키를 가려 돌려준다."""
        parts = [
            f"code={redact_source_text(decision.code, self._api_key)}"
            if decision.code is not None
            else None,
            redact_source_text(decision.name, self._api_key)
            if decision.name is not None
            else None,
        ]
        label = ", ".join(p for p in parts if p) or f"status={decision.status}"
        return label, redact_source_text(decision.message, self._api_key)

    async def _fetch_page(
        self,
        session: aiohttp.ClientSession,
        bas_dt: str,
        page_no: int,
    ) -> tuple[list[dict[str, Any]], int]:
        """단일 페이지를 조회한다."""
        params = {
            "serviceKey": self._api_key,
            "numOfRows": str(NUM_OF_ROWS),
            "pageNo": str(page_no),
            "resultType": "json",
            "basDt": bas_dt,
        }

        last_error: Exception | None = None

        for attempt in range(self._max_retries):
            await self._rate_limiter.acquire()
            self._rate_limiter.increment_daily()

            try:
                data, decode_error = await self._request_decoded(session, params)
            except (TimeoutError, aiohttp.ClientError) as exc:
                last_error = exc
                await self._http_retry(exc, attempt, bas_dt, page_no)
                continue

            decision = self._decide(data, decode_error)
            if not decision.from_body and isinstance(data, _HttpFailure):
                last_error = data.error
                await self._http_retry(data.error, attempt, bas_dt, page_no)
                continue

            if decision.kind is ResponseKind.OK:
                return self._extract_page(data)

            last_error = self._stop_or_error(decision)
            action = decision.action
            retry_cap = 1 if action == ErrorAction.RETRY_ONCE else self._max_retries - 1
            if attempt < retry_cap:
                delay = self._backoff_delay(attempt)
                logger.warning(
                    "data.go.kr API 에러 (attempt=%d/%d, %s): %.1f초 후 재시도",
                    attempt + 1,
                    self._max_retries,
                    last_error,
                    delay,
                )
                await asyncio.sleep(delay)
            elif action == ErrorAction.RETRY_ONCE:
                break

        msg = f"data.go.kr 요청 최종 실패: basDt={bas_dt}, pageNo={page_no}"
        logger.error(msg)
        raise DataGoKrError(msg) from last_error

    @staticmethod
    def _decide(data: Any, decode_error: str | None) -> ResponseDecision:
        """응답(또는 오류 상태의 기록)을 판정한다. 디코드 실패는 그 사유를 싣는다."""
        if isinstance(data, _HttpFailure):
            return classify_response(data.status, data.payload, data.text)
        decision = classify_response(200, data, None)
        if decode_error is not None:
            return replace(decision, message=decode_error)
        return decision

    async def _http_retry(
        self, exc: BaseException, attempt: int, bas_dt: str, page_no: int
    ) -> None:
        """HTTP 정책: 400·401·403·404·422는 즉시 실패, 그 밖은 대기 뒤 재시도."""
        if (
            isinstance(exc, aiohttp.ClientResponseError)
            and exc.status in _NON_RETRYABLE_HTTP_STATUS
        ):
            msg = (
                f"재시도 불가 HTTP 에러 (status={exc.status}): "
                f"basDt={bas_dt}, pageNo={page_no}"
            )
            logger.error(msg)
            raise DataGoKrError(msg) from exc
        delay = self._backoff_delay(attempt)
        logger.warning(
            "data.go.kr 요청 실패 (attempt=%d/%d): %s. %.1f초 후 재시도",
            attempt + 1,
            self._max_retries,
            describe_source_error(exc, self._api_key),
            delay,
        )
        await asyncio.sleep(delay)

    def _stop_or_error(self, decision: ResponseDecision) -> DataGoKrError:
        """멈출 판정이면 예외를 내고, 재시도할 판정이면 그 오류를 돌려준다."""
        label, message = self._redacted(decision)
        if decision.kind is ResponseKind.DAILY_LIMIT:
            msg = f"일일 한도 초과: {message}"
            logger.critical(msg)
            raise DailyLimitExceededError(msg)
        if decision.action == ErrorAction.CRITICAL:
            hint = (
                f". {_PERMISSION_HINT}"
                if decision.kind is ResponseKind.PERMISSION
                else ""
            )
            msg = f"복구 불가능 에러 ({label}): {message}{hint}"
            logger.critical(msg)
            raise CriticalApiError(msg)
        if decision.action == ErrorAction.SKIP:
            msg = f"재시도 불가 에러 ({label}): {message}"
            logger.error(msg)
            raise DataGoKrError(msg)
        return DataGoKrError(f"API 에러 ({label}): {message}")

    async def _request_decoded(
        self,
        session: aiohttp.ClientSession,
        params: dict[str, str],
    ) -> tuple[Any, str | None]:
        """요청해 응답을 돌려주고, 본문 디코드 실패는 (None, 사유)로 바꾼다."""
        try:
            data = await asyncio.wait_for(
                self._do_request(session, params),
                timeout=REQUEST_TIMEOUT,
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            return None, redact_source_text(str(exc), self._api_key)[:200]
        return data, None

    async def _do_request(
        self,
        session: aiohttp.ClientSession,
        params: dict[str, str],
    ) -> Any:
        """GET을 보내 2xx는 JSON을, 오류 상태는 본문을 먼저 읽은 기록을 돌려준다."""
        async with session.get(self._base_url, params=params) as resp:
            if resp.status >= 400:
                return await _read_failure(resp)
            return await resp.json(content_type=None)

    def _extract_page(self, data: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        """``_extract_items`` 의 변환 실패 문구에서 API 키를 가린다."""
        try:
            return self._extract_items(data)
        except ValueError as exc:
            message = self._redacted_total_error(data) or str(exc)
            raise ValueError(redact_source_text(message, self._api_key)) from None

    def _redacted_total_error(self, data: dict[str, Any]) -> str | None:
        """가린 totalCount를 다시 변환한 실패 문구(실패하지 않으면 None)."""
        raw = data.get("response", {}).get("body", {}).get("totalCount")
        if not isinstance(raw, str):
            return None
        try:
            int(redact_source_text(raw, self._api_key))
        except ValueError as exc:
            return str(exc)
        return None

    @staticmethod
    def _extract_items(data: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        """응답에서 item 목록과 totalCount를 추출한다."""
        body = data.get("response", {}).get("body", {})
        total_count = int(body.get("totalCount", 0))
        items_wrapper = body.get("items", {})

        if not items_wrapper:
            return [], total_count

        items = items_wrapper.get("item", [])
        if isinstance(items, dict):
            items = [items]

        return items, total_count

    @staticmethod
    def _backoff_delay(attempt: int, base: float = 1.0, cap: float = 60.0) -> float:
        """Exponential Backoff + Full Jitter 대기 시간을 계산한다."""
        return random.uniform(0, min(cap, base * (2**attempt)))


async def _read_failure(resp: aiohttp.ClientResponse) -> _HttpFailure:
    """오류 상태의 본문을 읽어 상태·본문·예외를 담는다(못 읽으면 원문은 None)."""
    error = aiohttp.ClientResponseError(
        resp.request_info,
        resp.history,
        status=resp.status,
        message=resp.reason or "",
        headers=resp.headers,
    )
    try:
        text: str | None = await resp.text()
    except (UnicodeDecodeError, LookupError, aiohttp.ClientError):
        text = None
    payload: Any = None
    if text is not None:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return _HttpFailure(resp.status, payload, text, error)
