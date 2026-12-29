"""정지가 끊은 전략의 취소가 장부에 열린 채 남는다 (#3951, 스펙 bot/03의 한계)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import (
    Desk,
    Hands,
    desk,
    hands,
    signal,
    stop_limit,
    within,
)

__all__ = ["desk", "hands"]


class _Lost:
    """증권사는 처리했지만 돌아오지 않는 답."""

    async def __aenter__(self) -> Any:
        await asyncio.Event().wait()

    async def __aexit__(self, *_: object) -> None:
        return None


@pytest.mark.parametrize(
    ("kinds", "left"), [("LL", 1), ("SS", 1), ("LS", 2), ("LLSS", 2)]
)
async def test_a_stop_may_leave_one_cut_cancel_per_lane_open_in_the_book(
    desk: Desk, hands: Hands, kinds: str, left: int
) -> None:
    """증권사에서 취소된 주문이 줄마다 하나까지 열린 채 남고, 날이 지난 폴이 끝낸다."""
    ids = await desk.give(
        *[stop_limit() if k == "S" else signal("limit") for k in kinds]
    )
    exchange, post = desk.exchange, desk.exchange.post
    cut = 0

    def lost(url: str, headers: Mapping[str, str], json: Any, **more: Any) -> Any:
        nonlocal cut
        cut += 1
        exchange._cancel(json)
        return _Lost()

    exchange.post = lost  # type: ignore[method-assign, assignment]
    desk.script.cancels = list(ids)
    desk.script.step.set()
    await until(lambda: cut == left, "나가 있는 취소")
    exchange.post = post  # type: ignore[method-assign]
    await desk.stop()

    async def opened() -> int:
        return [await desk.status(o) for o in ids].count("open")

    assert not any(order.open for order in exchange.orders.values())
    assert (await opened(), len(desk.reserved())) == (left, left)
    await desk.poll()
    assert await opened() == left
    hands.clock.advance(24 * 3600.0)
    for _ in range(3):
        await desk.poll()
    assert await opened() == 0
    # 자금의 동기화가 회차마다 부르는 회수
    await within(desk.treasury._release_expired_reservations())
    assert desk.reserved() == {}
