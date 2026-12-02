"""TelegramAdapter — 텔레그램 봇 API 기반 알림."""

from __future__ import annotations

import logging
import math
import re
from typing import Any
from urllib.parse import quote

from ante.core import clock
from ante.notification.base import NotificationAdapter, NotificationLevel

logger = logging.getLogger(__name__)

TELEGRAM_REQUEST_TIMEOUT = 5.0

_BOT_PATH_RE = re.compile(r"/bot\d+(?::|%3[Aa])[^/?#\s'\"]+")

LEVEL_EMOJI = {
    NotificationLevel.CRITICAL: "\U0001f6a8",
    NotificationLevel.ERROR: "\u274c",
    NotificationLevel.WARNING: "\u26a0\ufe0f",
    NotificationLevel.INFO: "\u2139\ufe0f",
}


TELEGRAM_SECRET_ATTR = "_telegram_secret"

_FILTER_FAILURE_MESSAGE = "텔레그램 로그 가림 실패 — 원본 메시지와 예외를 버렸다"

_EXC_FORMATTER = logging.Formatter()


def _encoded_token_re(token: str) -> re.Pattern[str]:
    """퍼센트 인코딩 부분만 대소문자를 무시하는, 인코딩된 토큰의 정규식."""
    parts = re.split(r"(%[0-9A-F]{2})", quote(token, safe=""))
    return re.compile(
        "".join(
            f"(?i:{re.escape(part)})" if i % 2 else re.escape(part)
            for i, part in enumerate(parts)
        )
    )


def _redact(text: str, token: object) -> str:
    """주소 꼴의 봇 토큰과, 주어지면 원본·인코딩된 토큰을 가린다."""
    text = _BOT_PATH_RE.sub("/bot***", text)
    if isinstance(token, str) and token:
        text = _encoded_token_re(token).sub("***", text.replace(token, "***"))
    return text


def describe_telegram_error(exc: BaseException, token: str) -> str:
    """텔레그램 요청 예외를 봇 토큰을 가린 "종류: 메시지" 문자열로 설명한다."""
    message = _redact(str(exc), token)
    name = type(exc).__name__
    return f"{name}: {message}" if message else name


class TelegramLogRedactFilter(logging.Filter):
    """텔레그램 모듈 로그의 메시지와 트레이스백에서 봇 토큰을 가린다."""

    def filter(self, record: logging.LogRecord) -> bool:
        """가린 결과가 원문과 다른 메시지·예외만 가린 텍스트로 바꿔 통과시킨다."""
        token = record.__dict__.pop(TELEGRAM_SECRET_ATTR, "")
        try:
            message = record.getMessage()
            redacted = _redact(message, token)
            if redacted != message:
                record.msg = redacted
                record.args = None
            if record.exc_info and record.exc_info[1] is not None:
                text = _EXC_FORMATTER.formatException(record.exc_info)
                redacted = _redact(text, token)
                if redacted != text:
                    record.exc_text = redacted
                    record.exc_info = None
            elif record.exc_text:
                record.exc_text = _redact(record.exc_text, token)
        except (TypeError, ValueError, LookupError, AttributeError, RuntimeError):
            record.msg = _FILTER_FAILURE_MESSAGE
            record.args = None
            record.exc_text = None
            record.exc_info = None
        return True


logger.addFilter(TelegramLogRedactFilter())

_PARSE_ERROR_MARK = "can't parse entities"


def _retry_after(params: object) -> float | None:
    """``parameters.retry_after``가 양의 유한 숫자(bool 제외)이면 그 초, 아니면 None."""
    if not isinstance(params, dict):
        return None
    value = params.get("retry_after")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _failure_info(body: object) -> tuple[str, object, float | None]:
    """응답 본문에서 오류 설명, 로그용 retry_after 원값, 대기할 초를 꺼낸다."""
    if not isinstance(body, dict):
        return "", None, None
    description = body.get("description")
    params = body.get("parameters")
    raw = params.get("retry_after") if isinstance(params, dict) else None
    text = description if isinstance(description, str) else ""
    return text, raw, _retry_after(params)


def _is_parse_error(status: int, parse_mode: str, description: str) -> bool:
    """``parse_mode``를 붙여 보낸 요청이 서식 오류로 거절됐는지 판정한다."""
    return (
        status == 400 and bool(parse_mode) and _PARSE_ERROR_MARK in description.lower()
    )


async def _read_body(resp: Any) -> object:
    """응답 본문을 JSON으로 읽고, JSON이 아니면 None을 돌려준다."""
    try:
        return await resp.json(content_type=None)
    except (ValueError, TypeError):
        return None


def log_failure_response(
    log: logging.Logger, label: str, status: int, body: object, token: str
) -> None:
    """실패 응답의 상태·오류 설명·retry_after 원값을 봇 토큰을 가려 경고로 남긴다."""
    description, raw, _wait = _failure_info(body)
    message = "%s: status=%d, 설명=%s"
    args: list[object] = [label, status, description]
    if raw is not None:
        message += ", retry_after=%s"
        args.append(raw)
    log.warning(message, *args, extra={TELEGRAM_SECRET_ATTR: token})


