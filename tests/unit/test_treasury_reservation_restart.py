"""재시작 뒤 주문별 잔여 예약의 복원 (#2770).

재시작은 같은 DB 파일로 새 ``EventBus``·``OrderTracker``·``Treasury``를 올리는 것이다.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
)
from ante.trade.fill_outbox import FillOutbox
from ante.trade.order_tracker import OPEN_STATUSES, OrderTracker
from ante.treasury import Treasury, TreasuryDeallocateExceedsAvailableError
from tests.unit._async_test_utils import until

ACCOUNT_ID = "domestic"
BOT = "bot-a"
ORDER = "ord-1"
ALLOCATED = 1_000_000.0
QTY = 10
PRICE = 10_000.0
RESERVED = QTY * PRICE


class Node:
    """한 번의 부팅: 버스·추적기·Treasury."""

    def __init__(self, bus: EventBus, tracker: OrderTracker, treasury: Treasury):
        self.bus = bus
        self.tracker = tracker
        self.treasury = treasury


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(str(tmp_path / "treasury.db"))
    await database.connect()
    yield database
    await database.close()


async def boot(
    db: Database, account_id: str = ACCOUNT_ID, *, with_tracker: bool = True
) -> Node:
    bus = EventBus()
    tracker = OrderTracker(db=db)
    await tracker.initialize()
    treasury = Treasury(
        db=db,
        eventbus=bus,
        account_id=account_id,
        buy_commission_rate=0.0,
        sell_commission_rate=0.0,
        order_tracker=tracker if with_tracker else None,
    )
    await treasury.initialize()
    return Node(bus, tracker, treasury)


async def funded(
    db: Database, account_id: str = ACCOUNT_ID, *, with_tracker: bool = True
) -> Node:
    node = await boot(db, account_id, with_tracker=with_tracker)
    await node.treasury.set_account_balance(ALLOCATED)
    await node.treasury.allocate(BOT, ALLOCATED)
    return node


async def reserve(
    node: Node,
    *,
    tracked: bool = False,
    order_id: str = ORDER,
    amount: float = RESERVED,
) -> None:
    assert await node.treasury.reserve_for_order(BOT, order_id, amount)
    if tracked:
        await node.tracker.open(
            order_id=order_id,
            account_id=node.treasury.account_id,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=f"bk-{order_id}",
            symbol="005930",
            side="buy",
            order_type="limit",
            ordered_qty=amount / PRICE,
            submitted_date="2026-11-23",
            order_price=PRICE,
        )


async def fill(node: Node, cumulative: int, qty: int, price: float) -> None:
    await node.tracker.record_fill(ORDER, float(cumulative), price)
    await node.bus.publish(
        OrderFilledEvent(
            account_id=ACCOUNT_ID,
            order_id=ORDER,
            broker_order_id=f"bk-{ORDER}",
            bot_id=BOT,
            strategy_id="s1",
            symbol="005930",
            side="buy",
            quantity=float(qty),
            price=price,
            commission=0.0,
            order_type="limit",
            fill_dedup_key=f"{ORDER}:{cumulative}",
        )
    )


async def stored(db: Database, account_id: str = ACCOUNT_ID) -> dict[str, float]:
    rows = await db.fetch_all(
        "SELECT order_id, remaining FROM treasury_reservations WHERE account_id = ?",
        (account_id,),
    )
    return {r["order_id"]: float(r["remaining"]) for r in rows}


def budget_of(node: Node):
    budget = node.treasury.get_budget(BOT)
    assert budget is not None
    return budget


async def test_restart_restores_reservation(db: Database) -> None:
    await reserve(await funded(db))

    node = await boot(db)

    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert budget_of(node).reserved == RESERVED


@pytest.mark.parametrize("event_type", [OrderCancelledEvent, OrderFailedEvent])
async def test_cancel_or_fail_after_restart_releases(
    db: Database, event_type: type
) -> None:
    await reserve(await funded(db))

    node = await boot(db)
    await node.bus.publish(
        event_type(account_id=ACCOUNT_ID, order_id=ORDER, bot_id=BOT)
    )

    budget = budget_of(node)
    assert budget.reserved == 0.0
    assert budget.available == ALLOCATED
    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}


async def test_full_fill_after_restart_settles_once(db: Database) -> None:
    await reserve(await funded(db), tracked=True)
    cost = QTY * 9_000.0

    node = await boot(db)
    await fill(node, QTY, QTY, 9_000.0)

    budget = budget_of(node)
    assert budget.reserved == 0.0
    assert budget.spent == cost
    assert budget.available == ALLOCATED - cost
    assert await stored(db) == {}


async def test_partial_fill_remaining_survives_restart(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    first = 4 * PRICE
    await fill(node, 4, 4, PRICE)

    node = await boot(db)
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED - first}

    await node.bus.publish(
        OrderCancelledEvent(account_id=ACCOUNT_ID, order_id=ORDER, bot_id=BOT)
    )
    budget = budget_of(node)
    assert budget.reserved == 0.0
    assert budget.available == ALLOCATED - first
    assert await stored(db) == {}


async def test_zero_remaining_then_cancel_deletes_row(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await fill(node, 5, 5, 2 * PRICE)
    assert node.treasury.get_reservations(BOT) == {ORDER: 0.0}

    await node.bus.publish(
        OrderCancelledEvent(account_id=ACCOUNT_ID, order_id=ORDER, bot_id=BOT)
    )

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    node = await boot(db)
    assert node.treasury.get_reservations(BOT) == {}


async def test_bot_stopped_after_restart_releases(db: Database) -> None:
    await reserve(await funded(db))

    node = await boot(db)
    await node.treasury.reclaim_bot_reservations(BOT)

    budget = budget_of(node)
    assert budget.reserved == 0.0
    assert budget.available == ALLOCATED
    assert await stored(db) == {}
    rows = await db.fetch_all(
        "SELECT amount FROM treasury_transactions "
        "WHERE transaction_type = 'bot_stopped_release'"
    )
    assert [float(r["amount"]) for r in rows] == [RESERVED]


async def test_release_budget_drops_rows(db: Database) -> None:
    node = await funded(db)
    await reserve(node)
    await node.treasury.release_budget(BOT)

    assert await stored(db) == {}
    node = await boot(db)
    assert node.treasury.get_reservations(BOT) == {}


async def test_other_account_rows_are_not_loaded(db: Database) -> None:
    other = await funded(db, "other")
    await reserve(other)

    node = await boot(db)

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db, "other") == {ORDER: RESERVED}


async def test_reserve_rolls_back_memory_when_write_fails(db: Database) -> None:
    node = await funded(db)

    with (
        patch.object(node.treasury, "_save_budget", side_effect=RuntimeError("io")),
        pytest.raises(RuntimeError),
    ):
        await node.treasury.reserve_for_order(BOT, ORDER, RESERVED)

    budget = budget_of(node)
    assert (budget.available, budget.reserved) == (ALLOCATED, 0.0)
    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}


async def test_release_rolls_back_memory_when_write_fails(db: Database) -> None:
    node = await funded(db)
    await reserve(node)

    with (
        patch.object(node.treasury, "_save_budget", side_effect=RuntimeError("io")),
        pytest.raises(RuntimeError),
    ):
        await node.treasury.release_reservation(BOT, ORDER)

    budget = budget_of(node)
    assert (budget.available, budget.reserved) == (ALLOCATED - RESERVED, RESERVED)
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert await stored(db) == {ORDER: RESERVED}


async def test_unattributed_reserved_warns_without_change(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await reserve(await funded(db))
    await db.execute(
        "UPDATE bot_budgets SET reserved = reserved + 500, available = available - 500"
    )

    with caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"):
        node = await boot(db)

    budget = budget_of(node)
    assert budget.reserved == RESERVED + 500
    assert budget.available == ALLOCATED - RESERVED - 500
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(BOT in r.getMessage() for r in warned)


OTHER = "ord-2"
OTHER_AMOUNT = 30_000.0


async def budget_row(db: Database) -> tuple[float, float]:
    row = await db.fetch_one(
        "SELECT available, reserved FROM bot_budgets WHERE bot_id = ?", (BOT,)
    )
    assert row is not None
    return float(row["available"]), float(row["reserved"])


def assert_budget(budget, available: float, reserved: float, spent: float = 0.0):
    assert budget.available == pytest.approx(available)
    assert budget.reserved == pytest.approx(reserved)
    assert budget.spent == pytest.approx(spent)
    assert budget.available == pytest.approx(
        budget.allocated - budget.reserved - budget.spent + budget.returned
    )


def gated(original, target: str, reached: asyncio.Event, gate: asyncio.Event):
    async def wrapper(order_id: str) -> None:
        if order_id == target and not reached.is_set():
            reached.set()
            await gate.wait()
            raise RuntimeError("io")
        await original(order_id)

    return wrapper


async def overlap_other_reservation(node: Node, failing) -> None:
    reached, gate = asyncio.Event(), asyncio.Event()
    original = node.treasury._persist_reservation
    with patch.object(
        node.treasury,
        "_persist_reservation",
        gated(original, ORDER, reached, gate),
    ):
        first = asyncio.create_task(failing())
        await reached.wait()
        second = asyncio.create_task(
            node.treasury.reserve_for_order(BOT, OTHER, OTHER_AMOUNT)
        )
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(RuntimeError):
            await first
        assert await second


async def test_failed_reserve_keeps_overlapping_reservation(db: Database) -> None:
    node = await funded(db)

    await overlap_other_reservation(
        node, lambda: node.treasury.reserve_for_order(BOT, ORDER, RESERVED)
    )

    assert_budget(budget_of(node), ALLOCATED - OTHER_AMOUNT, OTHER_AMOUNT)
    assert await budget_row(db) == pytest.approx(
        (ALLOCATED - OTHER_AMOUNT, OTHER_AMOUNT)
    )
    assert node.treasury.get_reservations(BOT) == {OTHER: OTHER_AMOUNT}
    assert await stored(db) == {OTHER: OTHER_AMOUNT}


async def test_failed_release_keeps_overlapping_reservation(db: Database) -> None:
    node = await funded(db)
    await reserve(node)

    await overlap_other_reservation(
        node, lambda: node.treasury.release_reservation(BOT, ORDER)
    )

    expected = (ALLOCATED - RESERVED - OTHER_AMOUNT, RESERVED + OTHER_AMOUNT)
    assert_budget(budget_of(node), *expected)
    assert await budget_row(db) == pytest.approx(expected)
    assert node.treasury.get_reservations(BOT) == {
        ORDER: RESERVED,
        OTHER: OTHER_AMOUNT,
    }


async def test_failed_bot_release_keeps_overlapping_reservation(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node)

    await overlap_other_reservation(
        node,
        lambda: node.treasury._release_bot_reservations(BOT, {ORDER: RESERVED}),
    )

    expected = (ALLOCATED - RESERVED - OTHER_AMOUNT, RESERVED + OTHER_AMOUNT)
    assert_budget(budget_of(node), *expected)
    assert await budget_row(db) == pytest.approx(expected)


async def test_failed_fill_keeps_reservation_made_during_tracker_read(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await node.tracker.record_fill(ORDER, float(QTY), PRICE)
    reached, gate = asyncio.Event(), asyncio.Event()
    original_get = node.tracker.get

    async def gated_get(order_id: str):
        reached.set()
        await gate.wait()
        return await original_get(order_id)

    event = OrderFilledEvent(
        account_id=ACCOUNT_ID,
        order_id=ORDER,
        broker_order_id=f"bk-{ORDER}",
        bot_id=BOT,
        strategy_id="s1",
        symbol="005930",
        side="buy",
        quantity=float(QTY),
        price=PRICE,
        commission=0.0,
        order_type="limit",
        fill_dedup_key=f"{ORDER}:{QTY}",
    )
    with (
        patch.object(node.tracker, "get", gated_get),
        patch.object(node.treasury, "_log_transaction", side_effect=RuntimeError("io")),
    ):
        settling = asyncio.create_task(node.treasury._on_order_filled(event))
        await reached.wait()
        other = asyncio.create_task(
            node.treasury.reserve_for_order(BOT, OTHER, OTHER_AMOUNT)
        )
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(RuntimeError):
            await settling
        assert await other

    expected = (ALLOCATED - RESERVED - OTHER_AMOUNT, RESERVED + OTHER_AMOUNT)
    assert_budget(budget_of(node), *expected)
    assert await budget_row(db) == pytest.approx(expected)
    assert node.treasury.get_reservations(BOT) == {
        ORDER: RESERVED,
        OTHER: OTHER_AMOUNT,
    }


def buy_fill_event(qty: int, cumulative: int) -> OrderFilledEvent:
    return OrderFilledEvent(
        account_id=ACCOUNT_ID,
        order_id=ORDER,
        broker_order_id=f"bk-{ORDER}",
        bot_id=BOT,
        strategy_id="s1",
        symbol="005930",
        side="buy",
        quantity=float(qty),
        price=PRICE,
        commission=0.0,
        order_type="limit",
        fill_dedup_key=f"{ORDER}:{cumulative}",
    )


async def full_row(db: Database) -> tuple[float, float, float]:
    row = await db.fetch_one(
        "SELECT available, reserved, spent FROM bot_budgets WHERE bot_id = ?", (BOT,)
    )
    assert row is not None
    return float(row["available"]), float(row["reserved"]), float(row["spent"])


def gated_log(reached: asyncio.Event, gate: asyncio.Event):
    async def wrapper(*args, **kwargs) -> None:
        reached.set()
        await gate.wait()
        raise RuntimeError("io")

    return wrapper


async def test_failed_fill_keeps_reservation_made_during_its_write(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await node.tracker.record_fill(ORDER, float(QTY), PRICE)
    reached, gate = asyncio.Event(), asyncio.Event()

    with patch.object(node.treasury, "_log_transaction", gated_log(reached, gate)):
        settling = asyncio.create_task(
            node.treasury._on_order_filled(buy_fill_event(QTY, QTY))
        )
        await reached.wait()
        other = asyncio.create_task(
            node.treasury.reserve_for_order(BOT, OTHER, OTHER_AMOUNT)
        )
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(RuntimeError):
            await settling
        assert await other

    expected = (ALLOCATED - RESERVED - OTHER_AMOUNT, RESERVED + OTHER_AMOUNT)
    assert_budget(budget_of(node), *expected)
    assert await budget_row(db) == pytest.approx(expected)
    assert node.treasury.get_reservations(BOT) == {
        ORDER: RESERVED,
        OTHER: OTHER_AMOUNT,
    }


async def test_failed_reserve_after_bot_stop_took_it_does_not_revert(
    db: Database,
) -> None:
    """저장 중인 예약은 정지가 가져가지 못하고, 저장이 실패하면 풀 것이 없다."""
    node = await funded(db)
    reached, gate = asyncio.Event(), asyncio.Event()
    original = node.treasury._persist_reservation

    with patch.object(
        node.treasury,
        "_persist_reservation",
        gated(original, ORDER, reached, gate),
    ):
        reserving = asyncio.create_task(
            node.treasury.reserve_for_order(BOT, ORDER, RESERVED)
        )
        await reached.wait()
        stopping = asyncio.create_task(node.treasury.reclaim_bot_reservations(BOT))
        await until(lambda: db._write_lock._waiters)
        assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
        gate.set()
        with pytest.raises(RuntimeError):
            await reserving
        await stopping

    budget = budget_of(node)
    assert (budget.available, budget.reserved, budget.spent) == (ALLOCATED, 0.0, 0.0)
    assert await full_row(db) == (ALLOCATED, 0.0, 0.0)
    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert await stop_releases(db) == []


@pytest.mark.parametrize("qty", [4, QTY], ids=["open", "awaiting"])
async def test_failed_partial_fill_after_bot_stop_took_rest_stays_consistent(
    db: Database, qty: int
) -> None:
    """실패한 정산은 온전히 되돌아가고, 열렸거나 발행을 기다리는 예약은 남는다."""
    node = await funded(db)
    await reserve(node, tracked=True)
    await node.tracker.record_fill(ORDER, float(qty), PRICE)
    if qty == QTY:
        node.tracker._outbox = outbox = FillOutbox(db)
        await outbox.initialize()
        payload = {
            "account_id": ACCOUNT_ID,
            "side": "buy",
            "quantity": float(qty),
            "price": PRICE,
            "fill_dedup_key": f"{ORDER}:{qty}",
        }
        await outbox.enqueue(fill_dedup_key=f"{ORDER}:{qty}", payload=payload)
    reached, gate = asyncio.Event(), asyncio.Event()

    with patch.object(node.treasury, "_log_transaction", gated_log(reached, gate)):
        settling = asyncio.create_task(
            node.treasury._on_order_filled(buy_fill_event(qty, qty))
        )
        await reached.wait()
        stopping = asyncio.create_task(
            node.treasury._release_bot_reservations(
                BOT, node.treasury.get_reservations(BOT)
            )
        )
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(RuntimeError):
            await settling
        assert await stopping == {}

    budget = budget_of(node)
    memory = (budget.available, budget.reserved, budget.spent)
    assert memory == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert await full_row(db) == memory
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert await stored(db) == {ORDER: RESERVED}


async def test_failed_bot_release_reverts_only_orders_still_released(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node)
    assert await node.treasury.reserve_for_order(BOT, OTHER, OTHER_AMOUNT)
    retaken = 20_000.0
    reached, gate = asyncio.Event(), asyncio.Event()
    original = node.treasury._persist_reservation

    with patch.object(
        node.treasury,
        "_persist_reservation",
        gated(original, ORDER, reached, gate),
    ):
        releasing = asyncio.create_task(
            node.treasury._release_bot_reservations(
                BOT, node.treasury.get_reservations(BOT)
            )
        )
        await reached.wait()
        retaking = asyncio.create_task(
            node.treasury.reserve_for_order(BOT, ORDER, retaken)
        )
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(RuntimeError):
            await releasing
        assert await retaking

    expected = (ALLOCATED - retaken - OTHER_AMOUNT, retaken + OTHER_AMOUNT)
    assert_budget(budget_of(node), *expected)
    assert await budget_row(db) == pytest.approx(expected)
    assert node.treasury.get_reservations(BOT) == {
        ORDER: retaken,
        OTHER: OTHER_AMOUNT,
    }
    assert await stored(db) == {ORDER: retaken, OTHER: OTHER_AMOUNT}


def failing_delete(db: Database, gate: asyncio.Event | None = None, fail=True):
    original = db.execute

    async def wrapper(sql: str, *args, **kwargs):
        if sql.startswith("DELETE FROM bot_budgets"):
            if gate is not None:
                await gate.wait()
            if fail:
                raise RuntimeError("io")
        return await original(sql, *args, **kwargs)

    return wrapper


async def test_failed_release_budget_restores_memory_and_retries_once(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node)
    unallocated = node.treasury.unallocated

    with (
        patch.object(db, "execute", failing_delete(db)),
        pytest.raises(RuntimeError),
    ):
        await node.treasury.release_budget(BOT)

    assert node.treasury.unallocated == unallocated
    assert_budget(budget_of(node), ALLOCATED - RESERVED, RESERVED)
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}

    assert await node.treasury.release_budget(BOT) == ALLOCATED
    assert node.treasury.unallocated == unallocated + ALLOCATED
    assert node.treasury.get_budget(BOT) is None


@pytest.mark.parametrize("fail", [False, True])
async def test_release_budget_overlapping_sync_keeps_unallocated(
    db: Database, fail: bool
) -> None:
    node = await funded(db)
    balance = node.treasury.account_balance
    gate = asyncio.Event()

    with patch.object(db, "execute", failing_delete(db, gate, fail)):
        releasing = asyncio.create_task(node.treasury.release_budget(BOT))
        await asyncio.sleep(0)
        syncing = asyncio.create_task(node.treasury.sync_balance({"cash": balance}))
        await asyncio.sleep(0)
        gate.set()
        if fail:
            with pytest.raises(RuntimeError):
                await releasing
        else:
            assert await releasing == ALLOCATED
        await syncing

    allocated = sum(b.allocated for b in node.treasury.list_budgets())
    assert node.treasury.unallocated == pytest.approx(balance - allocated)
    assert (node.treasury.get_budget(BOT) is not None) is fail


async def test_release_budget_state_failure_drops_reservations(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node)
    unallocated = node.treasury.unallocated

    with (
        patch.object(node.treasury, "_save_state", side_effect=RuntimeError("io")),
        pytest.raises(RuntimeError),
    ):
        await node.treasury.release_budget(BOT)

    assert node.treasury.get_reservations(BOT) == {}
    assert node.treasury.get_budget(BOT) is None
    assert node.treasury.unallocated == unallocated + ALLOCATED
    assert await stored(db) == {}


async def stop(node: Node) -> None:
    await node.treasury.reclaim_bot_reservations(BOT)


async def stop_releases(db: Database) -> list[float]:
    rows = await db.fetch_all(
        "SELECT amount FROM treasury_transactions "
        "WHERE transaction_type = 'bot_stopped_release'"
    )
    return [float(r["amount"]) for r in rows]


async def stop_descriptions(db: Database) -> list[str]:
    rows = await db.fetch_all(
        "SELECT description FROM treasury_transactions "
        "WHERE transaction_type = 'bot_stopped_release'"
    )
    return [str(r["description"]) for r in rows]


def test_open_order_statuses_match_tracker() -> None:
    from ante.treasury.treasury import _OPEN_ORDER_STATUSES

    assert set(_OPEN_ORDER_STATUSES) == {str(s) for s in OPEN_STATUSES}


async def test_bot_stop_keeps_open_order_and_releases_untracked(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await reserve(node, order_id=OTHER, amount=OTHER_AMOUNT)

    await stop(node)

    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert await stored(db) == {ORDER: RESERVED}
    assert_budget(budget_of(node), ALLOCATED - RESERVED, RESERVED)
    assert await budget_row(db) == pytest.approx((ALLOCATED - RESERVED, RESERVED))
    assert await stop_releases(db) == [OTHER_AMOUNT]
    assert await stop_descriptions(db) == ["1건 예약 해제, 1건 유지(열린 주문)"]


async def test_bot_stop_keeps_partially_filled_remaining(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    first = 4 * PRICE
    await fill(node, 4, 4, PRICE)

    await stop(node)

    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED - first}
    assert await stored(db) == {ORDER: RESERVED - first}
    assert_budget(budget_of(node), ALLOCATED - RESERVED, RESERVED - first, first)
    assert await stop_releases(db) == []


@pytest.mark.parametrize("status", ["cancelled", "expired", "filled"])
async def test_bot_stop_releases_terminal_tracked_order(
    db: Database, status: str
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    if status == "filled":
        await node.tracker.record_fill(ORDER, float(QTY), PRICE)
    else:
        await node.tracker.mark_terminal(ORDER, status)

    await stop(node)

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert_budget(budget_of(node), ALLOCATED, 0.0)
    assert await stop_releases(db) == [RESERVED]
    assert await stop_descriptions(db) == ["1건 예약 해제, 0건 유지(열린 주문)"]


async def test_deallocate_after_stop_cannot_take_kept_reservation(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await stop(node)
    available = ALLOCATED - RESERVED

    with pytest.raises(TreasuryDeallocateExceedsAvailableError):
        await node.treasury.deallocate(BOT, available + 1)
    await node.treasury.deallocate(BOT, available)

    budget = budget_of(node)
    assert budget.available == 0.0
    assert budget.reserved == RESERVED
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}


async def test_fill_after_stop_settles_from_kept_reservation(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await stop(node)
    cost = QTY * 9_000.0

    with caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"):
        await fill(node, QTY, QTY, 9_000.0)

    assert_budget(budget_of(node), ALLOCATED - cost, 0.0, cost)
    assert await stored(db) == {}
    shortfalls = [
        r for r in caplog.records if "market_order_reserve_shortfall" in r.getMessage()
    ]
    assert shortfalls == []


@pytest.mark.parametrize("event_type", [OrderCancelledEvent, OrderFailedEvent])
async def test_cancel_or_fail_after_stop_releases_kept_reservation(
    db: Database, event_type: type
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await stop(node)

    await node.bus.publish(
        event_type(account_id=ACCOUNT_ID, order_id=ORDER, bot_id=BOT)
    )

    assert_budget(budget_of(node), ALLOCATED, 0.0)
    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}


async def test_bot_stop_keeps_reservation_when_tracker_lookup_fails(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await reserve(node, order_id=OTHER, amount=OTHER_AMOUNT)
    original_get = node.tracker.get

    async def failing_get(order_id: str):
        if order_id == ORDER:
            raise RuntimeError("io")
        return await original_get(order_id)

    with patch.object(node.tracker, "get", failing_get):
        await stop(node)

    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert await stored(db) == {ORDER: RESERVED}
    assert await stop_releases(db) == [OTHER_AMOUNT]


async def test_bot_stop_without_tracker_releases_all(db: Database) -> None:
    node = await funded(db, with_tracker=False)
    await reserve(node, tracked=True)
    await reserve(node, order_id=OTHER, amount=OTHER_AMOUNT)

    await stop(node)

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert_budget(budget_of(node), ALLOCATED, 0.0)
    assert await stop_releases(db) == [RESERVED + OTHER_AMOUNT]


async def test_kept_reservation_survives_restart_and_settles_late_fill(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await stop(node)
    cost = QTY * 9_000.0

    node = await boot(db)
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert budget_of(node).reserved == RESERVED
    await fill(node, QTY, QTY, 9_000.0)

    assert_budget(budget_of(node), ALLOCATED - cost, 0.0, cost)
    assert await stored(db) == {}


async def test_bot_stop_with_only_open_orders_logs_nothing(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)

    await stop(node)

    assert_budget(budget_of(node), ALLOCATED - RESERVED, RESERVED)
    assert await stop_releases(db) == []


async def test_bot_stop_releases_amount_settled_during_tracker_lookup(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    first = 4 * PRICE
    await node.tracker.record_fill(ORDER, 4.0, PRICE)
    reached, gate = asyncio.Event(), asyncio.Event()
    original_get = node.tracker.get

    async def gated_get(order_id: str):
        if not reached.is_set():
            reached.set()
            await gate.wait()
        return await original_get(order_id)

    with patch.object(node.tracker, "get", gated_get):
        stopping = asyncio.create_task(stop(node))
        await asyncio.wait_for(reached.wait(), timeout=5)
        await node.treasury._on_order_filled(buy_fill_event(4, 4))
        assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED - first}
        await node.tracker.mark_terminal(ORDER, "cancelled")
        gate.set()
        await stopping

    assert_budget(budget_of(node), ALLOCATED - first, 0.0, first)
    assert await full_row(db) == pytest.approx((ALLOCATED - first, 0.0, first))
    assert node.treasury.get_reservations(BOT) == {}
    assert await stop_releases(db) == [RESERVED - first]


EXPIRE_BEFORE = "2026-11-24"
OTHER_ACCOUNT = "overseas"
BOT_B = "bot-b"
RECLAIM_LOG = "만료 주문 예약 회수"


class SyncBroker:
    """잔고 동기화가 성공하는 가짜 증권사."""

    purchasable_probe_symbol = "005930"

    def __init__(self) -> None:
        self.call_count = 0

    async def get_account_balance(self) -> dict:
        self.call_count += 1
        return {
            "cash": ALLOCATED,
            "cash_d2": ALLOCATED,
            "total_assets": ALLOCATED,
            "purchase_amount": 0.0,
            "eval_amount": 0.0,
            "total_profit_loss": 0.0,
            "substitute_amount": 0.0,
        }

    async def get_buyable(
        self, symbol: str, price: float | None = None, order_type: str = "market"
    ) -> dict:
        return {
            "order_buyable_amount": ALLOCATED,
            "max_buyable_amount": ALLOCATED,
            "order_cash": ALLOCATED,
            "order_buyable_qty": 0.0,
            "max_buyable_qty": 0.0,
        }

    async def get_positions(self) -> list:
        return []


class FailingSyncBroker(SyncBroker):
    """잔고 조회가 늘 실패하는 가짜 증권사."""

    async def get_account_balance(self) -> dict:
        self.call_count += 1
        raise ConnectionError("API 연결 실패")


class NoPositions:
    async def get_all_positions(self, *, account_id: str | None = None) -> list:
        return []


async def sync_rounds(node: Node, broker: SyncBroker, rounds: int = 2) -> None:
    node.treasury.start_sync(broker, NoPositions(), interval_seconds=0)
    try:
        await until(lambda: broker.call_count > rounds)
    finally:
        await node.treasury.stop_sync()


async def looked(node: Node, kept: dict[str, float]) -> None:
    """기동이 남긴 예약을 확인하고, 이력을 한 번 본 다음의 회수를 돌린다(#3903)."""
    assert node.treasury.get_reservations(BOT) == kept
    node.tracker.looked(ACCOUNT_ID, {})
    await sync_rounds(node, SyncBroker())


async def expire(node: Node, account_id: str = ACCOUNT_ID) -> None:
    assert await node.tracker.expire_stale(account_id, before_date=EXPIRE_BEFORE) > 0


def reclaim_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and RECLAIM_LOG in r.getMessage()
    ]


