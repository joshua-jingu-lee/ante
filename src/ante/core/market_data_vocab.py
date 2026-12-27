r"""Canonical symbol/timeframe vocabulary — 코드 레벨 SSOT."""

from __future__ import annotations

import re

CANONICAL_TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m", "1h", "1d")

TIMEFRAME_SET: frozenset[str] = frozenset(CANONICAL_TIMEFRAMES)

_SYMBOL_SHAPES: dict[str, tuple[re.Pattern[str], str]] = {
    "KRX": (re.compile(r"\A[0-9]{6}\Z"), "6자리 숫자"),
    "US": (
        re.compile(r"\A[A-Z0-9]+(\.[A-Z0-9]+)*\Z"),
        "점으로 이을 수 있는 영문 대문자와 숫자",
    ),
}
"거래소에서 종목의 꼴과 그 설명으로. 여기 없는 거래소의 꼴은 정하지 않았다."

_WHOLE_QUANTITY: frozenset[str] = frozenset({"US"})
"주문의 수량이 정수여야 하는 거래소."


def is_valid_timeframe(value: str) -> bool:
    """``value`` 가 canonical OHLCV bar timeframe 5종 중 하나인지.

    exact-literal 멤버십만 본다. alias(`1min`/`D`/`daily`/`1D`)·
    대소문자 정규화는 수행하지 않는다 — 입력은 canonical 리터럴과
    정확히 일치해야 한다 (core.md ``### Canonical timeframe set``).
    """
    return value in TIMEFRAME_SET


def is_krx_symbol(value: str) -> bool:
    r"""``value`` 가 신규 입력 KRX symbol shape(`^[0-9]{6}$`)인지."""
    return symbol_fits("KRX", value)


def symbol_fits(exchange: str, value: object) -> bool:
    """``value`` 가 그 거래소의 종목의 꼴인지. 꼴을 정하지 않은 거래소면 참이다."""
    if exchange not in _SYMBOL_SHAPES:
        return True
    pattern, _ = _SYMBOL_SHAPES[exchange]
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def symbol_shape(exchange: str) -> str:
    """꼴을 정한 거래소의 종목의 꼴을 설명하는 글."""
    return _SYMBOL_SHAPES[exchange][1]


def quantity_fits(exchange: str, quantity: float) -> bool:
    """유한한 ``quantity`` 가 그 거래소의 주문의 수량인지. ``US`` 만 정수를 요구한다."""
    return exchange not in _WHOLE_QUANTITY or quantity % 1 == 0
