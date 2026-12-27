"""정지의 예약 회수는 체결이 기록되고 정산을 기다리는 매수의 예약을 남긴다 (#3829).

실제 관리자, 자금 관리, 게이트웨이(가상은 가상 실행기), 추적기, 발행 대기와 SQLite DB
위에서 보고 증권사와 계좌 조회만 가짜다. 실전은 전량 체결을 반영하고 드레인하지 않은
것이고, 가상은 체결의 첫 발행이 끊긴 것이다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from ante.bot import BotConfig
from ante.bot.lifecycle import Stage
from ante.core.database import DatabaseError
from ante.eventbus.events import OrderFilledEvent
from ante.main import _shutdown
from ante.strategy import StrategyContext
from ante.trade.fill_outbox import make_fill_dedup_key
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    ALLOCATED,
    BOT,
    LIVE,
    VIRTUAL,
    Stack,
    copy_files,
    ledger_problems,
    signal,
    within,
)
from tests.unit.test_bot_gateway_refusal import Hold
from tests.unit.test_bot_stop_cancels_orders import (
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
)
from tests.unit.test_virtual_fill_overlap import suspend

PRICE = 50_000.0
COST = round(PRICE * 1.00015, 4)
OTHER = "bot-b"
CLOSED = 3_000.0
SPENT = {LIVE: PRICE, VIRTUAL: COST}
"정산이 지출로 옮기는 금액. 실전의 체결에는 수수료가 실리지 않는다."
Boot = Callable[..., Awaitable[Stack]]

both = pytest.mark.parametrize("mode", [LIVE, VIRTUAL])


@pytest.fixture
async def boot(tmp_path: Path) -> AsyncIterator[Boot]:
    """폴더마다의 ``ledger.db`` 에 서비스를 올린다. 열린 채 남은 것은 끝에 닫는다."""
    opened: list[Stack] = []

    async def start(mode: str, folder: str = "a", **options: Any) -> Stack:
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


def funds(stack: Stack, bot_id: str = BOT) -> tuple[float, float, float]:
    """봇의 (가용, 예약, 지출)."""
    budget = stack.treasury.get_budget(bot_id)
    assert budget is not None
    return tuple(  # type: ignore[return-value]
        round(value, 4) for value in (budget.available, budget.reserved, budget.spent)
    )


def released(stack: Stack) -> list[tuple[float, str]]:
    """정지의 회수가 남긴 거래 기록."""
    with closing(sqlite3.connect(f"{stack.path.as_uri()}?mode=ro", uri=True)) as conn:
        return list(
            conn.execute(
                "SELECT amount, description FROM treasury_transactions "
                "WHERE transaction_type = 'bot_stopped_release' ORDER BY id"
            )
        )


async def cut_delivery(stack: Stack, side: str, price: float) -> None:
    """가상 체결을 기록한 뒤 첫 발행의 앞에서 끊는다."""
    hold = Hold()
    hold.close()

    async def stuck(_event: Any) -> None:
        await hold.pass_by()

    publish = stack.applier.publish_direct
    stack.applier.publish_direct = stuck  # type: ignore[method-assign]
    run = asyncio.create_task(stack.order(side, price))
    try:
        await until(lambda: hold.seen, "기록이 끝나고 발행 앞에 섰다")
    finally:
        run.cancel()
        await asyncio.wait({run}, timeout=10)
        stack.applier.publish_direct = publish  # type: ignore[method-assign]
    assert run.cancelled()


async def fill(stack: Stack, side: str, price: float = PRICE) -> None:
    """체결을 기록하고 정산은 하지 않는다."""
    if stack.mode == VIRTUAL:
        await cut_delivery(stack, side, price)
    else:
        await stack.fill(await stack.order(side, price), 1.0, price)


async def unsettled(stack: Stack, price: float = PRICE) -> str:
    """체결이 기록되고 정산되지 않은 매수 하나를 세우고 그 주문의 ID를 준다."""
    known = set(stack.treasury.get_reservations(BOT))
    await fill(stack, "buy", price)
    (order_id,) = set(stack.treasury.get_reservations(BOT)) - known
    return order_id


# ── 재현 ──


async def test_a_stop_keeps_the_reservation_of_a_filled_live_buy(boot: Boot) -> None:
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    order_id = await unsettled(stack)
    before = funds(stack)
    assert before == (ALLOCATED - COST, COST, 0.0)
    await within(manager.stop_bot(BOT))
    assert funds(stack) == before
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: COST})
    assert released(stack) == []
    assert await stack.publisher.catch_up_once() == 1
    assert funds(stack) == await _never_stopped(boot, LIVE)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.problems() == []


async def test_a_stop_keeps_the_reservation_of_the_virtual_buy_it_cuts(
    boot: Boot,
) -> None:
    """봇의 실행이 낸 매수의 발행을 정지가 끊어도 예약은 남고 재전달이 정산한다."""
    stack = await boot(VIRTUAL, fund=True)
    manager = await stack.manage()
    hold = Hold()
    hold.close()
    publish = stack.applier.publish_direct

    async def slow(event: Any) -> None:
        await hold.pass_by()
        await publish(event)

    stack.applier.publish_direct = slow  # type: ignore[method-assign]
    stack.desk.signals = [signal("buy", PRICE)]
    stack.desk.gate.set()
    try:
        await until(lambda: hold.seen, "기록이 끝나고 발행 앞에 섰다")
        before = funds(stack)
        assert before == (ALLOCATED - COST, COST, 0.0)
        await within(manager.stop_bot(BOT))
    finally:
        hold.open()
    assert stack.treasury._in_submission == []
    assert funds(stack) == before
    assert list(stack.treasury.get_reservations(BOT).values()) == [pytest.approx(COST)]
    assert released(stack) == []
    assert await stack.publisher.catch_up_once() == 1
    assert funds(stack) == await _never_stopped(boot, VIRTUAL)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.problems() == []


async def _never_stopped(boot: Boot, mode: str) -> tuple[float, float, float]:
    """같은 매수를 정지 없이 정산한 봇의 값."""
    stack = await boot(mode, "never-stopped", fund=True)
    await stack.order("buy", PRICE)
    if mode == LIVE:
        await stack.fill_open()
        assert await stack.publisher.catch_up_once() == 1
    after = funds(stack)
    assert after == (ALLOCATED - SPENT[mode], 0.0, SPENT[mode])
    return after


# ── 정지의 길마다, 재기동 ──


@both
@pytest.mark.parametrize("how", ["stop", "suspend", "shutdown"])
async def test_every_way_of_stopping_keeps_it_until_it_settles(
    boot: Boot, mode: str, how: str
) -> None:
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    order_id = await unsettled(stack)
    before = funds(stack)
    if how == "stop":
        await within(manager.stop_bot(BOT))
    elif how == "suspend":
        await within(suspend(stack))
    else:
        await within(_shutdown(stack.services()))
        assert ledger_problems(stack.path, unpublished=1) == []
        stack = await boot(mode)
    assert manager._supervisors[BOT].state.stage is Stage.IDLE
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: COST})
    assert funds(stack) == before
    assert released(stack) == []
    assert await stack.publisher.catch_up_once() == 1
    assert funds(stack) == (ALLOCATED - SPENT[mode], 0.0, SPENT[mode])
    assert stack.problems() == []


@both
async def test_a_boot_after_a_kill_keeps_it_until_it_settles(
    boot: Boot, tmp_path: Path, mode: str
) -> None:
    """정산 앞에서 죽은 프로세스의 예약은 복원되고, 재전달 앞의 회수도 풀지 않는다."""
    stack = await boot(mode, fund=True)
    order_id = await unsettled(stack)
    before = funds(stack)
    copy_files(stack.path, tmp_path / "killed")
    again = await boot(mode, "killed")
    assert again.treasury.get_reservations(BOT) == pytest.approx({order_id: COST})
    await again.treasury.reclaim_bot_reservations(BOT)
    assert funds(again) == before
    assert await again.publisher.catch_up_once() == 1
    assert funds(again) == (ALLOCATED - SPENT[mode], 0.0, SPENT[mode])
    assert again.problems() == []


# ── 발행이나 정산이 끝내 실패하면 ──


def never_publishes(stack: Stack, order_id: str) -> None:
    """그 주문의 체결 이벤트의 발행만 늘 실패하는 버스로 바꾼다."""
    publish = stack.bus.publish

    async def broken(event: Any) -> None:
        if isinstance(event, OrderFilledEvent) and event.order_id == order_id:
            raise RuntimeError("발행 실패")
        await publish(event)

    stack.bus.publish = broken  # type: ignore[method-assign]


@both
async def test_a_fill_that_never_publishes_ties_the_money_until_the_delete(
    boot: Boot, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    """정지, 종료, 재기동이 풀지 않는다. 가용은 뒤에 줄 선 체결까지의 예약만큼 작다.

    실전의 삭제는 두 체결의 금액을 미할당에 더하지 않는다.
    """
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    orders = [await unsettled(stack), await unsettled(stack)]
    never_publishes(stack, orders[0])
    tied = (ALLOCATED - 2 * COST, 2 * COST, 0.0)
    assert await stack.publisher.catch_up_once() == 0
    [warned] = [r for r in caplog.records if "outbox 발행 실패" in r.getMessage()]
    assert (warned.levelname, orders[0] in warned.getMessage()) == ("WARNING", True)
    for _ in range(2):
        await within(manager.stop_bot(BOT))
        assert funds(stack) == tied
        await manager.start_bot(BOT)
        assert await stack.publisher.catch_up_once() == 0
    await within(_shutdown(stack.services()))
    stack = await boot(mode)
    never_publishes(stack, orders[0])
    assert await stack.publisher.catch_up_once() == 0
    manager = await stack.manage()
    await within(manager.stop_bot(BOT))
    assert funds(stack) == tied
    assert sorted(stack.treasury.get_reservations(BOT)) == sorted(orders)
    assert released(stack) == []
    unallocated = stack.treasury.unallocated
    await within(manager.delete_bot(BOT))
    assert stack.treasury.get_budget(BOT) is None
    assert stack.treasury.get_reservations(BOT) == {}
    given_back = ALLOCATED - (2 * PRICE if mode == LIVE else 0.0)
    assert stack.treasury.unallocated == unallocated + given_back


@both
@pytest.mark.parametrize("failed", ["running", "stopped"])
@pytest.mark.parametrize("freed_by", ["stop", "shutdown"])
async def test_a_fill_whose_settlement_failed_is_freed_by_the_next_stop(
    boot: Boot, mode: str, freed_by: str, failed: str
) -> None:
    """발행됐지만 정산되지 않은 체결의 예약은 정지가 풀고, 쓴 돈이 가용으로 보인다.

    실행 중에 정산이 실패했으면 그 실행의 정지가, 멈춘 뒤였으면 다음 실행의 정지가 푼다.
    """
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    await unsettled(stack)
    persist = stack.treasury._persist_fill_settlement

    async def broken(*_: Any) -> None:
        raise RuntimeError("저장 실패")

    if failed == "stopped":
        await within(manager.stop_bot(BOT))
    stack.treasury._persist_fill_settlement = broken  # type: ignore[method-assign]
    assert await stack.publisher.catch_up_once() == 1
    stack.treasury._persist_fill_settlement = persist  # type: ignore[method-assign]
    assert funds(stack) == (ALLOCATED - COST, COST, 0.0)
    if failed == "stopped":
        await within(manager.stop_bot(BOT))
        assert funds(stack) == (ALLOCATED - COST, COST, 0.0)
        await manager.start_bot(BOT)
    if freed_by == "stop":
        await within(manager.stop_bot(BOT))
    else:
        await within(_shutdown(stack.services()))
        stack = await boot(mode)
        assert await stack.publisher.catch_up_once() == 0
    assert released(stack) == [
        (pytest.approx(COST), "1건 예약 해제, 0건 유지(열린 주문)")
    ]
    assert funds(stack) == (ALLOCATED, 0.0, 0.0)


# ── 조회의 실패, 섞임, 읽는 차례 ──


@both
async def test_a_failed_lookup_keeps_the_reservation(
    boot: Boot, caplog: pytest.LogCaptureFixture, mode: str
) -> None:
    """발행 대기를 읽지 못하면 닫힌 주문의 예약도 남고, 다음 정지가 다시 본다."""
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    order_id = await unsettled(stack)
    assert await stack.treasury.reserve_for_order(BOT, "closed", CLOSED)
    before = funds(stack)
    read = stack.outbox.unpublished_order_ids

    async def down() -> list[str]:
        raise DatabaseError("읽기 실패")

    stack.outbox.unpublished_order_ids = down  # type: ignore[method-assign]
    await within(manager.stop_bot(BOT))
    assert set(stack.treasury.get_reservations(BOT)) == {order_id, "closed"}
    assert funds(stack) == before
    assert sum("추적 조회 실패" in r.getMessage() for r in caplog.records) == 2
    stack.outbox.unpublished_order_ids = read  # type: ignore[method-assign]
    await manager.start_bot(BOT)
    await within(manager.stop_bot(BOT))
    assert set(stack.treasury.get_reservations(BOT)) == {order_id}
    assert await stack.publisher.catch_up_once() == 1
    assert stack.problems() == []


async def add_bot(stack: Stack, bot_id: str = OTHER) -> None:
    """예산이 있는 봇을 하나 더 시작한다."""
    assert stack.manager is not None
    await stack.treasury.allocate(bot_id, ALLOCATED)
    await stack.manager.create_bot(
        BotConfig(
            bot_id=bot_id,
            strategy_id="s2",
            account_id=ACCOUNT,
            auto_restart=False,
            interval_seconds=10,
        ),
        stack.desk.strategy(),
        StrategyContext(
            bot_id=bot_id,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        ),
    )
    await stack.manager.start_bot(bot_id)


async def test_only_the_closed_order_is_freed(boot: Boot) -> None:
    """정산을 기다리는 것과 열린 것은 남아 열린 것으로 세고, 닫힌 것만 풀린다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    await add_bot(stack)
    waiting = await unsettled(stack)
    await stack.order("buy", PRICE)
    [opened] = await stack.tracker.get_open_orders(ACCOUNT)
    stack.broker.cancels = [False]
    assert await stack.treasury.reserve_for_order(BOT, "closed", CLOSED)
    assert await stack.treasury.reserve_for_order(OTHER, "other", CLOSED)
    await within(manager.stop_bot(BOT))
    assert stack.treasury.get_reservations(BOT) == pytest.approx(
        {waiting: COST, opened.order_id: COST}
    )
    assert funds(stack) == (ALLOCATED - 2 * COST, 2 * COST, 0.0)
    assert released(stack) == [(CLOSED, "1건 예약 해제, 2건 유지(열린 주문)")]
    assert stack.treasury.get_reservations(OTHER) == {"other": CLOSED}
    assert funds(stack, OTHER) == (ALLOCATED - CLOSED, CLOSED, 0.0)