def test_expired_order_status_matches_tracker() -> None:
    from ante.trade.order_tracker import OrderStatus
    from ante.treasury.treasury import _RECLAIMED_ORDER_STATUSES

    assert _RECLAIMED_ORDER_STATUSES == {OrderStatus.EXPIRED, OrderStatus.CANCELLED}


async def test_restart_releases_expired_reservation(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)

    node = await boot(db)
    await looked(node, {ORDER: RESERVED})

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert_budget(budget_of(node), ALLOCATED, 0.0)
    assert await full_row(db) == pytest.approx((ALLOCATED, 0.0, 0.0))


async def test_sync_round_releases_expired_reservation(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)

    await sync_rounds(node, SyncBroker())

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert_budget(budget_of(node), ALLOCATED, 0.0)


async def test_restart_releases_rest_of_partially_filled_expired(
    db: Database,
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    first = 4 * PRICE
    await fill(node, 4, 4, PRICE)
    await expire(node)
    record = await node.tracker.get(ORDER)
    assert record is not None and record.status == "expired"
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED - first}

    node = await boot(db)
    await looked(node, {ORDER: RESERVED - first})

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert_budget(budget_of(node), ALLOCATED - first, 0.0, first)


async def _open_elsewhere(node: Node) -> None:
    await reserve(node)
    await node.tracker.open(
        order_id=ORDER,
        account_id=OTHER_ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id=f"bk-{ORDER}",
        symbol="005930",
        side="buy",
        order_type="limit",
        ordered_qty=float(QTY),
        submitted_date="2026-11-23",
        order_price=PRICE,
    )
    await expire(node, OTHER_ACCOUNT)


