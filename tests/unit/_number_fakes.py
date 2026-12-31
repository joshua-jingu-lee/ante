"""가짜 추적기에 정정의 번호의 메서드를 준다 (#3946)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock


def tells_numbers(tracker: Any, record: Any) -> Any:
    """번호를 아는 주문 하나의 추적기로 만든다. 적기는 모두 성공한다."""
    number = None if record is None else record.broker_order_id
    tracker.begin_modify = AsyncMock(return_value=number)
    tracker.finish_modify = AsyncMock(return_value=True)
    tracker.drop_modify = AsyncMock()
    tracker.end_modify = MagicMock()
    tracker.current = lambda given: given
    if record is not None and not isinstance(
        getattr(record, "number_unknown", None), bool
    ):
        record.number_unknown = False
    tracker.submissions = SimpleNamespace(unseen=lambda _: False)
    return tracker