@both
async def test_an_unsettled_sell_does_not_hold_the_other_reservations(
    boot: Boot, mode: str
) -> None:
    """매도의 정산만 기다리는 봇의 닫힌 주문의 예약은 풀린다."""
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    await stack.order("buy", PRICE)
    if mode == LIVE:
        await stack.fill_open()
        await stack.publisher.catch_up_once()
    await fill(stack, "sell")
    assert len(await stack.tracker.awaiting_settlement()) == 1
    assert await stack.treasury.reserve_for_order(BOT, "closed", CLOSED)
    await within(manager.stop_bot(BOT))
    assert stack.treasury.get_reservations(BOT) == {}
    assert released(stack) == [(CLOSED, "1건 예약 해제, 0건 유지(열린 주문)")]


async def test_a_fill_that_commits_while_the_tracker_is_read_is_kept(
    boot: Boot,
) -> None:
    """추적기의 답이 오기 전에 체결이 커밋돼도 그 답 뒤에 읽은 발행 대기가 남긴다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    placed = await stack.order("buy", PRICE)
    stack.broker.cancels = [False]
    [order_id] = stack.treasury.get_reservations(BOT)
    read = stack.tracker.get
    answers: list[str] = []

    async def reclaim(bot_id: str) -> None:
        stack.tracker.get = slow  # type: ignore[method-assign]
        await original(bot_id)

    async def slow(asked: str) -> Any:
        stack.tracker.get = read  # type: ignore[method-assign]
        await stack.fill(placed, 1.0, PRICE)
        found = await read(asked)
        assert found is not None
        answers.append(found.status)
        return found

    original = stack.treasury.reclaim_bot_reservations
    stack.treasury.reclaim_bot_reservations = reclaim  # type: ignore[method-assign]
    await within(manager.stop_bot(BOT))
    assert answers == ["filled"]
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: COST})
    assert await stack.publisher.catch_up_once() == 1
    assert stack.problems() == []


# ── 정지는 드레인을 기다리지 않는다 ──


@both
@pytest.mark.parametrize("how", ["stop", "suspend", "shutdown"])
async def test_a_stop_ends_while_the_delivery_is_stuck(
    boot: Boot, mode: str, how: str
) -> None:
    """앞선 체결의 구독자가 멈춰 있어도 정지가 끝나고, 놓은 뒤 둘 다 정산된다."""
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    await add_bot(stack)
    hold = Hold()
    hold.close()

    orders = [await unsettled(stack), await unsettled(stack)]

    async def stuck(event: Any) -> None:
        if event.order_id == orders[0]:
            await hold.pass_by()

    stack.bus.subscribe(OrderFilledEvent, stuck, priority=1_000)
    await stack.publisher.start()
    stack.publisher.notify()
    try:
        await until(lambda: hold.seen, "드레인이 구독자를 기다린다")
        assert stack.publisher._drain_lock.locked()
        await within(_stopping(stack, how))
        assert not hold.gate.is_set()
        assert manager._supervisors[BOT].state.stage is Stage.IDLE
        other = manager._supervisors[OTHER].state.stage
        assert (other is Stage.IDLE) == (how != "stop")
        assert set(stack.treasury.get_reservations(BOT)) == set(orders)
        assert funds(stack) == (ALLOCATED - 2 * COST, 2 * COST, 0.0)
    finally:
        hold.open()
    if how == "shutdown":
        stack = await boot(mode)
        assert await stack.publisher.catch_up_once() == 2
    await until(lambda: not stack.treasury.get_reservations(BOT), "정산됐다")
    spent = 2 * SPENT[mode]
    assert funds(stack) == (ALLOCATED - spent, 0.0, spent)


def _stopping(stack: Stack, how: str) -> Coroutine[Any, Any, Any]:
    assert stack.manager is not None
    if how == "stop":
        return stack.manager.stop_bot(BOT)
    return suspend(stack) if how == "suspend" else _shutdown(stack.services())


# ── 끝난 주문, 만료의 회수, 발행 대기의 많은 행과 오래된 행 ──

LOT = 10.0
LATE = 4.0
LOT_COST = round(LOT * COST, 4)
LATE_SPENT = LATE * PRICE


async def ended(stack: Stack, status: str = "expired") -> tuple[str, str]:
    """체결 없이 끝난 실전 매수 하나의 (주문의 ID, 증권사의 번호). 예약은 남아 있다."""
    known = set(stack.treasury.get_reservations(BOT))
    placed = await stack.order("buy", PRICE, LOT)
    (order_id,) = set(stack.treasury.get_reservations(BOT)) - known
    await stack.tracker.mark_terminal(order_id, status)
    return order_id, placed


async def add_rows(stack: Stack, *orders: str) -> None:
    """다른 주문들의 미발행 행. 드레인하지 않는 칸에서만 쓴다."""
    async with stack.db.transaction():
        for order in orders:
            await stack.outbox.enqueue(
                fill_dedup_key=make_fill_dedup_key(order, 1.0), payload={}
            )


@pytest.mark.parametrize("status", ["expired", "cancelled"])
async def test_a_stop_keeps_the_reservation_of_an_ended_order_with_a_late_fill(
    boot: Boot, status: str
) -> None:
    """끝난 주문이라도 늦은 부분 체결이 발행을 기다리면 남고, 그 정산이 모두 푼다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    order_id, placed = await ended(stack, status)
    await stack.fill(placed, LATE, PRICE)
    record = await stack.tracker.get(order_id)
    assert record is not None
    assert (record.status, record.recorded_filled_qty) == (status, LATE)
    before = funds(stack)
    assert before == (ALLOCATED - LOT_COST, LOT_COST, 0.0)
    await within(manager.stop_bot(BOT))
    assert funds(stack) == before
    assert released(stack) == []
    assert await stack.publisher.catch_up_once() == 1
    assert funds(stack) == (ALLOCATED - LATE_SPENT, 0.0, LATE_SPENT)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.problems() == []


