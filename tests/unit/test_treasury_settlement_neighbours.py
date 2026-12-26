"""정산을 기다리는 체결분의 예약은 취소와 앞선 정산과 회수가 풀지 않는다 (#3847).

실제 관리자, 자금 관리, 게이트웨이, 추적기, 발행 대기와 SQLite DB 위에서 보고 증권사와
계좌 조회만 가짜다. 「기록」은 체결을 반영하고 드레인하지 않은 것이고, 「정산」은 발행
대기의 행을 앞에서부터 발행하는 것이다. 칸마다 그 사이의 가용과 끝의 값을 함께 본다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.unit._budget_overlap_rig import (
    ALLOCATED,
    BOT,
    LIVE,
    Stack,
    within,
)
from tests.unit.test_treasury_stop_before_settlement import funds

PRICE = 50_000.0
LOT = 10.0
RESERVED = round(LOT * PRICE * 1.00015, 4)
FIRST = 4.0
Boot = Callable[..., Awaitable[Stack]]


@pytest.fixture
async def boot(tmp_path: Path) -> AsyncIterator[Boot]:
    """폴더마다의 ``ledger.db`` 에 서비스를 올린다. 열린 채 남은 것은 끝에 닫는다."""
    opened: list[Stack] = []

    async def start(mode: str = LIVE, folder: str = "a", **options: Any) -> Stack:
        (tmp_path / folder).mkdir(exist_ok=True)
        stack = await Stack(tmp_path / folder / "ledger.db", mode).open(**options)
        opened.append(stack)
        return stack

    try:
        yield start
    finally:
        for stack in reversed(opened):
            stack.watch.release_all()
            try:
                if stack.manager is not None and stack.db._writer is not None:
                    await within(stack.manager.stop_all())
            finally:
                await stack.close()


async def buy(stack: Stack, price: float = PRICE, quantity: float = LOT) -> list[str]:
    """실전 매수 하나를 내고 [주문의 ID, 증권사의 번호]를 준다."""
    known = set(stack.treasury.get_reservations(BOT))
    placed = await stack.order("buy", price, quantity)
    (order_id,) = set(stack.treasury.get_reservations(BOT)) - known
    return [order_id, placed]


async def settle_one(stack: Stack) -> None:
    """발행 대기의 맨 앞 행 하나를 발행하고 발행됨으로 적는다."""
    row = (await stack.outbox.fetch_unpublished())[0]
    await stack.publisher._publish_row(row)
    await stack.outbox.mark_published(int(row["id"]))


def assert_ended(stack: Stack, spent: float, returned: float = 0.0) -> None:
    """정산이 모두 끝난 뒤: 예약과 표지가 없고 가용은 쓴 돈만큼 작다."""
    assert funds(stack) == (round(ALLOCATED - spent + returned, 4), 0.0, spent)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.treasury._released == set()
    assert stack.problems() == []


# ── 재현 ──


async def test_a_stop_that_cancels_keeps_the_unsettled_part(boot: Boot) -> None:
    """부분 체결의 정산 전에 취소돼도 미체결분만 풀린다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    await within(manager.stop_bot(BOT))
    assert stack.broker.cancelled == [placed]
    cost = FIRST * PRICE
    assert funds(stack) == (ALLOCATED - cost, cost, 0.0)
    assert stack.treasury.get_reservations(BOT) == {order_id: cost}
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, cost)


async def test_the_first_settlement_keeps_the_part_of_the_second(boot: Boot) -> None:
    """한 주문의 체결 둘이 기다릴 때 첫 정산은 둘째의 몫을 남긴다."""
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    await stack.fill(placed, LOT, PRICE)
    await settle_one(stack)
    first, second = FIRST * PRICE, (LOT - FIRST) * PRICE
    assert funds(stack) == (ALLOCATED - first - second, second, first)
    assert stack.treasury.get_reservations(BOT) == {order_id: second}
    await settle_one(stack)
    assert_ended(stack, first + second)


async def test_a_fill_recorded_while_a_later_order_is_checked_is_kept(
    boot: Boot,
) -> None:
    """닫힌 것으로 본 주문의 늦은 체결이 다음 주문의 확인 사이에 기록돼도 남는다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    later = "zz-closed"
    assert await stack.treasury.reserve_for_order(BOT, later, 3_000.0)
    read = stack.tracker.get

    async def slow(asked: str) -> Any:
        if asked == later:
            stack.tracker.get = read  # type: ignore[method-assign]
            await stack.fill(placed, FIRST, PRICE)
        return await read(asked)

    stack.tracker.get = slow  # type: ignore[method-assign]
    await within(manager.stop_bot(BOT))
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, FIRST * PRICE)
