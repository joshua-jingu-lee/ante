"""정산을 기다리는 체결이 있는 봇의 삭제는 쓴 돈을 미할당으로 돌려주지 않는다 (#3847).

실제 관리자, 자금 관리, 게이트웨이, 추적기, 발행 대기와 SQLite DB 위에서 보고 증권사와
계좌 조회만 가짜다. 「기록」은 체결을 반영하고 드레인하지 않은 것이고, 「정산」은 발행
대기의 행을 앞에서부터 발행하는 것이다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.bot.exceptions import BotStateConflict
from ante.core.database import DatabaseError
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderCancelledEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
)
from ante.main import _shutdown
from ante.treasury.exceptions import UnreadableFillsError
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    ALLOCATED,
    BOT,
    BUY_RATE,
    LIVE,
    RESERVING,
    VIRTUAL,
    Probe,
    Stack,
    copy_files,
    count,
    within,
)
from tests.unit.test_bot_gateway_refusal import Hold
from tests.unit.test_treasury_budget_serial import HeldTransaction
from tests.unit.test_treasury_settlement_neighbours import (
    COST,
    FIRST,
    LOT,
    PRICE,
    RESERVED,
    buy,
    cancelled,
    settle_and_fail,
    settle_one,
)
from tests.unit.test_treasury_stop_before_settlement import (
    OTHER,
    funds,
    never_publishes,
    unsettled,
)

CASH = 10_000_000.0
UNALLOCATED = CASH - ALLOCATED
SPENT = LOT * COST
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
    assert treasury.get_reservations(BOT) == {}
    assert treasury.unallocated == UNALLOCATED
    [row] = await stack.db.fetch_all("SELECT available, reserved FROM bot_budgets")
    assert row == {"available": ALLOCATED, "reserved": 0.0}


# ── 체결의 상태마다: 실전과 가상, 실행 중과 쉬는 봇 ──


async def _full(stack: Stack) -> float:
    _, placed = await buy(stack)
    await stack.fill(placed, LOT, PRICE)
    return SPENT


async def _open_part(stack: Stack) -> float:
    """남은 수량은 삭제가 취소한다."""
    _, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    return FIRST * COST


async def _two_fills(stack: Stack) -> float:
    _, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    await stack.fill(placed, LOT, PRICE)
    return SPENT


async def _first_settled(stack: Stack) -> float:
    await _two_fills(stack)
    await settle_one(stack)
    assert funds(stack)[2] == FIRST * COST
    return SPENT


async def _two_orders(stack: Stack) -> float:
    await _full(stack)
    _, placed = await buy(stack, 1_000.0)
    await stack.fill(placed, FIRST, 1_000.0)
    return SPENT + FIRST * 1_000.0 * (1 + BUY_RATE)


async def _over_the_reservation(stack: Stack) -> float:
    _, placed = await buy(stack)
    await stack.fill(placed, LOT, 60_000.0)
    return LOT * 60_000.0 * (1 + BUY_RATE)


async def _over_the_budget(stack: Stack) -> float:
    """미할당에 더할 값이 음수다. 정산한 뒤의 가용과 같다."""
    _, placed = await buy(stack)
    await stack.fill(placed, LOT, 120_000.0)
    return LOT * 120_000.0 * (1 + BUY_RATE)


async def _settled_unmarked(stack: Stack) -> float:
    """정산은 끝났고 발행됨의 표시만 남았다."""
    await _full(stack)
    [row] = await stack.outbox.fetch_unpublished()
    await stack.publisher._publish_row(row)
    assert funds(stack)[2] == SPENT
    return SPENT


async def _settled(stack: Stack) -> float:
    await _full(stack)
    assert await stack.publisher.catch_up_once() == 1
    return SPENT


async def _settlement_failed(stack: Stack) -> float:
    """발행됨으로 적혀 기다리는 체결이 아니다. 쓴 돈까지 돌아온다(알려진 한계)."""
    await _full(stack)
    await settle_and_fail(stack)
    return 0.0


async def _late_fill(stack: Stack, order_id: str, placed: str) -> float:
    """예약이 이미 풀린 주문에 체결이 기록되고 정산을 기다린다.

    증권사에 걸려 있던 매수가 늦게 체결되면 닿는 상태다. 기다리는 금액은 예약의 항목이
    아니라 추적 기록과 발행 대기로 찾아야 한다.
    """
    assert stack.treasury.get_reservations(BOT) == {}
    assert funds(stack) == (ALLOCATED, 0.0, 0.0)
    await stack.fill(placed, LOT, PRICE)
    assert await stack.tracker.awaiting_settlement() == {order_id}
    return SPENT


async def _late_after_a_cancel(stack: Stack) -> float:
    order_id, placed = await buy(stack)
    await cancelled(stack, order_id)
    return await _late_fill(stack, order_id, placed)


async def _late_after_an_expiry(stack: Stack) -> float:
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    await stack.treasury._release_expired_reservations()
    return await _late_fill(stack, order_id, placed)


async def _late_after_a_reclaim(stack: Stack) -> float:
    """해제 없이 종결로만 적힌 주문의 예약을 정지의 회수가 푼 뒤다."""
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "cancelled")
    await stack.treasury.reclaim_bot_reservations(BOT)
    return await _late_fill(stack, order_id, placed)


async def _closed_as(stack: Stack, status: str) -> float:
    spent = await _open_part(stack)
    [order_id] = stack.treasury.get_reservations(BOT)
    await stack.tracker.mark_terminal(order_id, status)
    return spent


async def _failed_part(stack: Stack) -> float:
    return await _closed_as(stack, "failed")


async def _rejected_part(stack: Stack) -> float:
    return await _closed_as(stack, "rejected")


async def _whole_numbers(stack: Stack) -> float:
    """수량과 가격이 정수로 적힌 행이다."""
    _, placed = await buy(stack)
    await stack.fill(placed, int(LOT), int(PRICE))
    [row] = await stack.outbox.fetch_unpublished()
    assert '"price": 50000,' in row["payload"]
    return SPENT


async def _fractional(stack: Stack) -> float:
    _, placed = await buy(stack)
    await stack.fill(placed, LOT, 33_333.71)
    return 333_337.1 * (1 + BUY_RATE)


async def _nothing(stack: Stack) -> float:
    return 0.0


async def _virtual_waiting(stack: Stack) -> float:
    await unsettled(stack)
    return 0.0


async def _virtual_settled(stack: Stack) -> float:
    await stack.order("buy", PRICE)
    assert funds(stack)[2] > 0
    return 0.0


Prepare = Callable[[Stack], Awaitable[float]]
STATES: list[tuple[str, Prepare]] = [
    (LIVE, _full),
    (LIVE, _open_part),
    (LIVE, _two_fills),
    (LIVE, _first_settled),
    (LIVE, _two_orders),
    (LIVE, _over_the_reservation),
    (LIVE, _over_the_budget),
    (LIVE, _settled_unmarked),
    (LIVE, _settled),
    (LIVE, _settlement_failed),
    (LIVE, _late_after_a_cancel),
    (LIVE, _late_after_an_expiry),
    (LIVE, _late_after_a_reclaim),
    (LIVE, _failed_part),
    (LIVE, _rejected_part),
    (LIVE, _whole_numbers),
    (LIVE, _fractional),
    (LIVE, _nothing),
    (VIRTUAL, _virtual_waiting),
    (VIRTUAL, _virtual_settled),
]


@pytest.mark.parametrize("bot", ["running", "stopped"])
@pytest.mark.parametrize(
    ("mode", "prepare"), STATES, ids=[f"{m}{p.__name__}" for m, p in STATES]
)
async def test_a_delete_gives_back_all_but_the_money_already_spent(
    boot: Boot, mode: str, prepare: Prepare, bot: str
) -> None:
    """뒤늦은 재전달은 지운 봇에 아무것도 쓰지 않고 미할당도 바꾸지 않는다.

    거래 기록 ``release`` 의 금액은 미할당에 더한 값이 아니라 할당액이다.
    """
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    spent = await prepare(stack)
    if bot == "stopped":
        await within(manager.stop_bot(BOT))
    await within(manager.delete_bot(BOT))
    assert_gone(stack, CASH - spent)
    assert await stack.db.fetch_all(
        "SELECT amount FROM treasury_transactions WHERE transaction_type = 'release'"
    ) == [{"amount": ALLOCATED}]
    await stack.publisher.catch_up_once()
    assert await stack.outbox.fetch_unpublished() == []
    assert_gone(stack, CASH - spent)


async def test_a_delete_that_meets_an_open_order_gives_back_nothing(
    boot: Boot,
) -> None:
    """취소가 거절된 주문이 남으면 환수가 없고, 다시 삭제가 체결분만 빼고 돌려준다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    spent = await _open_part(stack)
    stack.broker.cancels = [False] * 5
    with pytest.raises(BotStateConflict):
        await within(manager.delete_bot(BOT))
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert stack.treasury.unallocated == UNALLOCATED
    assert count(stack.path, "treasury_reservations") == 1
    stack.broker.cancels = []
    await within(manager.delete_bot(BOT))
    assert_gone(stack, CASH - spent)


