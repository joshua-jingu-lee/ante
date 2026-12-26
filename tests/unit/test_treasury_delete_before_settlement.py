"""정산을 기다리는 체결이 있는 봇의 삭제는 쓴 돈을 미할당으로 돌려주지 않는다 (#3847).

실제 관리자, 자금 관리, 게이트웨이, 추적기, 발행 대기와 SQLite DB 위에서 보고 증권사와
계좌 조회만 가짜다. 「기록」은 체결을 반영하고 드레인하지 않은 것이고, 「정산」은 발행
대기의 행을 앞에서부터 발행하는 것이다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.unit._budget_overlap_rig import (
    ALLOCATED,
    BOT,
    LIVE,
    Stack,
    count,
    until,
    within,
)
from tests.unit.test_treasury_settlement_neighbours import (
    LOT,
    PRICE,
    RESERVED,
    buy,
)
from tests.unit.test_treasury_stop_before_settlement import funds, never_publishes

CASH = 10_000_000.0
UNALLOCATED = CASH - ALLOCATED
SPENT = LOT * PRICE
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


def assert_gone(stack: Stack, unallocated: float) -> None:
    """지운 봇의 예산과 예약이 메모리와 DB에 없고 미할당이 그 값이다."""
    treasury = stack.treasury
    assert treasury.get_budget(BOT) is None
    assert treasury.get_reservations(BOT) == {}
    assert treasury._released == set()
    assert count(stack.path, "bot_budgets") == 0
    assert count(stack.path, "treasury_reservations") == 0
    assert treasury.unallocated == pytest.approx(unallocated, abs=1e-3)


# ── 재현 ──


async def test_a_delete_does_not_give_back_the_money_of_an_unsettled_buy(
    boot: Boot,
) -> None:
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, placed = await buy(stack)
    await stack.fill(placed, LOT, PRICE)
    never_publishes(stack, order_id)
    await within(manager.delete_bot(BOT))
    assert_gone(stack, UNALLOCATED + ALLOCATED - SPENT)


async def test_a_delete_overlapping_a_settlement_counts_the_money_once(
    boot: Boot,
) -> None:
    """정산이 쓰기 잠금을 먼저 기다리고 환수가 뒤에 선다."""
    stack = await boot(fund=True)
    _, placed = await buy(stack)
    await stack.fill(placed, LOT, PRICE)
    async with stack.db.transaction():
        settling = asyncio.create_task(stack.publisher.catch_up_once())
        await until(lambda: stack.db._write_lock._waiters, "정산이 잠금을 기다린다")
        deleting = asyncio.create_task(stack.treasury.release_budget(BOT))
        await until(lambda: len(stack.db._write_lock._waiters or ()) == 2, "환수도")
    assert await within(settling) == 1
    assert await within(deleting) == ALLOCATED
    assert_gone(stack, UNALLOCATED + ALLOCATED - SPENT)


async def test_a_failed_refund_leaves_no_reservation_without_an_owner(
    boot: Boot,
) -> None:
    """해제가 쓰기 잠금을 기다리는 사이에 환수의 저장이 실패해도 해제가 예산에 든다."""
    stack = await boot(fund=True)
    order_id, _ = await buy(stack)
    treasury = stack.treasury
    execute = stack.db.execute

    async def broken(sql: str, *args: Any) -> None:
        if "DELETE FROM bot_budgets" in sql:
            raise RuntimeError("저장 실패")
        await execute(sql, *args)

    async with stack.db.transaction():
        releasing = asyncio.create_task(treasury.release_reservation(BOT, order_id))
        await until(lambda: stack.db._write_lock._waiters, "해제가 잠금을 기다린다")
        stack.db.execute = broken  # type: ignore[method-assign]
        deleting = asyncio.create_task(treasury.release_budget(BOT))
        await until(lambda: len(stack.db._write_lock._waiters or ()) == 2, "환수도")
    assert await within(releasing) == pytest.approx(RESERVED)
    with pytest.raises(RuntimeError, match="저장 실패"):
        await within(deleting)
    stack.db.execute = execute  # type: ignore[method-assign]
    assert funds(stack) == (ALLOCATED, 0.0, 0.0)
    assert treasury.unallocated == UNALLOCATED
    assert stack.problems() == []
