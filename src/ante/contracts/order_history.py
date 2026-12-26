"""체결 내역의 공개 출력의 칸과 그것을 고르는 함수. CLI와 IPC가 함께 쓴다."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

PUBLIC_ORDER_HISTORY_COLUMNS = (
    "order_id",
    "symbol",
    "side",
    "quantity",
    "filled_quantity",
    "price",
    "status",
    "timestamp",
)


def public_order_history(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """행마다 공개하는 칸만 고른다(행에 없는 칸은 만들지 않는다)."""
    return [
        {name: row[name] for name in PUBLIC_ORDER_HISTORY_COLUMNS if name in row}
        for row in rows
    ]