async def test_a_failed_lookup_keeps_the_reservation_of_an_expired_order(
    boot: Boot, caplog: pytest.LogCaptureFixture
) -> None:
    """만료의 회수도 발행 대기를 읽지 못하면 풀지 않고, 그 체결의 정산이 푼다."""
    stack = await boot(LIVE, fund=True)
    _, placed = await ended(stack)
    await stack.fill(placed, LATE, PRICE)
    before = funds(stack)
    read = stack.outbox.unpublished_order_ids

    async def down() -> list[str]:
        raise DatabaseError("읽기 실패")

    stack.outbox.unpublished_order_ids = down  # type: ignore[method-assign]
    await stack.treasury._release_expired_reservations()
    assert funds(stack) == before
    assert sum("만료 주문 예약 회수 실패" in m for m in caplog.messages) == 1
    stack.outbox.unpublished_order_ids = read  # type: ignore[method-assign]
    await stack.treasury._release_expired_reservations()
    assert funds(stack) == before
    assert await stack.publisher.catch_up_once() == 1
    assert funds(stack) == (ALLOCATED - LATE_SPENT, 0.0, LATE_SPENT)


async def test_a_held_expiry_does_not_hold_the_other_expired_orders(
    boot: Boot,
) -> None:
    """하나를 미뤄도 그 앞과 뒤의 만료된 주문의 예약은 그 회차에 풀린다."""
    stack = await boot(LIVE, fund=True)
    await stack.treasury.allocate(BOT, 2 * ALLOCATED)
    await ended(stack)
    waiting, placed = await ended(stack)
    await ended(stack)
    await stack.fill(placed, LATE, PRICE)
    assert list(stack.treasury.get_reservations(BOT))[1] == waiting
    await stack.treasury._release_expired_reservations()
    assert stack.treasury.get_reservations(BOT) == pytest.approx({waiting: LOT_COST})
    assert funds(stack) == (3 * ALLOCATED - LOT_COST, LOT_COST, 0.0)