async def test_a_delete_ends_while_the_delivery_is_stuck(boot: Boot) -> None:
    """체결의 구독자가 멈춰 있어도 삭제가 끝나고, 놓은 뒤에도 값이 그대로다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    spent = await _full(stack)
    hold = Hold()
    hold.close()

    async def stuck(_: Any) -> None:
        await hold.pass_by()

    stack.bus.subscribe(OrderFilledEvent, stuck, priority=1_000)
    draining = asyncio.create_task(stack.publisher.catch_up_once())
    try:
        await until(lambda: hold.seen, "드레인이 구독자를 기다린다")
        await within(manager.delete_bot(BOT))
        assert not hold.gate.is_set()
        assert_gone(stack, CASH - spent)
    finally:
        hold.open()
        await within(draining)
    assert_gone(stack, CASH - spent)


# ── 읽지 못하는 행 ──


async def _break(stack: Stack, payload: str) -> str:
    [row] = await stack.outbox.fetch_unpublished()
    await stack.db.execute("UPDATE fill_outbox SET payload = ?", (payload,))
    return str(row["fill_dedup_key"])


@pytest.mark.parametrize("payload", ["{", "{}", "[]"])
async def test_a_row_that_cannot_be_read_stops_the_refund_and_is_named(
    boot: Boot, caplog: pytest.LogCaptureFixture, payload: str
) -> None:
    stack = await boot(fund=True)
    manager = await stack.manage()
    await _full(stack)
    key = await _break(stack, payload)
    held = (ALLOCATED - RESERVED, RESERVED, 0.0)
    with pytest.raises(RuntimeError, match="예산을 환수하지 않는다") as refused:
        await stack.treasury.release_budget(BOT)
    assert key in str(refused.value)
    with pytest.raises(BotStateConflict, match="다시 삭제하세요"):
        await within(manager.delete_bot(BOT))
    [logged] = [r for r in caplog.records if "봇 정리 효과 실패" in r.getMessage()]
    assert logged.exc_info is not None and key in str(logged.exc_info[1])
    assert funds(stack) == held
    assert stack.treasury.unallocated == UNALLOCATED
    assert count(stack.path, "bot_budgets") == 1
    assert count(stack.path, "treasury_reservations") == 1


async def test_a_shutdown_and_a_boot_keep_the_reservation_of_a_row_that_cannot_be_read(
    boot: Boot,
) -> None:
    stack = await boot(fund=True)
    await stack.manage()
    await _full(stack)
    await _break(stack, "{")
    await within(_shutdown(stack.services()))
    again = await boot()
    await again.treasury._release_expired_reservations()
    assert funds(again) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    with pytest.raises(RuntimeError, match="예산을 환수하지 않는다"):
        await again.treasury.release_budget(BOT)


async def test_the_row_of_another_bot_or_a_sell_does_not_stop_the_refund(
    boot: Boot,
) -> None:
    """읽지 못하는 행은 그 봇의 매수의 것만 삭제를 막는다."""
    stack = await boot(fund=True)
    await stack.treasury.allocate(OTHER, ALLOCATED)
    await _full(stack)
    await _break(stack, "{")
    assert await stack.treasury.release_budget(OTHER) == ALLOCATED
    assert stack.treasury.unallocated == UNALLOCATED
    await stack.db.execute("UPDATE order_tracker SET side = 'sell'")
    assert await stack.treasury.release_budget(BOT) == ALLOCATED


async def test_the_row_of_the_same_bot_in_another_account_does_not_stop_the_refund(
    boot: Boot,
) -> None:
    """다른 계좌에 적힌 주문은 봇의 ID가 같아도 그 계좌의 것이라 읽지 않는다."""
    stack = await boot(fund=True)
    await _full(stack)
    await _break(stack, "{")
    await stack.db.execute("UPDATE order_tracker SET account_id = 'other'")
    assert await stack.treasury.release_budget(BOT) == ALLOCATED
    assert_gone(stack, CASH)


async def test_a_virtual_refund_reads_no_fill(boot: Boot) -> None:
    stack = await boot(VIRTUAL, fund=True)
    await unsettled(stack)
    await _break(stack, "{")
    seen = _count_reads(stack)
    assert await stack.treasury.release_budget(BOT) == ALLOCATED
    assert seen == []
    assert_gone(stack, CASH)


@pytest.mark.parametrize(("prepare", "reads"), [(_nothing, 1), (_two_fills, 4)])
async def test_a_live_refund_adds_at_most_four_reads_for_one_order(
    boot: Boot, prepare: Prepare, reads: int
) -> None:
    """기다리는 체결이 없으면 발행 대기 한 번이다."""
    stack = await boot(fund=True)
    await prepare(stack)
    seen = _count_reads(stack)
    await stack.treasury.release_budget(BOT)
    assert len(seen) == reads


def _count_reads(stack: Stack) -> list[str]:
    seen: list[str] = []

    def counted(call: Callable[..., Any]) -> Callable[..., Any]:
        async def read(sql: str, *args: Any) -> Any:
            seen.append(sql)
            return await call(sql, *args)

        return read

    for name in ("fetch_all", "fetch_one", "execute_fetch_all", "execute_fetch_one"):
        setattr(stack.db, name, counted(getattr(stack.db, name)))
    return seen


# ── 몫을 세는 값이 빠지거나 쓸 수 없는 행 ──

UNUSABLE: dict[str, dict[str, Any]] = {
    "no side": {"side": None},
    "unknown side": {"side": "BUY"},
    "no quantity": {"quantity": None},
    "zero quantity": {"quantity": 0.0},
    "negative quantity": {"quantity": -LOT},
    "text quantity": {"quantity": "10"},
    "true quantity": {"quantity": True},
    "endless quantity": {"quantity": float("inf")},
    "no price": {"price": None},
    "negative price": {"price": -PRICE},
    "text price": {"price": "50000"},
    "price that is not a number": {"price": float("nan")},
    "endless cost": {"quantity": 1e200, "price": 1e200},
    "text commission": {"commission": "1"},
    "negative commission": {"commission": -1.0},
    "no key": {"fill_dedup_key": None},
    "key of another fill": {"fill_dedup_key": "other:1.0"},
    "no order": {"order_id": None},
    "another order": {"order_id": "other"},
    "no account": {"account_id": None},
}
"``None`` 은 그 칸이 없는 행이다."
FILTERED: dict[str, dict[str, Any]] = {
    "sell": {"side": "sell"},
    "sell without amounts": {"side": "sell", "quantity": None, "price": None},
    "another account": {"account_id": "other"},
}

unusable = pytest.mark.parametrize("changed", UNUSABLE.values(), ids=list(UNUSABLE))
filtered = pytest.mark.parametrize("changed", FILTERED.values(), ids=list(FILTERED))


async def _change(stack: Stack, changed: dict[str, Any]) -> str:
    """맨 뒤의 미발행 행의 칸을 바꾸거나 없애고 그 행의 키를 준다."""
    row = (await stack.outbox.fetch_unpublished())[-1]
    payload = {**json.loads(row["payload"]), **changed}
    payload = {name: value for name, value in payload.items() if value is not None}
    await stack.db.execute(
        "UPDATE fill_outbox SET payload = ? WHERE id = ?",
        (json.dumps(payload), row["id"]),
    )
    return str(row["fill_dedup_key"])


@unusable
async def test_an_unusable_row_stops_the_refund_and_is_named(
    boot: Boot, changed: dict[str, Any]
) -> None:
    stack = await boot(fund=True)
    await _two_fills(stack)
    key = await _change(stack, changed)
    with pytest.raises(RuntimeError, match="예산을 환수하지 않는다") as refused:
        await stack.treasury.release_budget(BOT)
    assert key in str(refused.value)
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert stack.treasury.unallocated == UNALLOCATED


@unusable
async def test_an_unusable_row_is_not_freed_by_a_cancel_or_a_stop(
    boot: Boot, changed: dict[str, Any]
) -> None:
    """발행되기 전의 취소와 정지와 만료의 회수는 남은 예약을 모두 남긴다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    await _open_part(stack)
    [order_id] = stack.treasury.get_reservations(BOT)
    await _change(stack, changed)
    await within(manager.stop_bot(BOT))
    assert stack.broker.cancelled != []
    await stack.treasury._release_expired_reservations()
    await stack.treasury.reclaim_bot_reservations(BOT)
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})