async def _arrange_control(node: Node, case: str) -> float:
    if case == "untracked":
        await reserve(node)
        return RESERVED
    if case == "other_account":
        await _open_elsewhere(node)
        return RESERVED
    await reserve(node, tracked=True)
    if case == "filled":
        await node.tracker.record_fill(ORDER, float(QTY), PRICE)
    elif case == "cancelled":
        await node.tracker.mark_terminal(ORDER, "cancelled")
    return RESERVED


@pytest.mark.parametrize(
    "case",
    ["open", "untracked", "filled", "other_account"],
)
async def test_reclaim_keeps_reservation_not_expired_here(
    db: Database, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    node = await funded(db)
    kept = await _arrange_control(node, case)
    if case not in ("untracked", "other_account"):
        record = await node.tracker.get(ORDER)
        assert record is not None and record.status == case

    with caplog.at_level(logging.INFO, logger="ante.treasury.treasury"):
        node = await boot(db)
        await sync_rounds(node, SyncBroker())

    assert node.treasury.get_reservations(BOT) == {ORDER: kept}
    assert await stored(db) == {ORDER: kept}
    assert budget_of(node).reserved == pytest.approx(kept)
    assert reclaim_logs(caplog) == []


async def test_reclaim_frees_the_reservation_left_on_a_cancelled_order(
    db: Database,
) -> None:
    """취소의 해제가 남긴 예약은 기동한 뒤 이력을 한 번 본 다음의 회수가 푼다(#3903)."""
    node = await funded(db)
    await _arrange_control(node, "cancelled")
    node = await boot(db)
    await sync_rounds(node, SyncBroker())
    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    node.tracker.looked(ACCOUNT_ID, {})
    await sync_rounds(node, SyncBroker())
    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}