class TelegramAdapter(NotificationAdapter):
    """텔레그램 봇 API 기반 알림."""

    def __init__(self, bot_token: str, chat_id: str) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._api_base = f"https://api.telegram.org/bot{bot_token}"
        self._resume_at: float | None = None

    @property
    def resume_at(self) -> float | None:
        """속도 제한(429)이 알린 sendMessage 재개 시각.

        ``ante.core.clock.monotonic()`` 기준이며, 429와 양의 ``retry_after``를
        받은 적이 없으면 None이다. 이 시각 전의 알림 전송은 요청 없이 False를
        돌려준다.
        """
        return self._resume_at

    async def send(self, level: NotificationLevel, message: str) -> bool:
        """알림 발송."""
        emoji = LEVEL_EMOJI.get(level, "\U0001f4cc")
        text = f"{emoji} [{level.value.upper()}] {message}"
        return await self._send_message(text)

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """서식이 있는 알림 발송."""
        emoji = LEVEL_EMOJI.get(level, "\U0001f4cc")
        parts = [f"{emoji} *{title}*", body]
        if metadata:
            details = "\n".join(f"  `{k}`: {v}" for k, v in metadata.items())
            parts.append(f"\n{details}")
        text = "\n".join(parts)
        return await self._send_message(text, parse_mode="Markdown")

    async def send_with_buttons(
        self,
        level: NotificationLevel,
        message: str,
        buttons: list[list[dict[str, Any]]],
    ) -> bool:
        """인라인 버튼이 포함된 알림 발송.

        Args:
            level: 알림 레벨.
            message: 메시지 본문.
            buttons: 인라인 키보드 버튼 행 목록.
                [[{"text": "승인", "callback_data": "approve:id"}, ...], ...]
        """
        emoji = LEVEL_EMOJI.get(level, "\U0001f4cc")
        text = f"{emoji} {message}"
        reply_markup = {
            "inline_keyboard": buttons,
        }
        return await self._send_message(
            text, parse_mode="Markdown", reply_markup=reply_markup
        )

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
    ) -> bool:
        """answerCallbackQuery API 호출 (버튼 로딩 해제)."""
        try:
            import aiohttp
        except ImportError:
            return False

        url = f"{self._api_base}/answerCallbackQuery"
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=TELEGRAM_REQUEST_TIMEOUT)
            ) as session:
                async with session.post(url, json=payload) as resp:
                    if resp.status == 200:
                        return True
                    log_failure_response(
                        logger,
                        "텔레그램 answerCallbackQuery 실패",
                        resp.status,
                        await _read_body(resp),
                        self._bot_token,
                    )
                    return False
        except Exception as e:
            logger.warning(
                "answerCallbackQuery 오류: %s",
                describe_telegram_error(e, self._bot_token),
            )
            return False

    async def _send_message(
        self,
        text: str,
        parse_mode: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """텔레그램 sendMessage API 호출."""
        try:
            import aiohttp
        except ImportError:
            logger.error(
                "aiohttp가 설치되지 않았습니다. pip install aiohttp로 설치하세요."
            )
            return False

        title = text.split("\n", 1)[0][:80]
        if self._waiting(title):
            return False

        url = f"{self._api_base}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": text,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup

        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=TELEGRAM_REQUEST_TIMEOUT)
            ) as session:
                async with session.post(url, json=payload) as resp:
                    if resp.status == 200:
                        return True
                    status = resp.status
                    body = await _read_body(resp)
        except Exception as e:
            logger.error(
                "텔레그램 발송 오류: %s, 알림=%s",
                describe_telegram_error(e, self._bot_token),
                title,
            )
            return False
        description = self._record_failure(status, body, title)
        if _is_parse_error(status, parse_mode, description):
            return await self._send_message(text, reply_markup=reply_markup)
        return False

    def _waiting(self, title: str) -> bool:
        """속도 제한 대기 시각 전이면 경고를 남기고 True를 돌려준다."""
        resume_at = self._resume_at
        if resume_at is None:
            return False
        now = clock.monotonic()
        if not now < resume_at:
            return False
        logger.warning(
            "텔레그램 속도 제한 대기 중 — 요청하지 않음: 남은 %.1f초, 알림=%s",
            resume_at - now,
            title,
        )
        return True

    def _record_failure(self, status: int, body: object, title: str) -> str:
        """실패 응답을 로그로 남기고 429면 대기 시각을 기록해 오류 설명을 돌려준다."""
        description, raw, wait = _failure_info(body)
        if status == 429 and wait is not None:
            self._resume_at = clock.monotonic() + wait
        message = "텔레그램 발송 실패: status=%d, 알림=%s, 설명=%s"
        args: list[object] = [status, title, description]
        if raw is not None:
            message += ", retry_after=%s"
            args.append(raw)
        logger.warning(message, *args, extra={TELEGRAM_SECRET_ATTR: self._bot_token})
        return description