@unusable
async def test_an_unusable_row_leaves_the_rest_to_the_settlement_of_another_fill(
    boot: Boot, caplog: pytest.LogCaptureFixture, changed: dict[str, Any]
) -> None:
    """닫힌 주문의 앞선 정산은 자기 몫만 지출로 옮기고 남은 예약을 모두 둔다."""
    stack = await boot(fund=True)
    await _two_fills(stack)
    await _change(stack, changed)
    await settle_one(stack)
    first = FIRST * COST
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED - first, first)
    assert sum("다른 체결을 읽지 못했다" in m for m in caplog.messages) == 1


async def test_a_repaired_row_lets_the_bot_be_deleted(
    boot: Boot, caplog: pytest.LogCaptureFixture
) -> None:
    """깨진 행은 드레인마다 경고를 남기고, 고치면 삭제가 쓴 돈만 빼고 돌려준다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    spent = await _full(stack)
    [row] = await stack.outbox.fetch_unpublished()
    key = await _break(stack, "{")
    for _ in range(2):
        assert await stack.publisher.catch_up_once() == 0
    warned = [m for m in caplog.messages if "outbox 발행 실패" in m and key in m]
    assert len(warned) == 2
    with pytest.raises(BotStateConflict):
        await within(manager.delete_bot(BOT))
    await stack.db.execute("UPDATE fill_outbox SET payload = ?", (row["payload"],))
    await within(manager.delete_bot(BOT))
    assert_gone(stack, CASH - spent)


async def test_a_row_without_a_price_is_held_only_until_it_is_published(
    boot: Boot,
) -> None:
    """되살릴 수는 있는 행은 발행을 막지 않는다. 수수료만 정산되고 예약은 남는다.

    발행된 뒤의 삭제는 정산이 실패한 매수처럼 그 돈까지 돌려준다(알려진 한계).
    """
    stack = await boot(fund=True)
    await _full(stack)
    await _change(stack, {"price": None})
    with pytest.raises(RuntimeError, match="예산을 환수하지 않는다"):
        await stack.treasury.release_budget(BOT)
    assert await stack.publisher.catch_up_once() == 1
    fee = RESERVED - LOT * PRICE
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED - fee, fee)
    await stack.treasury.release_budget(BOT)
    assert_gone(stack, CASH - fee)


async def test_a_row_whose_key_column_is_broken_does_not_stop_the_refund(
    boot: Boot,
) -> None:
    """추적 기록의 주문과 이어지지 않는 행은 봇의 것으로 찾지 못한다(알려진 한계)."""
    stack = await boot(fund=True)
    await _full(stack)
    await stack.db.execute("UPDATE fill_outbox SET fill_dedup_key = 'broken'")
    await stack.treasury.release_budget(BOT)
    assert_gone(stack, CASH)


@filtered
@pytest.mark.parametrize("by", ["cancel", "settlement", "delete"])
async def test_a_row_that_is_not_a_buy_of_the_account_stops_nothing(
    boot: Boot, changed: dict[str, Any], by: str
) -> None:
    """매도와 다른 계좌의 행은 읽지 못한 것이 아니라 세지 않는 것이다."""
    stack = await boot(fund=True)
    await _two_fills(stack)
    [order_id] = stack.treasury.get_reservations(BOT)
    await _change(stack, changed)
    first = FIRST * COST
    if by == "delete":
        await stack.treasury.release_budget(BOT)
        assert_gone(stack, CASH - first)
    elif by == "cancel":
        await cancelled(stack, order_id)
        assert funds(stack) == (ALLOCATED - first, first, 0.0)
    else:
        await settle_one(stack)
        assert funds(stack) == (ALLOCATED - first, 0.0, first)


@pytest.mark.parametrize("price", [PRICE, 33.337])
@pytest.mark.parametrize("mode", [LIVE, VIRTUAL])
async def test_every_row_the_applier_writes_can_be_read(
    boot: Boot, mode: str, price: float
) -> None:
    """실제 반영이 쓴 행은 모두 읽힌다. 체결가 없는 통보는 반영되지 않는다(#3903)."""
    stack = await boot(mode, fund=True)
    if mode == VIRTUAL:
        order_id = await unsettled(stack, price)
        count_of = 1
    else:
        order_id, placed = await buy(stack)
        for cumulative in (0.5, FIRST, LOT):
            await stack.fill(placed, cumulative, price)
        count_of = 3
    fills = await stack.outbox.unpublished_fills(order_id)
    assert len(fills) == count_of
    assert {fill.side for fill in fills} == {"buy"}


async def test_the_recorded_fill_carries_what_the_share_counts(boot: Boot) -> None:
    """몫은 행의 값으로 센다. 빠진 값은 0으로 읽히므로 기록이 늘 담아야 한다."""
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    [fill] = await stack.outbox.unpublished_fills(order_id)
    [row] = await stack.outbox.fetch_unpublished()
    assert (fill.account_id, fill.side, fill.quantity, fill.price) == (
        ACCOUNT,
        "buy",
        FIRST,
        PRICE,
    )
    assert fill.fill_dedup_key == row["fill_dedup_key"]


# ── 저장의 실패와 재기동 ──


@pytest.mark.parametrize("cut", ["save", "lookup"])
async def test_a_failed_refund_changes_nothing_and_the_next_one_finishes(
    boot: Boot, cut: str
) -> None:
    stack = await boot(fund=True)
    manager = await stack.manage()
    spent = await _full(stack)
    db, name = stack.db, "execute" if cut == "save" else "fetch_all"
    call = getattr(db, name)

    async def broken(sql: str, *args: Any) -> Any:
        if "DELETE FROM treasury_reservations" in sql or "fill_outbox" in sql:
            raise RuntimeError("DB 실패")
        return await call(sql, *args)

    setattr(db, name, broken)
    with pytest.raises(BotStateConflict):
        await within(manager.delete_bot(BOT))
    setattr(db, name, call)
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert stack.treasury.unallocated == UNALLOCATED
    assert count(stack.path, "bot_budgets") == 1
    assert count(stack.path, "treasury_reservations") == 1
    await within(manager.delete_bot(BOT))
    assert_gone(stack, CASH - spent)


READS = {
    "the waiting orders": ("fetch_all", "SELECT fill_dedup_key FROM fill_outbox"),
    "the orders of the bot": ("fetch_all", "SELECT order_id FROM order_tracker"),
    "the fills": ("fetch_all", "SELECT fill_dedup_key, payload FROM fill_outbox"),
    "the settled keys": ("execute_fetch_all", "FROM treasury_fill_dedup"),
}


@pytest.mark.parametrize("read", READS.values(), ids=list(READS))
async def test_a_database_error_in_any_read_gives_back_nothing(
    boot: Boot, read: tuple[str, str]
) -> None:
    """제품의 조회가 내는 오류로도 몫을 0으로 보지 않는다. 다시 삭제하면 끝난다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    spent = await _full(stack)
    await within(manager.stop_bot(BOT))
    name, wanted = read
    call = getattr(stack.db, name)
    seen = 0

    async def broken(sql: str, *args: Any) -> Any:
        nonlocal seen
        if wanted in " ".join(sql.split()):
            seen += 1
            raise DatabaseError("disk I/O error")
        return await call(sql, *args)

    setattr(stack.db, name, broken)
    of_a_fill = read in (READS["the fills"], READS["the settled keys"])
    with pytest.raises(UnreadableFillsError if of_a_fill else DatabaseError):
        await stack.treasury.release_budget(BOT)
    with pytest.raises(BotStateConflict) as refused:
        await within(manager.delete_bot(BOT))
    assert ("체결의 기록을 읽지 못해" in str(refused.value)) == of_a_fill
    setattr(stack.db, name, call)
    assert seen == 2
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert stack.treasury.unallocated == UNALLOCATED
    await within(manager.delete_bot(BOT))
    assert_gone(stack, CASH - spent)


async def test_a_budget_only_in_the_database_is_given_back_the_same_way(
    boot: Boot,
) -> None:
    """메모리에 없는 예산도 행의 가용과 예약에서 기다리는 금액을 뺀다."""
    stack = await boot(fund=True)
    spent = await _full(stack)
    del stack.treasury._budgets[BOT]
    assert await stack.treasury.release_budget(BOT) == ALLOCATED
    assert_gone(stack, CASH - spent)


async def test_nothing_is_given_back_before_the_commit(
    boot: Boot, tmp_path: Path
) -> None:
    """커밋 앞에서 죽으면 예산이 남고, 다시 삭제가 쓴 돈만 빼고 돌려준다."""
    stack = await boot(fund=True)
    spent = await _full(stack)
    held = stack.watch.hold(RESERVING)
    deleting = asyncio.create_task(stack.treasury.release_budget(BOT))
    try:
        await within(held.entered.wait())
        assert stack.treasury.unallocated == UNALLOCATED
        assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
        copy_files(stack.path, tmp_path / "killed")
    finally:
        held.release()
        await within(deleting)
    assert_gone(stack, CASH - spent)
    again = await boot(folder="killed")
    assert funds(again) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert again.treasury.unallocated == pytest.approx(UNALLOCATED)
    assert await again.treasury.release_budget(BOT) == ALLOCATED
    assert_gone(again, CASH - spent)


async def test_a_redelivery_after_a_kill_writes_nothing_for_the_deleted_bot(
    boot: Boot, tmp_path: Path
) -> None:
    """환수 뒤에 다시 띄우면 미할당은 저장된 잔고로 계산되고 동기화가 바로잡는다."""
    stack = await boot(fund=True)
    spent = await _full(stack)
    await stack.treasury.release_budget(BOT)
    copy_files(stack.path, tmp_path / "killed")
    again = await boot(folder="killed")
    assert await again.publisher.catch_up_once() == 1
    assert_gone(again, CASH)
    await again.treasury.sync_balance({"cash_d2": CASH - spent})
    assert_gone(again, CASH - spent)


# ── 알려진 한계: 다음 동기화까지 어긋난다 ──


async def _sync(stack: Stack, cash: float) -> None:
    await stack.treasury.sync_balance({"cash_d2": cash})


async def test_a_balance_that_already_paid_leaves_less_until_the_next_sync(
    boot: Boot,
) -> None:
    stack = await boot(fund=True)
    spent = await _full(stack)
    await _sync(stack, CASH - spent)
    await stack.treasury.release_budget(BOT)
    assert_gone(stack, CASH - 2 * spent)
    await _sync(stack, CASH - spent)
    assert_gone(stack, CASH - spent)


async def test_a_buy_recorded_after_the_refund_leaves_more_until_the_next_sync(
    boot: Boot,
) -> None:
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await cancelled(stack, order_id)
    await stack.treasury.release_budget(BOT)
    await stack.fill(placed, LOT, PRICE)
    assert await stack.publisher.catch_up_once() == 1
    assert_gone(stack, CASH)
    await _sync(stack, CASH - SPENT)
    assert_gone(stack, CASH - SPENT)


async def test_an_unsettled_sell_leaves_less_until_the_next_sync(boot: Boot) -> None:
    stack = await boot(fund=True)
    spent = await _settled(stack)
    placed = await stack.order("sell", PRICE, LOT)
    await stack.fill(placed, LOT, 60_000.0)
    await stack.treasury.release_budget(BOT)
    assert_gone(stack, CASH - spent)
    assert await stack.publisher.catch_up_once() == 1
    paid = CASH - spent + LOT * 60_000.0
    await _sync(stack, paid)
    assert_gone(stack, paid)


async def test_a_buy_whose_settlement_failed_leaves_more_until_the_next_sync(
    boot: Boot,
) -> None:
    stack = await boot(fund=True)
    await _settlement_failed(stack)
    await stack.treasury.release_budget(BOT)
    assert_gone(stack, CASH)
    await _sync(stack, CASH - SPENT)
    assert_gone(stack, CASH - SPENT)


# ── 삭제된 예산을 만난 정산과 예약 ──


def _listen(stack: Stack) -> list[str]:
    """승인과 거부의 이벤트."""
    heard: list[str] = []

    async def approved(_: Any) -> None:
        heard.append("approved")

    async def rejected(event: Any) -> None:
        heard.append(event.reason.partition(":")[0])

    stack.bus.subscribe(OrderApprovedEvent, approved)
    stack.bus.subscribe(OrderRejectedEvent, rejected)
    return heard


def _reserve(stack: Stack) -> Any:
    return stack.bus.publish(stack.validated("late", "buy", 1_000.0))


@pytest.mark.parametrize("by", ["settlement", "reservation"])
async def test_a_refund_that_goes_first_leaves_nothing_to_write(
    boot: Boot, by: str
) -> None:
    """환수 뒤에 잠금을 얻은 정산은 쓰지 않고, 예약은 거부로 끝난다."""
    stack = await boot(fund=True)
    spent = await _full(stack)
    heard = _listen(stack)
    async with stack.db.transaction():
        deleting = asyncio.create_task(stack.treasury.release_budget(BOT))
        await until(lambda: stack.db._write_lock._waiters, "환수가 잠금을 기다린다")
        late = asyncio.create_task(
            stack.publisher.catch_up_once() if by == "settlement" else _reserve(stack)
        )
        await until(lambda: len(stack.db._write_lock._waiters or ()) == 2, "그 뒤에")
    await within(asyncio.gather(deleting, late))
    assert_gone(stack, CASH - spent)
    assert heard == ([] if by == "settlement" else ["insufficient_budget"])
    assert count(stack.path, "treasury_fill_dedup") == 0
    assert count(stack.path, "treasury_transactions WHERE bot_id = 'bot-a'") == 2
    assert stack.treasury._in_submission == []


@pytest.mark.parametrize("by", ["settlement", "reservation"])
async def test_the_next_budget_of_the_same_bot_is_left_alone(
    boot: Boot, by: str
) -> None:
    """지운 예산을 잡은 정산과 예약은 같은 ID로 다시 할당된 예산에도 쓰지 않는다."""
    stack = await boot(fund=True)
    spent = await _full(stack)
    heard = _listen(stack)
    held = HeldTransaction(stack.db)
    late = asyncio.create_task(
        stack.publisher.catch_up_once() if by == "settlement" else _reserve(stack)
    )
    try:
        await within(held.entered.wait())
        await within(stack.treasury.release_budget(BOT))
        await within(stack.treasury.allocate(BOT, 300_000.0))
    finally:
        held.restore()
        await within(late)
    assert heard == ([] if by == "settlement" else ["insufficient_budget"])
    assert funds(stack) == (300_000.0, 0.0, 0.0)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.treasury.unallocated == CASH - spent - 300_000.0
    [row] = await stack.db.fetch_all("SELECT available, spent FROM bot_budgets")
    assert row == {"available": 300_000.0, "spent": 0.0}
    assert count(stack.path, "treasury_reservations") == 0


# ── 환수의 기다림마다 ──

LAUNCHES = ["settle", "reserve", "cancel", "reclaim", "sync", "late fill"]


async def _swept(folder: Path, by: str, at: int) -> tuple[int, float, list[str]]:
    """환수의 ``at`` 번째 기다림에 하나를 띄우고 끝까지 간다(0이면 띄우지 않는다)."""
    folder.mkdir()
    stack = await Stack(folder / "ledger.db", LIVE).open(fund=True)
    treasury = stack.treasury
    found: list[str] = []
    launched: list[asyncio.Task[Any]] = []
    try:
        order_id, placed = await buy(stack)
        if by != "late fill":
            await stack.fill(placed, FIRST, PRICE)
        spent = FIRST * COST

        def launch() -> Any:
            if by == "settle":
                return stack.publisher.catch_up_once()
            if by == "reserve":
                return _reserve(stack)
            if by == "cancel":
                return stack.bus.publish(
                    OrderCancelledEvent(
                        account_id=ACCOUNT, order_id=order_id, bot_id=BOT
                    )
                )
            if by == "reclaim":
                return treasury.reclaim_bot_reservations(BOT)
            if by == "sync":
                return _sync(stack, CASH - spent)
            return stack.fill(placed, FIRST, PRICE)

        def reached(number: int) -> None:
            if by != "late fill" and treasury.unallocated > CASH - spent + 1e-3:
                found.append(f"미할당 {treasury.unallocated}")
            if number == at:
                loop = asyncio.get_running_loop()
                launched.append(asyncio.Task(launch(), loop=loop))

        probe = Probe(stack.watch, at_site=reached)
        await probe.run(treasury.release_budget(BOT))
        await within(asyncio.gather(*launched))
        assert len(launched) == int(at > 0)
        after = treasury.unallocated
        await stack.publisher.catch_up_once()
        assert_gone(stack, after)
        await _sync(stack, CASH - spent)
        assert_gone(stack, CASH - spent)
        return len(probe.sites), after, [f"{at}: {problem}" for problem in found]
    finally:
        await stack.close()


@pytest.mark.parametrize("by", LAUNCHES)
async def test_anything_at_any_wait_of_the_refund_adds_up(
    tmp_path: Path, by: str
) -> None:
    """지운 봇의 예산과 예약에 아무것도 쓰이지 않고, 미할당은 겹침이 없던 값이다.

    동기화의 잔고는 그 체결을 이미 담은 것이고, 환수가 쓰기 잠금을
    얻은 뒤의 체결은 환수의 뒤에 기록된다.
    """
    sites, _, found = await _swept(tmp_path / "0", by, 0)
    assert sites > 5
    after = set()
    for at in range(1, sites + 1):
        _, value, problems = await _swept(tmp_path / str(at), by, at)
        after.add(round(value, 2))
        found += problems
    assert found == []
    spent = FIRST * COST
    if by == "sync":
        assert after == {CASH - 2 * spent, CASH - spent}
    elif by == "late fill":
        assert after == {CASH}
    else:
        assert after == {CASH - spent}
