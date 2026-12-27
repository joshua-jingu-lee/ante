"""금액의 글. 통화의 코드를 받아 단위와 소수 자리를 정한다."""

from __future__ import annotations


def money(value: float, currency: str, *, signed: bool = False) -> str:
    """단위를 붙인 금액. 원화는 ``1,235원``, 달러는 ``-$1,234.50`` 이다.

    그 밖의 통화는 정수 뒤에 코드를 붙인다. ``signed`` 면 양수에도 부호가 붙는다.
    """
    sign = "+" if signed else ""
    if currency == "USD":
        digits = f"{value:{sign},.2f}"
        cut = 1 if digits[0] in "+-" else 0
        return f"{digits[:cut]}${digits[cut:]}"
    unit = "원" if currency == "KRW" else currency
    return f"{value:{sign},.0f}{unit}"


def plain_money(value: float, currency: str) -> str:
    """단위 없이 숫자만 보이던 자리의 금액. 원화면 숫자만, 그 밖이면 ``money`` 다."""
    return f"{value:,.0f}" if currency == "KRW" else money(value, currency)
