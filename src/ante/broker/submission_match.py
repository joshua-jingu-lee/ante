"""보낸 주문과 증권사의 이력의 행을 견주는 순수한 함수.

규칙의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 6.4절."""

from __future__ import annotations

from dataclasses import dataclass

from ante.core.fill_report import sent_quantity, sent_symbol


@dataclass(frozen=True, slots=True)
class Terms:
    """주문의 조건. 행에서 ``None`` 은 읽지 못한 칸이고, 조건 가격만 없다는 뜻이다.

    보낸 주문에서 ``price`` 가 ``None`` 이면 견주지 않는다(시장가)."""

    date: str | None
    symbol: str | None
    side: str | None
    quantity: float | None
    price: float | None = None
    stop_price: float | None = None


def stop_differs(seen: float, sent: float | None) -> bool:
    """행의 조건 가격이 보낸 값(정수로 자른 값)과 1원 이상 다른지."""
    return sent is None or abs(seen - int(sent)) >= 1


def same_terms(seen: Terms, sent: Terms) -> bool | None:
    """행이 보낸 값과 같은지. 다른 칸은 없고 읽지 못한 칸이 있으면 모름이다."""
    symbol, quantity, stop = seen.symbol, seen.quantity, seen.stop_price
    price, limit = (0.0, 0.0) if sent.price is None else (seen.price, sent.price)
    same = (
        seen.date in (None, sent.date)
        and seen.side in (None, sent.side)
        and (symbol is None or sent_symbol(symbol) == sent_symbol(sent.symbol or ""))
        and (
            quantity is None
            or sent_quantity(quantity) == sent_quantity(sent.quantity or 0)
        )
        and price in (None, limit, int(limit or 0))
        and (stop is None or not stop_differs(stop, sent.stop_price))
    )
    unread = None in (seen.date, symbol, seen.side, quantity, price)
    return None if same and unread else same
