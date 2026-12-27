"""금액의 글의 표 (#3920). 스펙: ``docs/specs/core/core.md`` 의 「금액의 표시」."""

from __future__ import annotations

import math

import pytest

from ante.core.money import money, plain_money

DOLLARS = {
    0.0: "$0.00",
    0.4: "$0.40",
    12.34: "$12.34",
    -99.99: "-$99.99",
    1234567.891: "$1,234,567.89",
    0.1234: "$0.12",
    -0.001: "-$0.00",
    10_000: "$10,000.00",
}
WON = {
    0.0: "0원",
    0.5: "0원",
    1.5: "2원",
    -0.4: "-0원",
    1234567.5: "1,234,568원",
    -1234567.0: "-1,234,567원",
    10_000: "10,000원",
}


@pytest.mark.parametrize(("value", "text"), DOLLARS.items())
def test_dollars(value: float, text: str) -> None:
    assert money(value, "USD") == plain_money(value, "USD") == text


def test_the_dollar_sign_of_the_odd_values() -> None:
    assert money(-0.0, "USD") == plain_money(-0.0, "USD") == "-$0.00"
    assert money(math.nan, "USD") == "$nan"
    assert money(-math.inf, "USD") == "-$inf"


@pytest.mark.parametrize(("value", "text"), WON.items())
def test_won(value: float, text: str) -> None:
    assert money(value, "KRW") == text
    assert plain_money(value, "KRW") == text.removesuffix("원")


def test_a_plus_sign_is_given_only_when_asked() -> None:
    assert money(12.34, "USD", signed=True) == "+$12.34"
    assert money(-12.34, "USD", signed=True) == "-$12.34"
    assert money(12.34, "KRW", signed=True) == "+12원"
    assert money(-12.34, "KRW", signed=True) == "-12원"


def test_another_currency_keeps_its_code() -> None:
    assert money(1234.5, "EUR") == plain_money(1234.5, "EUR") == "1,234EUR"
    assert money(1234.5, "EUR", signed=True) == "+1,234EUR"


@pytest.mark.parametrize(
    ("value", "currency", "text"),
    [
        (1250000.0, "KRW", "+1,250,000원"),
        (-500000.0, "KRW", "-500,000원"),
        (0.0, "KRW", "+0원"),
        (1234.56, "USD", "+$1,234.56"),
        (-99.99, "USD", "-$99.99"),
        (100.0, "EUR", "+100EUR"),
    ],
)
def test_the_signed_texts_of_the_daily_report(
    value: float, currency: str, text: str
) -> None:
    """일일 요약의 옛 함수가 내던 글이다."""
    assert money(value, currency, signed=True) == text
