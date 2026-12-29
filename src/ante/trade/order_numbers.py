"""정정한 주문의 번호들에서 누적과 살아 있는 번호를 정하는 순수한 셈.

정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 5.3절과 6.5절."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ante.core.fill_report import order_number_key

if TYPE_CHECKING:
    from ante.broker.models import LivingOrder


@dataclass(frozen=True, slots=True)
class NumberRow:
    """주문의 번호 하나. ``number`` 가 없으면 아직 모르는 번호다.

    ``row_qty`` 는 이력의 그 번호의 행이 적은 주문 수량이고, 체결은 그 번호의 누적이다.
    """

    seq: int
    number: str | None
    row_qty: float = 0.0
    filled_qty: float = 0.0
    filled_amount: float = 0.0

    @property
    def key(self) -> str | None:
        """견주는 꼴의 번호. 모르는 번호면 ``None`` 이다."""
        return None if self.number is None else order_number_key(self.number)

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> NumberRow:
        """``order_broker_numbers`` 의 행 하나."""
        return cls(
            seq=int(row["seq"]),
            number=row["broker_order_id"],
            row_qty=float(row["row_qty"] or 0.0),
            filled_qty=float(row["filled_qty"]),
            filled_amount=float(row["filled_amount"]),
        )


@dataclass(frozen=True, slots=True)
class FoldedFills:
    """번호들에서 셈한 주문의 누적. ``overlapping`` 면 겹친 체결인지 가르지 못했다."""

    quantity: float = 0.0
    amount: float = 0.0
    overlapping: bool = False

    @property
    def average(self) -> float:
        """센 체결의 평균 가격."""
        return self.amount / self.quantity


def fold_fills(rows: Iterable[NumberRow], ordered_qty: float) -> FoldedFills:
    """번호마다의 누적을 적힌 차례로 더한다. 가를 수 없으면 큰 쪽만 센다."""
    total = FoldedFills()
    for row in sorted(rows, key=lambda r: r.seq):
        if row.filled_qty <= 0:
            continue
        apart = (
            total.quantity + row.row_qty <= ordered_qty
            and row.filled_qty <= row.row_qty
        )
        if total.quantity <= 0:
            total = FoldedFills(row.filled_qty, row.filled_amount)
        elif apart:
            total = FoldedFills(
                total.quantity + row.filled_qty,
                total.amount + row.filled_amount,
                total.overlapping,
            )
        elif row.filled_qty > total.quantity:
            total = FoldedFills(row.filled_qty, row.filled_amount, overlapping=True)
        else:
            total = FoldedFills(total.quantity, total.amount, overlapping=True)
    return total


def living_number(living: Iterable[LivingOrder], known: Collection[str]) -> str | None:
    """살아 있는 주문의 행에서 그 주문의 번호. 하나로 정해지지 않으면 모름이다.

    ``known`` 은 견주는 꼴(``order_number_key``)의 번호들이다."""
    found = [
        order.number
        for order in living
        if order.left > 0
        and any(order_number_key(n) in known for n in (order.number, order.original))
    ]
    return found[0] if len(found) == 1 else None