PARTIAL_QTY = 100
PARTIAL_ALLOCATED = 2_000_000.0
PARTIAL_RESERVED = 1_000_150.0
FIRST_COST = 400_000.0
FIRST_FEE = 60.0
LATE_COST = 100_000.0
LATE_FEE = 15.0


def commissioned_fill(qty: int, cumulative: int, fee: float) -> OrderFilledEvent:
    return OrderFilledEvent(
        account_id=ACCOUNT_ID,
        order_id=ORDER,
        broker_order_id=f"bk-{ORDER}",
        bot_id=BOT,
        strategy_id="s1",
        symbol="005930",
        side="buy",
        quantity=float(qty),
        price=PRICE,
        commission=fee,
        order_type="limit",
        fill_dedup_key=f"{ORDER}:{cumulative}",
    )


async def test_expired_partial_fill_releases_only_remaining_share(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    """#2706: 100주 중 40주 체결 뒤 만료되면 남은 몫만 돌아오고 늦은 체결도 반영된다."""
    node = await boot(db)
    await node.treasury.set_account_balance(PARTIAL_ALLOCATED)
    await node.treasury.allocate(BOT, PARTIAL_ALLOCATED)
    await reserve(node, amount=PARTIAL_RESERVED)
    await node.tracker.open(
        order_id=ORDER,
        account_id=ACCOUNT_ID,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id=f"bk-{ORDER}",
        symbol="005930",
        side="buy",
        order_type="limit",
        ordered_qty=float(PARTIAL_QTY),
        submitted_date="2026-11-23",
        order_price=PRICE,
    )
    await node.tracker.record_fill(ORDER, 40.0, PRICE)
    await node.bus.publish(commissioned_fill(40, 40, FIRST_FEE))
    spent = FIRST_COST + FIRST_FEE
    rest = PARTIAL_RESERVED - spent
    assert node.treasury.get_reservations(BOT) == {ORDER: pytest.approx(rest)}
    assert (spent, rest) == pytest.approx((400_060.0, 600_090.0))

    assert await node.tracker.expire_stale(ACCOUNT_ID, EXPIRE_BEFORE) == 1
    record = await node.tracker.get(ORDER)
    assert record is not None
    assert (record.status, record.recorded_filled_qty) == ("expired", 40.0)

    with caplog.at_level(logging.INFO, logger="ante.treasury.treasury"):
        await sync_rounds(node, SyncBroker())

    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert_budget(budget_of(node), PARTIAL_ALLOCATED - spent, 0.0, spent)
    assert await full_row(db) == pytest.approx((PARTIAL_ALLOCATED - spent, 0.0, spent))
    assert reclaim_logs(caplog) == [
        f"{RECLAIM_LOG}: 1건, 600,090원 (account={ACCOUNT_ID})"
    ]

    await node.tracker.record_fill(ORDER, 50.0, PRICE)
    await node.bus.publish(commissioned_fill(10, 50, LATE_FEE))

    total = spent + LATE_COST + LATE_FEE
    assert total == pytest.approx(500_075.0)
    record = await node.tracker.get(ORDER)
    assert record is not None
    assert (record.status, record.recorded_filled_qty) == ("expired", 50.0)
    assert_budget(budget_of(node), PARTIAL_ALLOCATED - total, 0.0, total)
    assert await full_row(db) == pytest.approx((PARTIAL_ALLOCATED - total, 0.0, total))


async def test_reclaim_takes_only_expired_order_among_bots(db: Database) -> None:
    node = await boot(db)
    await node.treasury.set_account_balance(2 * ALLOCATED)
    await node.treasury.allocate(BOT, ALLOCATED)
    await node.treasury.allocate(BOT_B, ALLOCATED)
    await reserve(node, tracked=True)
    await expire(node)
    assert await node.treasury.reserve_for_order(BOT_B, OTHER, OTHER_AMOUNT)
    await node.tracker.open(
        order_id=OTHER,
        account_id=ACCOUNT_ID,
        bot_id=BOT_B,
        strategy_id="s1",
        broker_order_id=f"bk-{OTHER}",
        symbol="005930",
        side="buy",
        order_type="limit",
        ordered_qty=3.0,
        submitted_date="2026-11-24",
        order_price=PRICE,
    )

    node = await boot(db)
    await looked(node, {ORDER: RESERVED})

    assert node.treasury.get_reservations(BOT) == {}
    assert node.treasury.get_reservations(BOT_B) == {OTHER: OTHER_AMOUNT}
    assert await stored(db) == {OTHER: OTHER_AMOUNT}
    other = node.treasury.get_budget(BOT_B)
    assert other is not None
    assert other.reserved == OTHER_AMOUNT
    assert other.available == ALLOCATED - OTHER_AMOUNT


async def test_reclaim_without_tracker_does_nothing(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)

    node = await boot(db, with_tracker=False)
    await sync_rounds(node, SyncBroker())

    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert await stored(db) == {ORDER: RESERVED}


@pytest.mark.parametrize(
    ("qty", "price"), [(QTY, 9_000.0), (4, PRICE)], ids=["full", "partial"]
)
async def test_late_fill_after_reclaim_settles_like_no_reclaim(
    db: Database, qty: int, price: float
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)
    cost = qty * price

    node = await boot(db)
    await looked(node, {ORDER: RESERVED})
    assert node.treasury.get_reservations(BOT) == {}
    await fill(node, qty, qty, price)

    assert_budget(budget_of(node), ALLOCATED - cost, 0.0, cost)
    assert await stored(db) == {}


async def test_reclaim_twice_releases_once(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)

    node = await boot(db)
    node = await boot(db)
    await looked(node, {ORDER: RESERVED})
    await sync_rounds(node, SyncBroker())

    assert_budget(budget_of(node), ALLOCATED, 0.0)
    assert await full_row(db) == pytest.approx((ALLOCATED, 0.0, 0.0))


async def _overlap_cancel(node: Node) -> None:
    await node.bus.publish(
        OrderCancelledEvent(account_id=ACCOUNT_ID, order_id=ORDER, bot_id=BOT)
    )


async def _overlap_partial_fill(node: Node) -> None:
    await node.treasury._on_order_filled(buy_fill_event(4, 4))


@pytest.mark.parametrize(
    ("overlap", "spent", "logged"),
    [
        (_overlap_cancel, 0.0, []),
        (stop, 0.0, []),
        (_overlap_partial_fill, 4 * PRICE, []),
    ],
    ids=["cancel", "bot_stop", "partial_fill"],
)
async def test_reclaim_overlapping_settlement_releases_once(
    db: Database,
    caplog: pytest.LogCaptureFixture,
    overlap,
    spent: float,
    logged: list[str],
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)
    if spent:
        await node.tracker.record_fill(ORDER, spent / PRICE, PRICE)
    reached, gate = asyncio.Event(), asyncio.Event()
    original_get = node.tracker.get

    async def gated_get(order_id: str):
        if not reached.is_set():
            reached.set()
            await gate.wait()
        return await original_get(order_id)

    with (
        caplog.at_level(logging.INFO, logger="ante.treasury.treasury"),
        patch.object(node.tracker, "get", gated_get),
    ):
        reclaim = asyncio.create_task(node.treasury._release_expired_reservations())
        await asyncio.wait_for(reached.wait(), timeout=5)
        await overlap(node)
        gate.set()
        await reclaim

    assert_budget(budget_of(node), ALLOCATED - spent, 0.0, spent)
    assert await full_row(db) == pytest.approx((ALLOCATED - spent, 0.0, spent))
    assert node.treasury.get_reservations(BOT) == {}
    assert await stored(db) == {}
    assert [m.split(": ", 1)[1].split(" (")[0] for m in reclaim_logs(caplog)] == (
        logged
    )


async def test_failed_sync_still_reclaims(db: Database) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)

    await sync_rounds(node, FailingSyncBroker(), rounds=1)

    assert node.treasury.get_reservations(BOT) == {}
    assert_budget(budget_of(node), ALLOCATED, 0.0)


