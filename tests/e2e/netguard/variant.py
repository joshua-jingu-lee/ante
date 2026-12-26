"""버리는 브랜치에만 있다: 정산 전의 정지의 시나리오를 볼 변형 (#3829).

v1부터 v3은 제품의 메서드를 데몬에서만 바꾼다. v4는 pytest의 프로세스에서 공통 판정의
R4를 고치기 전의 것으로 되돌린다(``patch_judge``).
"""

from __future__ import annotations

import os
import sys
from typing import Any

VARIANT_ENV = "ANTE_E2E_VARIANT"
MARKER_ENV = "ANTE_E2E_VARIANT_MARKER"
OPEN = ("open", "partially_filled")


def _v1() -> None:
    """회수가 발행 대기를 읽지 않는다(이 PR의 되돌림)."""
    from ante.treasury.treasury import Treasury

    async def still_open(self: Any, order_id: str) -> bool:
        if order_id in self._in_submission:
            return True
        record = await self._order_tracker.get(order_id)
        return record is not None and record.status in OPEN

    Treasury._order_still_open = still_open  # type: ignore[method-assign]


def _v2() -> None:
    """추적기보다 발행 대기를 먼저 읽는다."""
    from ante.treasury.treasury import Treasury

    async def still_open(self: Any, order_id: str) -> bool:
        if order_id in self._in_submission:
            return True
        waiting = await self._order_tracker.awaiting_settlement()
        record = await self._order_tracker.get(order_id)
        if record is not None and record.status in OPEN:
            return True
        return order_id in waiting

    Treasury._order_still_open = still_open  # type: ignore[method-assign]


def _v3() -> None:
    """이미 발행된 행도 정산을 기다리는 것으로 센다."""
    from ante.trade.fill_outbox import FillOutbox

    async def every_order(self: Any) -> list[str]:
        rows = await self._db.fetch_all("SELECT fill_dedup_key FROM fill_outbox")
        return sorted({str(r["fill_dedup_key"]).rpartition(":")[0] for r in rows})

    FillOutbox.unpublished_order_ids = every_order  # type: ignore[method-assign]


PRODUCT = {"v1": _v1, "v2": _v2, "v3": _v3}


def patch_judge(judges: Any) -> None:
    """v4: R4가 정산을 기다리는 예약을 받아들이지 않는다."""
    if os.environ.get(VARIANT_ENV) != "v4":
        return
    old = "WHEN COALESCE(o.status, 'filled') = 'filled' AND EXISTS ("
    query = judges.LEDGER_QUERIES["R4"]
    assert query.count(old) == 1
    judges.LEDGER_QUERIES["R4"] = query.replace(old, "WHEN 0 AND EXISTS (")


def install(name: str) -> None:
    """데몬에만 싣는다. 바꾼 뒤에만 표지에 pid를 남긴다. CLI는 느려지지 않는다."""
    if name not in PRODUCT or "ante.main" not in sys.orig_argv:
        return
    PRODUCT[name]()
    with open(os.environ[MARKER_ENV], "a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\n")


if os.environ.get(VARIANT_ENV):
    install(os.environ[VARIANT_ENV])
