"""보낸 취소가 증권사의 목록에서 취소로 끝났는지의 판정과, 나가 있는 취소의 셈."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from math import inf
from typing import TYPE_CHECKING, Any

from ante.core import clock
from ante.core.fill_report import order_number_key

if TYPE_CHECKING:
    from ante.trade.order_tracker import OrderTrackerRecord


@dataclass(eq=False, slots=True)
class _Line:
    """계좌 하나의 나가 있는 취소의 수와 마지막 취소의 때."""

    underway: int = 0
    last: float = -inf


def doubt(order: OrderTrackerRecord, rows: list[dict[str, Any]]) -> str | None:
    """취소로 끝났다고 하지 못하는 까닭. 끝났으면 빈 글, 처리 중일 수 있으면 없다."""
    key = order_number_key(order.broker_order_id), order.submitted_date
    mine = [r for r in rows if (order_number_key(r["order_id"]), r["timestamp"]) == key]
    if order.number_unknown or len(mine) > 1:
        return "번호로 행 하나를 고르지 못했다"
    if not mine:
        return None
    [row] = mine
    filled, terms = (
        row["filled_quantity"],
        (order.symbol, order.side, order.ordered_qty),
    )
    if (row["symbol"], row["side"], row["quantity"]) != terms:
        return "종목이나 방향이나 수량이 추적과 다르다"
    if row["cancelled"] is not True:
        return "전량 체결됐다" if order.is_whole(filled) else None
    return "" if filled == order.recorded_filled_qty else "체결이 추적과 다르다"


class CancelConfirm:
    """계좌마다 나가 있는 취소를 센다."""

    def __init__(self) -> None:
        self._lines: dict[str, _Line] = {}

    @contextmanager
    def underway(self, account_id: str) -> Iterator[None]:
        """블록이 도는 동안 그 계좌에 나가 있는 취소로 센다."""
        line = self._lines.setdefault(account_id, _Line())
        line.underway += 1
        try:
            yield
        finally:
            line.underway -= 1
            line.last = clock.monotonic()