@both
@pytest.mark.parametrize("backlog", ["old", "many"])
async def test_an_old_row_or_one_among_many_still_keeps_the_reservation(
    boot: Boot, mode: str, backlog: str
) -> None:
    """발행이 오래 막혔거나 행이 많이 밀려도 그 매수의 예약은 남는다."""
    stack = await boot(mode, fund=True)
    manager = await stack.manage()
    if backlog == "many":
        await add_rows(stack, *(f"before-{n}" for n in range(150)))
    order_id = await unsettled(stack)
    if backlog == "many":
        await add_rows(stack, *(f"after-{n}" for n in range(150)))
    else:
        await stack.db.execute(
            "UPDATE fill_outbox SET created_at = datetime('now', '-400 days')"
        )
    before = funds(stack)
    await within(manager.stop_bot(BOT))
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: COST})
    assert funds(stack) == before
    assert released(stack) == []


@pytest.mark.parametrize("freed_by", ["stop", "expiry"])
async def test_the_row_of_a_similar_order_does_not_hold_the_reservation(
    boot: Boot, freed_by: str
) -> None:
    """ID의 일부만 같은 주문의 미발행 행은 끝난 주문의 예약을 붙들지 않는다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    order_id, _ = await ended(stack)
    await add_rows(stack, f"{order_id}2", order_id[:-1], f"a:{order_id}", order_id[1:])
    if freed_by == "stop":
        await within(manager.stop_bot(BOT))
    else:
        await stack.treasury._release_expired_reservations()
    assert stack.treasury.get_reservations(BOT) == {}
    assert funds(stack) == (ALLOCATED, 0.0, 0.0)
