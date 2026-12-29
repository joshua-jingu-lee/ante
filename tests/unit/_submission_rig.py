"""새 주문을 보내는 게이트웨이의 테스트에 실제 추적기(임시 DB)를 주는 틀 (#2998).

추적기가 없는 게이트웨이는 제출을 적지 못한 것으로 보고 매수를 내지 않는다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from ante.core import Database
from ante.eventbus import EventBus
from ante.gateway.gateway import APIGateway
from ante.main import _subscribe_order_tracker
from ante.trade.order_tracker import OrderTracker


@asynccontextmanager
async def real_tracker(path: Path) -> AsyncIterator[OrderTracker]:
    """새 DB 파일 위의 추적기. 나갈 때 DB를 닫는다."""
    db = Database(str(path))
    await db.connect()
    try:
        tracker = OrderTracker(db)
        await tracker.initialize()
        yield tracker
    finally:
        await db.close()


@pytest.fixture
async def tracker(tmp_path: Path) -> AsyncIterator[OrderTracker]:
    async with real_tracker(tmp_path / "tracker.db") as made:
        yield made


def tracked_gateway(tracker: OrderTracker, eventbus: EventBus, **given: Any) -> Any:
    """그 추적기를 받은 게이트웨이. 제출의 이벤트가 추적기에 닿게 구독한다."""
    _subscribe_order_tracker(eventbus, tracker)
    return APIGateway(eventbus=eventbus, order_tracker=tracker, **given)


async def submission_rows(tracker: OrderTracker) -> dict[str, dict[str, Any]]:
    """커밋된 제출 기록의 행."""
    rows = await tracker._db.fetch_all("SELECT * FROM order_submissions")
    return {row["order_id"]: row for row in rows}


__all__ = [
    "real_tracker",
    "submission_rows",
    "tracked_gateway",
    "tracker",
]
