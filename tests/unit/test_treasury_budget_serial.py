"""같은 봇의 예산 환수와 할당과 회수의 줄, 삭제 중인 봇의 예산 변경 거부 (#3673).

Treasury는 같은 봇의 ``release_budget``·``allocate``·``deallocate`` 를 차례로 처리한다.
삭제 중이거나 삭제가 멈춘 봇의 할당과 회수는 줄을 기다리지 않고 바로
``TREASURY_BOT_NOT_STOPPED`` 로 거부된다. DB 트랜잭션은 관문으로 붙잡고 기다림은
조건으로만 한다(실제 잠듦이나 정해진 양보가 없다).

결재의 예산 변경과 IPC의 예산 입구는 봇이 있는지와 요청한 계좌의 봇인지를 함께
확인하고, 같은 봇의 예산 수정은 지금의 할당액을 줄 안에서 읽는다 (#3690).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.approval.auto_approve import AutoApproveConfig, AutoApproveEvaluator
from ante.approval.handlers import build_executors, build_validators
from ante.approval.models import ApprovalStatus, ApprovalValidationError
from ante.approval.service import ApprovalService
from ante.bot import BotConfig
from ante.bot.exceptions import BotNotFoundError, BotStateConflict
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS, Stage
from ante.core import Database
from ante.core.account_id import InvalidAccountIdError
from ante.eventbus import EventBus
from ante.eventbus.events import OrderFilledEvent
from ante.main import _treasury_bot_status, _wire_bot_status_checkers
from ante.strategy import StrategyContext
from ante.treasury import Treasury
from ante.treasury.exceptions import BotNotStoppedError
from tests.unit.test_bot_entries_supervised import EntryRig
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    COOLDOWN,
    RUN_TIMEOUT,
    Calls,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Idle,
    Rig,
    Swallow,
    until,
)

ACCOUNT = "domestic"
BALANCE = 10_000_000.0
BUDGET = 1_000_000.0
DELETING = "deleting"
REFUSAL = "삭제 중인 봇입니다"


def parked_on_lock(task: asyncio.Task[Any]) -> bool:
    """태스크가 asyncio 잠금의 차례를 기다리는 중인지 돌려준다."""
    awaited: Any = task.get_coro()
    while awaited is not None:
        code = getattr(awaited, "cr_code", None)
        if (
            code is not None
            and code.co_name == "acquire"
            and Path(code.co_filename).parts[-2:] == ("asyncio", "locks.py")
        ):
            return True
        awaited = getattr(awaited, "cr_await", None)
    return False


class StoreDownError(Exception):
    """붙잡은 트랜잭션이 낸 가짜 저장소 오류."""


class HeldTransaction:
    """``db.transaction`` 의 첫 진입을 실제 트랜잭션 앞의 관문에서 붙잡는다."""

    def __init__(self, db: Database, *, fail: bool = False) -> None:
        self.db = db
        self.original = db.transaction
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.used = False
        self.fail = fail
        db.transaction = self._transaction  # type: ignore[method-assign]

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[Database]:
        if not self.used:
            self.used = True
            self.entered.set()
            await self.gate.wait()
            if self.fail:
                raise StoreDownError("저장소 오류")
        async with self.original() as conn:
            yield conn

    def restore(self) -> None:
        self.gate.set()
        del self.db.transaction


async def settled(task: asyncio.Task[Any]) -> None:
    """태스크가 끝났거나 잠금의 차례를 기다릴 때까지 기다린다."""
    await until(lambda: task.done() or parked_on_lock(task))


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "serial.db"))
    await database.connect()
    try:
        yield database
    finally:
        await asyncio.wait_for(database.close(), 5.0)


@pytest.fixture
def statuses() -> dict[str, str]:
    return {}


@pytest.fixture
async def treasury(db: Database, statuses: dict[str, str]) -> Treasury:
    made = Treasury(
        db=db,
        eventbus=EventBus(),
        account_id=ACCOUNT,
        bot_status_checker=lambda bot_id: statuses.get(bot_id, ""),
    )
    await made.initialize()
    await made.set_account_balance(BALANCE)
    await made.allocate("bot-a", BUDGET)
    return made


async def _row(db: Database, bot_id: str, account: str = ACCOUNT) -> float | None:
    row = await db.fetch_one(
        "SELECT allocated FROM bot_budgets WHERE bot_id = ? AND account_id = ?",
        (bot_id, account),
    )
    return None if row is None else float(row["allocated"])


async def _cancel(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ── 줄: Treasury 홀로 ──


async def test_g_two_releases_of_one_bot_credit_the_budget_once(
    db: Database, treasury: Treasury
) -> None:
    held = HeldTransaction(db)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await until(held.entered.is_set)
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await settled(tasks[1])
        held.gate.set()
        first, second = await asyncio.wait_for(asyncio.gather(*tasks), 5)
    finally:
        held.restore()
        for task in tasks:
            await _cancel(task)
    assert (first, second) == (BUDGET, 0.0)
    assert treasury.unallocated == pytest.approx(BALANCE)
    assert treasury.get_budget("bot-a") is None
    assert await _row(db, "bot-a") is None


async def test_g_release_waiting_behind_a_failed_release_takes_the_restored_budget(
    db: Database, treasury: Treasury
) -> None:
    held = HeldTransaction(db, fail=True)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await until(held.entered.is_set)
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await settled(tasks[1])
        held.gate.set()
        with pytest.raises(StoreDownError):
            await asyncio.wait_for(tasks[0], 5)
        assert await asyncio.wait_for(tasks[1], 5) == BUDGET
    finally:
        held.restore()
        for task in tasks:
            await _cancel(task)
    assert treasury.get_budget("bot-a") is None
    assert await _row(db, "bot-a") is None
    assert treasury.unallocated == pytest.approx(BALANCE)


async def test_i1_allocate_during_a_held_release_keeps_memory_db_and_pool_in_step(
    db: Database, treasury: Treasury
) -> None:
    held = HeldTransaction(db)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await until(held.entered.is_set)
        tasks.append(asyncio.ensure_future(treasury.allocate("bot-a", 300_000.0)))
        await settled(tasks[1])
        held.gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
    finally:
        held.restore()
        for task in tasks:
            await _cancel(task)
    budget = treasury.get_budget("bot-a")
    assert budget is not None and budget.allocated == pytest.approx(300_000.0)
    assert await _row(db, "bot-a") == pytest.approx(300_000.0)
    assert treasury.unallocated == pytest.approx(BALANCE - 300_000.0)


@pytest.mark.parametrize("operation", ["allocate", "deallocate"])
async def test_i2_deleting_bot_is_refused_at_once_while_release_holds_the_line(
    db: Database, treasury: Treasury, statuses: dict[str, str], operation: str
) -> None:
    held = HeldTransaction(db)
    release: asyncio.Task[Any] | None = None
    try:
        release = asyncio.ensure_future(treasury.release_budget("bot-a"))
        await until(held.entered.is_set)
        statuses["bot-a"] = DELETING
        with pytest.raises(BotNotStoppedError, match=REFUSAL) as refused:
            await asyncio.wait_for(getattr(treasury, operation)("bot-a", 1.0), 5)
        assert refused.value.code == "TREASURY_BOT_NOT_STOPPED"
        assert not release.done()
        held.gate.set()
        assert await asyncio.wait_for(release, 5) == BUDGET
    finally:
        held.restore()
        if release is not None:
            await _cancel(release)
    assert treasury.unallocated == pytest.approx(BALANCE)
    assert treasury.get_budget("bot-a") is None


async def test_i2_waiting_call_is_refused_when_the_bot_turns_deleting_in_line(
    db: Database, treasury: Treasury, statuses: dict[str, str]
) -> None:
    held = HeldTransaction(db)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await until(held.entered.is_set)
        tasks.append(asyncio.ensure_future(treasury.allocate("bot-a", 300_000.0)))
        await until(lambda: parked_on_lock(tasks[1]))
        statuses["bot-a"] = DELETING
        held.gate.set()
        await asyncio.wait_for(tasks[0], 5)
        with pytest.raises(BotNotStoppedError, match=REFUSAL):
            await asyncio.wait_for(tasks[1], 5)
    finally:
        held.restore()
        for task in tasks:
            await _cancel(task)
    assert treasury.get_budget("bot-a") is None
    assert await _row(db, "bot-a") is None
    assert treasury.unallocated == pytest.approx(BALANCE)


async def test_i4_other_bot_and_settlement_do_not_wait_for_the_line(
    db: Database, treasury: Treasury
) -> None:
    await treasury.allocate("bot-b", BUDGET)
    assert await treasury.reserve_for_order("bot-b", "ord-b", 100_000.0)
    held = HeldTransaction(db)
    release: asyncio.Task[Any] | None = None
    try:
        release = asyncio.ensure_future(treasury.release_budget("bot-a"))
        await until(held.entered.is_set)
        await asyncio.wait_for(treasury.allocate("bot-b", 200_000.0), 5)
        await asyncio.wait_for(treasury.deallocate("bot-b", 100_000.0), 5)
        filled = OrderFilledEvent(
            order_id="ord-b",
            bot_id="bot-b",
            account_id=ACCOUNT,
            symbol="005930",
            side="buy",
            quantity=1.0,
            price=50_000.0,
        )
        await asyncio.wait_for(treasury._on_order_filled(filled), 5)
        await asyncio.wait_for(treasury.reclaim_bot_reservations("bot-a"), 5)
        assert not release.done()
        held.gate.set()
        await asyncio.wait_for(release, 5)
    finally:
        held.restore()
        if release is not None:
            await _cancel(release)
    budget = treasury.get_budget("bot-b")
    assert budget is not None and budget.allocated == pytest.approx(1_100_000.0)
    assert budget.reserved == pytest.approx(0.0)


async def test_i5_cancelled_waiter_and_cancelled_holder_leave_the_line_usable(
    db: Database, treasury: Treasury
) -> None:
    held = HeldTransaction(db)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks.append(asyncio.ensure_future(treasury.release_budget("bot-a")))
        await until(held.entered.is_set)
        tasks.append(asyncio.ensure_future(treasury.allocate("bot-a", 300_000.0)))
        await until(lambda: parked_on_lock(tasks[1]))
        await _cancel(tasks[1])
        await _cancel(tasks[0])
    finally:
        held.restore()
        for task in tasks:
            await _cancel(task)
    budget = treasury.get_budget("bot-a")
    assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    assert treasury.unallocated == pytest.approx(BALANCE - BUDGET)
    await asyncio.wait_for(treasury.allocate("bot-a", 300_000.0), 5)
    assert await asyncio.wait_for(treasury.release_budget("bot-a"), 5) == (
        BUDGET + 300_000.0
    )
    assert treasury.unallocated == pytest.approx(BALANCE)
    assert await _row(db, "bot-a") is None


# ── 입구: 관리자와 운영의 콜백 ──


class BudgetRig(EntryRig):
    """입구의 틀에 운영의 상태 확인 콜백과 결재의 Treasury를 잇는다."""

    def wire(self) -> None:
        super().wire()
        self.check_all()
        self.approval = SimpleNamespace(
            bot_manager=self.manager, treasury_manager=self.treasuries
        )

    def check_all(self) -> None:
        """관리자의 Treasury 전부에 운영의 상태 확인 콜백을 잇는다."""
        _wire_bot_status_checkers(self.treasuries, self.manager)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[BudgetRig]:
    database = Database(str(tmp_path / "entries.db"))
    await database.connect()
    made = BudgetRig(database, tmp_path)
    await made.setup()
    made.wire()
    try:
        yield made
    finally:
        await made.shut()
        await made.stops.stop()
        await asyncio.wait_for(database.close(), 5.0)


@pytest.fixture
async def old(tmp_path: Path) -> AsyncIterator[Rig]:
    database = Database(str(tmp_path / "old.db"))
    await database.connect()
    made = Rig(database, tmp_path)
    await made.setup(supervised=False)
    _wire_bot_status_checkers(made.treasuries, made.manager)
    try:
        yield made
    finally:
        await made.shut()
        await made.stops.stop()
        await asyncio.wait_for(database.close(), 5.0)


async def _held_at_save(rig: BudgetRig) -> tuple[asyncio.Event, asyncio.Task[Any]]:
    """예산을 받은 봇의 삭제를 환수 뒤 저장의 단계에서 붙잡는다."""
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    deleting = asyncio.ensure_future(rig.send("bot.remove", bot_id=BOT))
    await until(
        lambda: rig.gated.saving != [] and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
    )
    assert rig.sup().state.stage is Stage.DELETING
    return gate, deleting


async def _held_before_refund(
    rig: BudgetRig,
) -> tuple[asyncio.Event, asyncio.Task[Any]]:
    """예산을 받은 봇의 삭제를 환수 앞의 주문 취소에서 붙잡는다."""
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    await rig.seed("ord-1")
    gate = asyncio.Event()
    rig.cancel_gate = gate
    deleting = asyncio.ensure_future(rig.send("bot.remove", bot_id=BOT))
    await until(lambda: rig.cancel_seen != [])
    assert rig.sup().state.stage is Stage.DELETING
    return gate, deleting


async def test_i3_ipc_allocate_between_refund_and_save_leaves_no_budget(
    rig: BudgetRig,
) -> None:
    gate, deleting = await _held_at_save(rig)
    try:
        reply = await rig.send(
            "treasury.allocate", account_id=ACCT, bot_id=BOT, amount=300_000.0
        )
        assert rig.code(reply) == "TREASURY_BOT_NOT_STOPPED"
        assert REFUSAL in reply["error"]["message"]
    finally:
        gate.set()
        done = await asyncio.wait_for(deleting, 5)
    assert done["status"] == "ok"
    assert rig.manager.get_bot(BOT) is None
    assert rig.treasury.get_budget(BOT) is None
    assert await _row(rig.db, BOT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_ipc_deallocate_before_the_refund_is_refused(rig: BudgetRig) -> None:
    gate, deleting = await _held_before_refund(rig)
    try:
        reply = await rig.send(
            "treasury.deallocate", account_id=ACCT, bot_id=BOT, amount=100_000.0
        )
        assert rig.code(reply) == "TREASURY_BOT_NOT_STOPPED"
        budget = rig.treasury.get_budget(BOT)
        assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    finally:
        gate.set()
        done = await asyncio.wait_for(deleting, 5)
    assert done["status"] == "ok"
    assert rig.treasury.get_budget(BOT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_approval_budget_change_of_a_deleting_bot_fails_its_execution(
    rig: BudgetRig,
) -> None:
    gate, deleting = await _held_before_refund(rig)
    params = {"bot_id": BOT, "account_id": ACCT, "amount": 2_000_000}
    try:
        checks = build_validators(rig.approval)["budget_change"](
            {**params, "current": int(BUDGET)}
        )
        assert [(c.grade, c.reviewer) for c in checks] == [
            ("fail", "system:bot_manager")
        ]
        with pytest.raises(BotNotStoppedError, match=REFUSAL):
            await rig.exec("budget_change", **params)
        budget = rig.treasury.get_budget(BOT)
        assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    finally:
        gate.set()
        await asyncio.wait_for(deleting, 5)
    assert rig.treasury.get_budget(BOT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_manager_budget_update_of_a_deleting_bot_never_reaches_treasury(
    rig: BudgetRig,
) -> None:
    gate, deleting = await _held_before_refund(rig)
    try:
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(rig.manager.update_bot(BOT, budget=2_000_000.0), 5)
        budget = rig.treasury.get_budget(BOT)
        assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    finally:
        gate.set()
        await asyncio.wait_for(deleting, 5)
    assert rig.treasury.get_budget(BOT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_stalled_delete_refuses_ipc_allocate_and_deallocate(
    rig: BudgetRig,
) -> None:
    gate, deleting = await _held_at_save(rig)
    executor = rig.manager._executors[BOT]
    try:
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        reply = await asyncio.wait_for(deleting, 5)
        assert rig.code(reply) == "BOT_STATE_CONFLICT"
        assert rig.sup().state.stage is Stage.DELETE_STALLED
        assert rig.manager.is_bot_deleting(BOT)
        for command in ("treasury.allocate", "treasury.deallocate"):
            refused = await rig.send(
                command, account_id=ACCT, bot_id=BOT, amount=100_000.0
            )
            assert rig.code(refused) == "TREASURY_BOT_NOT_STOPPED", command
            assert REFUSAL in refused["error"]["message"]
    finally:
        gate.set()
        await until(lambda: executor.orphans == frozenset())
    await until(lambda: BOT not in rig.manager._supervisors, 5)
    assert executor in rig.manager._retired
    assert rig.treasury.get_budget(BOT) is None
    assert await _row(rig.db, BOT) is None


async def test_status_of_a_resting_bot_is_its_display_status(rig: BudgetRig) -> None:
    await rig.create()
    assert not rig.manager.is_bot_deleting(BOT)
    assert not rig.manager.is_bot_deleting("missing")
    assert _treasury_bot_status(rig.manager, ACCT, BOT) == "created"
    with pytest.raises(BotNotFoundError):
        _treasury_bot_status(rig.manager, ACCT, "missing")
    await rig.treasury.allocate(BOT, BUDGET)
    await rig.treasury.deallocate(BOT, 100_000.0)


async def test_old_path_deleting_bot_reads_as_deleting(old: Rig) -> None:
    await old.create()
    gate = asyncio.Event()
    old.gated.gates.append(gate)
    deleting = asyncio.ensure_future(old.manager.delete_bot(BOT))
    try:
        await until(lambda: old.gated.saving != [])
        assert old.manager.is_bot_deleting(BOT)
        assert _treasury_bot_status(old.manager, ACCT, BOT) == DELETING
        with pytest.raises(BotNotStoppedError, match=REFUSAL):
            await asyncio.wait_for(old.treasury.allocate(BOT, BUDGET), 5)
    finally:
        gate.set()
        await asyncio.wait_for(deleting, 5)
    assert old.treasury.get_budget(BOT) is None
    assert old.treasury.unallocated == pytest.approx(BALANCE)


# ── update_budget 의 이른 끝: 변경 0, 미할당 부족 ──


async def _budget_change(rig: BudgetRig, how: str) -> None:
    """``how`` 의 입구로 예산을 바꾼다(목표는 지금 할당액이거나 미할당 초과)."""
    budget = rig.treasury.get_budget(BOT)
    current = budget.allocated if budget else 0.0
    entry, size = how.split("_")
    target = current if size == "same" else rig.treasury.unallocated + current + 1
    if entry == "update":
        await asyncio.wait_for(rig.treasury.update_budget(BOT, target), 5)
    else:
        params = {"bot_id": BOT, "account_id": ACCT, "amount": int(target)}
        await rig.exec("budget_change", **params)


CHANGES = ["update_same", "update_over", "approval_same", "approval_over"]


@pytest.mark.parametrize("how", CHANGES)
async def test_budget_change_of_a_deleting_bot_is_refused_before_any_early_end(
    rig: BudgetRig, how: str
) -> None:
    gate, deleting = await _held_before_refund(rig)
    try:
        unallocated = rig.treasury.unallocated
        with pytest.raises(BotNotStoppedError, match=REFUSAL) as refused:
            await _budget_change(rig, how)
        assert refused.value.code == "TREASURY_BOT_NOT_STOPPED"
        budget = rig.treasury.get_budget(BOT)
        assert budget is not None and budget.allocated == pytest.approx(BUDGET)
        assert rig.treasury.unallocated == pytest.approx(unallocated)
    finally:
        gate.set()
        await asyncio.wait_for(deleting, 5)
    assert rig.treasury.get_budget(BOT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


@pytest.mark.parametrize("how", CHANGES)
async def test_budget_change_of_a_stalled_delete_is_refused_before_any_early_end(
    rig: BudgetRig, how: str
) -> None:
    gate, deleting = await _held_at_save(rig)
    executor = rig.manager._executors[BOT]
    try:
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        reply = await asyncio.wait_for(deleting, 5)
        assert rig.code(reply) == "BOT_STATE_CONFLICT"
        assert rig.sup().state.stage is Stage.DELETE_STALLED
        with pytest.raises(BotNotStoppedError, match=REFUSAL) as refused:
            await _budget_change(rig, how)
        assert refused.value.code == "TREASURY_BOT_NOT_STOPPED"
        assert rig.treasury.get_budget(BOT) is None
        assert rig.treasury.unallocated == pytest.approx(BALANCE)
    finally:
        gate.set()
        await until(lambda: executor.orphans == frozenset())
    await until(lambda: BOT not in rig.manager._supervisors, 5)
    assert executor in rig.manager._retired
    assert await _row(rig.db, BOT) is None


async def test_zero_change_update_of_a_resting_bot_still_succeeds(
    rig: BudgetRig,
) -> None:
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    await asyncio.wait_for(rig.treasury.update_budget(BOT, BUDGET), 5)
    budget = rig.treasury.get_budget(BOT)
    assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    assert rig.treasury.unallocated == pytest.approx(BALANCE - BUDGET)


# ── 같은 봇의 예산 수정 둘이 줄에서 겹침 ──


async def test_two_budget_updates_waiting_in_line_end_at_the_target(
    db: Database, treasury: Treasury
) -> None:
    target = 3_000_000.0
    line = treasury._bot_line("bot-a")
    await line.acquire()
    tasks: list[asyncio.Task[Any]] = []
    try:
        for _ in range(2):
            tasks.append(asyncio.ensure_future(treasury.update_budget("bot-a", target)))
        await until(lambda: all(parked_on_lock(task) for task in tasks))
        line.release()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
    finally:
        if line.locked():
            line.release()
        for task in tasks:
            await _cancel(task)
    budget = treasury.get_budget("bot-a")
    assert budget is not None and budget.allocated == pytest.approx(target)
    assert await _row(db, "bot-a") == pytest.approx(target)
    assert treasury.unallocated == pytest.approx(BALANCE - target)
    rows = await db.fetch_all(
        "SELECT amount FROM treasury_transactions "
        "WHERE bot_id = ? AND transaction_type = 'allocate'",
        ("bot-a",),
    )
    assert [float(row["amount"]) for row in rows] == [BUDGET, target - BUDGET]


# ── 예산 변경의 대상: 봇의 존재와 계좌 ──

OTHER = "acc-other"
OTHER_BOT = "bot-other"
GHOST = "bot-ghost"
RAISED = 2_000_000


async def _other_account(rig: BudgetRig) -> Treasury:
    """다른 계좌의 Treasury와 그 계좌의 예산을 받은 봇을 더한다."""
    made = Treasury(db=rig.db, eventbus=rig.bus, account_id=OTHER)
    await made.initialize()
    await made.set_account_balance(BALANCE)
    rig.treasuries._treasuries[OTHER] = made
    rig.check_all()
    ctx = StrategyContext(
        bot_id=OTHER_BOT,
        data_provider=FakeDataProvider(),
        portfolio=FakePortfolioView(),
        order_view=FakeOrderView(),
    )
    config = BotConfig(
        bot_id=OTHER_BOT,
        strategy_id=f"s-{OTHER_BOT}",
        account_id=OTHER,
        step_timeout_seconds=RUN_TIMEOUT,
        restart_cooldown_seconds=COOLDOWN,
        max_restart_attempts=2,
    )
    await rig.manager.create_bot(config, Idle, ctx)
    await made.allocate(OTHER_BOT, BUDGET)
    return made


async def _deleted(rig: BudgetRig) -> None:
    """예산을 받은 봇을 만들고 삭제를 끝낸다."""
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    done = await rig.send("bot.remove", bot_id=BOT)
    assert done["status"] == "ok"
    assert rig.manager.get_bot(BOT) is None


async def _approvals(
    rig: BudgetRig, *, checked: bool = True, auto: bool = False
) -> ApprovalService:
    """실제 검증기와 실행기의 결재 서비스(``checked`` 가 거짓이면 검증 없이 저장)."""

    async def allocated(account_id: str, bot_id: str) -> float | None:
        budget = rig.treasuries.get(account_id).get_budget(bot_id)
        return budget.allocated if budget else 0.0

    evaluator = AutoApproveEvaluator(
        config=AutoApproveConfig(enabled=auto, budget_change_max=5_000_000),
        allocation_resolver=allocated,
    )
    service = ApprovalService(
        db=rig.db,
        eventbus=rig.bus,
        executors=build_executors(rig.approval),
        validators=build_validators(rig.approval) if checked else {},
        auto_approve_evaluator=evaluator,
    )
    await service.initialize()
    return service


async def _ledger(rig: BudgetRig) -> list[Any]:
    """예산 행과 Treasury 마다의 미할당과 메모리의 예산."""
    rows = await rig.db.fetch_all(
        "SELECT bot_id, account_id, allocated, available FROM bot_budgets "
        "ORDER BY bot_id"
    )
    memory = sorted(
        (
            treasury.account_id,
            treasury.unallocated,
            sorted(
                (bot_id, budget.allocated, budget.available)
                for bot_id, budget in treasury._budgets.items()
            ),
        )
        for treasury in rig.treasuries.list_all()
    )
    return [[tuple(row) for row in rows], memory]


def _change(bot_id: str, account_id: str = ACCT) -> dict[str, Any]:
    return {"bot_id": bot_id, "account_id": account_id, "amount": RAISED}


async def _request(service: ApprovalService, params: dict[str, Any]) -> Any:
    return await asyncio.wait_for(
        service.create(
            type="budget_change", requester="agent", title="예산", params=params
        ),
        5,
    )


TARGETS = ["ghost", "deleted", "other_account"]


async def _target(rig: BudgetRig, which: str) -> dict[str, Any]:
    """확인에 걸리는 대상의 결재 매개변수."""
    if which == "ghost":
        await rig.create()
        return _change(GHOST)
    if which == "deleted":
        await _deleted(rig)
        return _change(BOT)
    await _other_account(rig)
    return _change(OTHER_BOT)


@pytest.mark.parametrize("auto", [False, True], ids=["pending", "auto"])
@pytest.mark.parametrize("which", TARGETS)
async def test_budget_change_request_for_an_unfit_bot_is_refused(
    rig: BudgetRig, which: str, auto: bool
) -> None:
    """없는 봇, 삭제된 봇, 다른 계좌의 봇의 예산 변경 요청은 결재로 남지 않는다."""
    params = await _target(rig, which)
    service = await _approvals(rig, auto=auto)
    before = await _ledger(rig)
    with pytest.raises(ApprovalValidationError) as refused:
        await _request(service, params)
    assert refused.value.code == "APPROVAL_VALIDATION_ERROR"
    assert await service.list_approvals() == []
    assert await _ledger(rig) == before


@pytest.mark.parametrize("which", TARGETS)
async def test_stored_budget_change_for_an_unfit_bot_fails_at_approval(
    rig: BudgetRig, which: str
) -> None:
    """저장된 대기 결재도 승인의 실행에서 같은 확인으로 실패하고 예산이 그대로다."""
    params = await _target(rig, which)
    stored = await _request(await _approvals(rig, checked=False), params)
    service = await _approvals(rig)
    before = await _ledger(rig)
    done = await asyncio.wait_for(service.approve(stored.id), 5)
    assert done.status == ApprovalStatus.EXECUTION_FAILED
    assert done.history[-1]["action"] == "execution_failed"
    assert await _ledger(rig) == before


async def test_bot_deleted_between_request_and_approval_fails_the_execution(
    rig: BudgetRig,
) -> None:
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    service = await _approvals(rig)
    pending = await _request(service, _change(BOT))
    assert pending.status == ApprovalStatus.PENDING
    done = await rig.send("bot.remove", bot_id=BOT)
    assert done["status"] == "ok"
    approved = await asyncio.wait_for(service.approve(pending.id), 5)
    assert approved.status == ApprovalStatus.EXECUTION_FAILED
    assert "Bot not found" in approved.history[-1]["detail"]
    assert rig.treasury.get_budget(BOT) is None
    assert await _row(rig.db, BOT, ACCT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_auto_approved_budget_change_of_a_resting_bot_still_applies(
    rig: BudgetRig,
) -> None:
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    service = await _approvals(rig, auto=True)
    done = await _request(service, _change(BOT))
    assert done.status == ApprovalStatus.APPROVED
    assert done.resolved_by == "system:auto_approve"
    assert await _row(rig.db, BOT, ACCT) == pytest.approx(RAISED)
    assert rig.treasury.unallocated == pytest.approx(BALANCE - RAISED)


async def test_zero_change_update_of_an_unfit_bot_is_refused(rig: BudgetRig) -> None:
    await _other_account(rig)
    before = await _ledger(rig)
    with pytest.raises(BotNotFoundError) as missing:
        await asyncio.wait_for(rig.treasury.update_budget(GHOST, 0.0), 5)
    assert missing.value.code == "BOT_NOT_FOUND"
    with pytest.raises(InvalidAccountIdError) as foreign:
        await asyncio.wait_for(rig.treasury.update_budget(OTHER_BOT, 0.0), 5)
    assert foreign.value.code == "VALIDATION_ERROR"
    assert await _ledger(rig) == before


@pytest.mark.parametrize("command", ["treasury.allocate", "treasury.deallocate"])
async def test_ipc_call_waiting_in_line_for_a_bot_that_left_the_list_is_refused(
    rig: BudgetRig, command: str
) -> None:
    """줄을 기다리는 사이 관리자의 목록에서 빠진 봇의 할당과 회수는 BOT_NOT_FOUND다."""
    bot = await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)
    before = await _ledger(rig)
    line = rig.treasury._bot_line(BOT)
    await line.acquire()
    call: asyncio.Task[Any] | None = None
    try:
        call = asyncio.ensure_future(
            rig.send(command, account_id=ACCT, bot_id=BOT, amount=100_000.0)
        )
        waiting = call
        await until(lambda: parked_on_lock(waiting))
        rig.manager._bots.pop(BOT)
        line.release()
        reply = await asyncio.wait_for(call, 5)
    finally:
        rig.manager._bots[BOT] = bot
        if line.locked():
            line.release()
        if call is not None:
            await _cancel(call)
    assert rig.code(reply) == "BOT_NOT_FOUND"
    assert await _ledger(rig) == before


async def test_resting_bot_budget_entries_keep_their_answers(rig: BudgetRig) -> None:
    await rig.create()
    await _other_account(rig)
    edited = await asyncio.wait_for(rig.manager.update_bot(BOT, budget=BUDGET), 5)
    assert edited.bot_id == BOT
    assert await _row(rig.db, BOT, ACCT) == pytest.approx(BUDGET)
    for command in ("treasury.allocate", "treasury.deallocate"):
        reply = await rig.send(command, account_id=ACCT, bot_id=BOT, amount=1_000.0)
        assert reply["status"] == "ok", reply
        missing = await rig.send(command, account_id=ACCT, bot_id=GHOST, amount=1.0)
        assert rig.code(missing) == "BOT_NOT_FOUND"
        assert missing["error"]["message"] == f"Bot not found: {GHOST}"
        foreign = await rig.send(command, account_id=ACCT, bot_id=OTHER_BOT, amount=1.0)
        assert rig.code(foreign) == "VALIDATION_ERROR"
        assert foreign["error"]["message"] == (
            f"(ipc.{command}) bot_id={OTHER_BOT!r} 의 account_id는 "
            f"{OTHER!r} 인데 요청은 {ACCT!r} 입니다. "
            "다른 계좌의 예산을 변경할 수 없습니다."
        )
    assert await _row(rig.db, BOT, ACCT) == pytest.approx(BUDGET)
