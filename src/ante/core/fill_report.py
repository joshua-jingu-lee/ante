"""반영할 수 있는 체결의 통보와, 주문번호를 견주는 꼴 — 의존 없는 순수 정의.

규칙의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 4.1절과 5.4절."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from typing import Any


def order_number_key(number: str) -> str:
    """주문번호를 견주는 꼴. SQL의 ``LTRIM(TRIM(broker_order_id), '0')`` 과 같다."""
    return number.strip(" ").lstrip("0")


def sent_symbol(symbol: str) -> str:
    """증권사로 보내는 종목코드. 숫자뿐이면 여섯 자리로 채운다."""
    return symbol.zfill(6) if symbol.isdigit() else symbol


def sent_quantity(quantity: float) -> int:
    """증권사로 보내는 수량. 정수로 자른다."""
    return int(quantity)


def known_amount(value: float | None) -> float | None:
    """유한한 양수면 그 값, 아니면 모름(``None``)."""
    return value if value is not None and math.isfinite(value) and value > 0 else None


class Stage(Enum):
    """끝이 정해지지 않은 제출의 때: 보내는 중, 접수 여부를 모름."""

    SENDING = auto()
    UNKNOWN = auto()


class PriceBasis(StrEnum):
    """체결가의 근거: 증권사의 체결 금액이나 평균가, 아니면 행의 주문가."""

    FILLED = "filled"
    ORDERED = "ordered"


class FillMismatchError(ValueError):
    """체결의 통보가 추적한 주문과 다르다."""

    def __init__(self, order_id: str, reason: str) -> None:
        super().__init__(f"{reason}: {order_id}")
        self.order_id = order_id
        self.reason = reason


@dataclass(frozen=True, slots=True)
class FillReport:
    """어느 주문의 몇 주가 얼마에 체결됐는지가 정해진 통보.

    번호, 날짜(``YYYYMMDD``), 누적, 가격이 온전하지 않으면 만들 수 없다. 종목, 방향,
    주문 수량은 모르면 ``None`` 이다. ``chain`` 은 그 번호부터 원주문번호를 따라간
    번호이고, ``assumed`` 는 읽지 못해 다른 근거로 정한 칸의 이름이다.
    """

    number: str
    date: str
    cumulative: float
    price: float
    basis: PriceBasis
    symbol: str | None = None
    side: str | None = None
    quantity: float | None = None
    chain: Sequence[str] = ()
    assumed: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not order_number_key(self.number)
            or not re.fullmatch(r"[0-9]{8}", self.date)
            or known_amount(self.cumulative) is None
            or known_amount(self.price) is None
        ):
            raise ValueError(f"온전하지 않은 체결의 통보: {self!r}")

    def misfit(
        self, symbol: str, side: str, ordered: float, *, revised: bool
    ) -> str | None:
        """그 주문의 체결이 아닌 까닭. 정정한 주문이면 행의 주문 수량을 보지 않는다."""
        if self.symbol is not None and sent_symbol(self.symbol) != sent_symbol(symbol):
            return "종목이 주문과 다르다"
        if self.side is not None and self.side != side:
            return "방향이 주문과 다르다"
        if self.cumulative > (ordered or math.inf):
            return "체결이 낸 수량보다 많다"
        if revised:
            return None
        if self.cumulative > (self.quantity or math.inf):
            return "체결이 주문 수량보다 많다"
        if self.quantity is not None and 0 < ordered < self.quantity:
            return "주문 수량이 낸 수량보다 많다"
        return None

    def unsure(self, ordered: float, *, revised: bool) -> list[str]:
        """반영하면서 드러낼 것. 모르는 칸과, 낸 것보다 적은 주문 수량이다."""
        found = list(self.assumed)
        if self.basis is PriceBasis.ORDERED:
            found.append("체결가를 몰라 주문가로 적었다")
        for value, name in (
            (self.symbol, "종목"),
            (self.side, "방향"),
            (self.quantity, "주문 수량"),
        ):
            if value is None:
                found.append(f"{name}을 모른다")
        if self.quantity is not None and not revised:
            if self.quantity < sent_quantity(ordered):
                found.append("주문 수량이 낸 수량보다 적다")
        return found


@dataclass(frozen=True, slots=True)
class UnfitFill:
    """반영하지 않고 보류할 통보. ``date`` 는 그 번호의 날짜다.

    ``filled`` 면 체결이 있다고 본 것이라 체결이 있는 행만 이 보류를 푼다.
    """

    number: str
    date: str
    reason: str
    filled: bool

    @property
    def key(self) -> str:
        """보류의 열쇠가 되는 번호."""
        return order_number_key(self.number)


class HeldFillError(ValueError):
    """통보가 보류된 주문이라 체결을 다 셀 수 없다. ``fills`` 는 아는 것이다."""

    def __init__(self, order_id: str, fills: Sequence[Any]) -> None:
        super().__init__(f"체결의 통보가 보류된 주문이다: {order_id}")
        self.fills = fills