async def test_failed_reclaim_keeps_sync_and_retries_next_round(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)
    original = node.treasury.release_reservation
    calls: list[str] = []

    async def failing_once(bot_id: str, order_id: str) -> float:
        calls.append(order_id)
        if len(calls) == 1:
            raise RuntimeError("io")
        return await original(bot_id, order_id)

    broker = SyncBroker()
    with (
        caplog.at_level(logging.INFO, logger="ante.treasury.treasury"),
        patch.object(node.treasury, "release_reservation", failing_once),
    ):
        node.treasury.start_sync(broker, NoPositions(), interval_seconds=0)
        try:
            # 다음 바퀴가 예약을 풀기 전을 본다 — 쉬면 지나치므로 차례만 넘긴다.
            async with asyncio.timeout(5):
                while not calls:
                    await asyncio.sleep(0)
            assert node.treasury._sync_coverage is not None
            assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
            await until(lambda: not node.treasury.get_reservations(BOT))
            calls_at_release = broker.call_count
            await until(lambda: broker.call_count > calls_at_release)
        finally:
            await node.treasury.stop_sync()

    assert calls == [ORDER, ORDER]
    assert_budget(budget_of(node), ALLOCATED, 0.0)
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(r.exc_info and f"account={ACCOUNT_ID}" in r.getMessage() for r in warned)
    assert reclaim_logs(caplog) == [
        f"{RECLAIM_LOG}: 1건, 100,000원 (account={ACCOUNT_ID})"
    ]


async def test_failed_boot_reclaim_still_initializes(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await expire(node)
    # 기동이 이력을 보기 전에도 회수하는 것은 끝난 지 이틀이 지난 주문뿐이다(#3903).
    await db.execute(
        "UPDATE order_tracker SET terminal_at = datetime('now', '-3 days')"
    )

    async def failing(self, bot_id: str, order_id: str) -> None:
        raise RuntimeError("io")

    with (
        caplog.at_level(logging.WARNING, logger="ante.treasury.treasury"),
        patch.object(Treasury, "release_reservation", failing),
    ):
        node = await boot(db)

    assert node.treasury.get_reservations(BOT) == {ORDER: RESERVED}
    assert await stored(db) == {ORDER: RESERVED}
    assert any(
        r.exc_info and f"account={ACCOUNT_ID}" in r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING
    )
    await node.bus.publish(
        OrderCancelledEvent(account_id=ACCOUNT_ID, order_id=ORDER, bot_id=BOT)
    )
    assert_budget(budget_of(node), ALLOCATED, 0.0)


@pytest.mark.parametrize("failing_order", [ORDER, OTHER])
async def test_tracker_lookup_failure_releases_nothing_that_round(
    db: Database, failing_order: str
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await reserve(node, tracked=True, order_id=OTHER, amount=OTHER_AMOUNT)
    assert await node.tracker.expire_stale(ACCOUNT_ID, before_date=EXPIRE_BEFORE) == 2
    original_get = OrderTracker.get

    async def failing_get(self, order_id: str):
        if order_id == failing_order:
            raise RuntimeError("io")
        return await original_get(self, order_id)

    with patch.object(OrderTracker, "get", failing_get):
        node = await boot(db)

    reservations = {ORDER: RESERVED, OTHER: OTHER_AMOUNT}
    assert node.treasury.get_reservations(BOT) == reservations
    assert await stored(db) == reservations
    assert_budget(
        budget_of(node), ALLOCATED - RESERVED - OTHER_AMOUNT, RESERVED + OTHER_AMOUNT
    )


async def test_reclaim_logs_one_info_line(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    node = await funded(db)
    await reserve(node, tracked=True)
    await reserve(node, tracked=True, order_id=OTHER, amount=OTHER_AMOUNT)
    await expire(node)

    with caplog.at_level(logging.INFO, logger="ante.treasury.treasury"):
        node = await boot(db)
        await looked(node, {ORDER: RESERVED, OTHER: OTHER_AMOUNT})

    assert reclaim_logs(caplog) == [
        f"{RECLAIM_LOG}: 2건, 130,000원 (account={ACCOUNT_ID})"
    ]
