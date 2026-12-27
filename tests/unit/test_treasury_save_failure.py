"""저장이 실패한 할당과 회수와 예산 변경은 메모리와 DB에 남지 않는다 (#3757).

- 전수 칸: 연산, 계좌의 모드, 저장이 끝나는 꼴, 그 꼴이 닿는 문장의 조합이다. 실제
  ``Database`` 의 쓰기 연결에서 그 문장 하나만 실패나 취소로 바꾼다.
- 길마다: 예산을 바꾸는 입구(IPC의 할당과 회수, 결재의 예산 변경, 봇 설정 수정의
  예산)의 답과 다시 낸 명령을 본다.
- 겹침: 저장을 기다리는 할당과 회수에 다른 자금의 연산을 겹친다.

DB 쓰기의 붙듦은 관문으로만 하고 기다림은 기한이 있는 조건으로만 한다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.approval.models import ApprovalStatus
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import OrderFilledEvent
from ante.treasury import Treasury
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import ACCT, BOT, Calls, Swallow
from tests.unit.test_treasury_budget_serial import (
    BUDGET,
    BudgetRig,
    _approvals,
    _request,
)

ACCOUNT = "domestic"
BALANCE = 1_000.0
A, B, NEW = "bot-a", "bot-b", "bot-new"
FIELDS = ("allocated", "available", "reserved", "spent", "returned", "last_updated")

OPS: dict[str, tuple[Callable[[Treasury], Awaitable[None]], str, float]] = {
    "allocate": (lambda t: t.allocate(A, 100.0), A, 100.0),
    "allocate_new": (lambda t: t.allocate(NEW, 100.0), NEW, 100.0),
    "deallocate": (lambda t: t.deallocate(A, 100.0), A, -100.0),
    "update_up": (lambda t: t.update_budget(A, 600.0), A, 100.0),
    "update_down": (lambda t: t.update_budget(A, 400.0), A, -100.0),
}
"연산마다의 (호출, 봇, 할당액의 증감)."

STATEMENTS = (
    "BEGIN",
    "INSERT INTO bot_budgets",
    "INSERT INTO treasury_transactions",
    "COMMIT",
)
ENDS = ("fail", "cancel_before", "cancel_during")


class Fault:
    """쓰기 연결에서 그 문장의 첫 실행 하나를 실패나 취소로 바꾼다."""

    def __init__(self, db: Database, statement: str, end: str = "fail") -> None:
        writer = db._writer
        assert writer is not None
        self.writer: Any = writer
        self.statement = statement
        self.end = end
        self.hits = 0
        self.execute = writer.execute
        self.commit = writer.commit
        self.writer.execute = self._execute
        self.writer.commit = self._commit

    async def _end(self, run: Callable[[], Awaitable[Any]]) -> Any:
        if self.end == "fail":
            raise sqlite3.OperationalError("disk I/O error")
        if self.end == "cancel_before":
            raise asyncio.CancelledError
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return await run()

    def _execute(self, sql: str, params: Any = ()) -> Any:
        if not self.hits and sql.lstrip().startswith(self.statement):
            self.hits += 1
            return self._end(lambda: self.execute(sql, params))
        return self.execute(sql, params)

    async def _commit(self) -> None:
        if not self.hits and self.statement == "COMMIT":
            self.hits += 1
            await self._end(self.commit)
            return
        await self.commit()

    def restore(self) -> None:
        self.writer.execute = self.execute
        self.writer.commit = self.commit


class HeldSave:
    """첫 예산 행의 저장을 트랜잭션 안에서 붙들었다가 보내거나 실패시킨다."""

    def __init__(self, db: Database, fail: bool) -> None:
        writer = db._writer
        assert writer is not None
        self.writer: Any = writer
        self.fail = fail
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.execute = writer.execute
        self.writer.execute = self._execute

    async def _hold(self, sql: str, params: Any) -> Any:
        await self.gate.wait()
        if self.fail:
            raise sqlite3.OperationalError("disk I/O error")
        return await self.execute(sql, params)

    def _execute(self, sql: str, params: Any = ()) -> Any:
        if not self.entered.is_set() and sql.lstrip().startswith(
            "INSERT INTO bot_budgets"
        ):
            self.entered.set()
            return self._hold(sql, params)
        return self.execute(sql, params)

    def restore(self) -> None:
        self.gate.set()
        self.writer.execute = self.execute


def _memory(treasury: Treasury) -> tuple[Any, ...]:
    return (
        treasury.account_balance,
        treasury.unallocated,
        {
            b.bot_id: tuple(getattr(b, name) for name in FIELDS)
            for b in treasury.list_budgets()
        },
        {bot: treasury.get_reservations(bot) for bot in (A, B, NEW)},
    )


async def _stored(db: Database) -> tuple[list[Any], ...]:
    return (
        await db.fetch_all("SELECT * FROM bot_budgets ORDER BY bot_id"),
        await db.fetch_all("SELECT * FROM treasury_reservations ORDER BY order_id"),
        await db.fetch_all("SELECT * FROM treasury_state"),
        await db.fetch_all("SELECT * FROM treasury_transactions ORDER BY id"),
    )


async def _boot(db: Database, mode: TradingMode) -> Treasury:
    treasury = Treasury(
        db=db, eventbus=EventBus(), account_id=ACCOUNT, trading_mode=mode
    )
    await treasury.initialize()
    return treasury


def _fill(order_id: str, cost: float) -> OrderFilledEvent:
    return OrderFilledEvent(
        order_id=order_id,
        bot_id=A,
        account_id=ACCOUNT,
        symbol="005930",
        side="buy",
        quantity=1.0,
        price=cost,
    )


async def _funded(db: Database, mode: TradingMode) -> Treasury:
    """봇의 할당 500, 예약 60, 미할당 500인 Treasury."""
    treasury = await _boot(db, mode)
    await treasury.set_account_balance(BALANCE)
    await treasury.allocate(A, 500.0)
    assert await treasury.reserve_for_order(A, "ord-open", 60.0)
    return treasury


def _held_by(treasury: Treasury) -> float:
    """미할당의 산식이 계좌의 잔고에서 빼는 봇들의 몫."""
    if treasury._is_live():
        return sum(b.available + b.reserved for b in treasury.list_budgets())
    return sum(b.allocated for b in treasury.list_budgets())


async def _reap(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "save_failure.db"))
    await database.connect()
    try:
        yield database
    finally:
        await asyncio.wait_for(database.close(), 5)


# ── 전수 칸 ──


@pytest.mark.parametrize("mode", list(TradingMode))
@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("statement", STATEMENTS)
async def test_failed_save_leaves_the_budget_and_the_retry_applies_once(
    db: Database, mode: TradingMode, op: str, end: str, statement: str
) -> None:
    """저장이 어느 문장에서 끝나도 예산이 앞과 같고 다시 낸 명령은 한 번만 반영된다."""
    call, bot, change = OPS[op]
    treasury = await _funded(db, mode)
    memory, stored = _memory(treasury), await _stored(db)
    allocated = treasury._allocated_of(bot)
    unallocated = treasury.unallocated

    fault = Fault(db, statement, end)
    try:
        task = asyncio.ensure_future(call(treasury))
        await asyncio.wait({task}, timeout=5)
    finally:
        fault.restore()
        await _reap(task)
    assert fault.hits == 1
    if end == "fail":
        assert isinstance(task.exception(), sqlite3.OperationalError)
    else:
        assert task.cancelled()

    assert _memory(treasury) == memory
    assert treasury.account_balance == treasury.unallocated + _held_by(treasury)
    if statement == "COMMIT" and end == "cancel_during":
        rows = {r["bot_id"]: r["allocated"] for r in (await _stored(db))[0]}
        assert rows[bot] == allocated + change
        return
    assert await _stored(db) == stored

    await asyncio.wait_for(call(treasury), 5)
    assert treasury._allocated_of(bot) == allocated + change
    assert treasury.unallocated == unallocated - change
    log = (await _stored(db))[3]
    assert [r["amount"] for r in log[len(stored[3]) :]] == [abs(change)]
    assert _memory(await _boot(db, mode)) == _memory(treasury)


@pytest.mark.parametrize("op", OPS)
async def test_budget_change_does_not_write_the_account_state(
    db: Database, op: str
) -> None:
    """할당과 회수는 계좌 상태의 행을 쓰지 않는다."""
    treasury = await _funded(db, TradingMode.VIRTUAL)
    fault = Fault(db, "INSERT INTO treasury_state")
    try:
        await asyncio.wait_for(OPS[op][0](treasury), 5)
    finally:
        fault.restore()
    assert fault.hits == 0


# ── 길마다 ──


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[BudgetRig]:
    database = Database(str(tmp_path / "routes.db"))
    await database.connect()
    made = BudgetRig(database, tmp_path)
    try:
        await made.setup()
        made.wire()
        await made.create()
        await made.treasury.allocate(BOT, BUDGET)
        yield made
    finally:
        await made.close()


async def _allocated(db: Database) -> float:
    row = await db.fetch_one(
        "SELECT allocated FROM bot_budgets WHERE bot_id = ?", (BOT,)
    )
    assert row is not None
    return float(row["allocated"])


ROUTES = {
    "treasury.allocate": (
        {"account_id": ACCT, "bot_id": BOT, "amount": 100_000.0},
        BUDGET + 100_000.0,
    ),
    "treasury.deallocate": (
        {"account_id": ACCT, "bot_id": BOT, "amount": 100_000.0},
        BUDGET - 100_000.0,
    ),
    "bot.update": (
        {"bot_id": BOT, "updates": {"name": "renamed", "budget": 2 * BUDGET}},
        2 * BUDGET,
    ),
}


@pytest.mark.parametrize("command", ROUTES)
@pytest.mark.parametrize("statement", STATEMENTS[1:3])
async def test_ipc_budget_change_whose_save_fails_is_an_error_and_can_be_retried(
    rig: BudgetRig, command: str, statement: str
) -> None:
    args, target = ROUTES[command]
    bot = rig.manager.get_bot(BOT)
    assert bot is not None
    config = bot.config
    unallocated = rig.treasury.unallocated
    fault = Fault(rig.db, statement)
    try:
        reply = await rig.send(command, **args)
    finally:
        fault.restore()
    assert fault.hits == 1
    assert rig.code(reply) == "EXECUTION_ERROR"
    assert rig.treasury._allocated_of(BOT) == BUDGET
    assert rig.treasury.unallocated == unallocated
    assert await _allocated(rig.db) == BUDGET
    assert bot.config is config

    again = await rig.send(command, **args)
    assert again["status"] == "ok", again
    assert rig.treasury._allocated_of(BOT) == target
    assert await _allocated(rig.db) == target
    assert rig.treasury.unallocated == unallocated + BUDGET - target


@pytest.mark.parametrize("target", [2 * BUDGET, BUDGET / 2])
@pytest.mark.parametrize("statement", STATEMENTS[1:3])
async def test_approved_budget_change_whose_save_fails_applies_when_approved_again(
    rig: BudgetRig, target: float, statement: str
) -> None:
    service = await _approvals(rig)
    params = {"bot_id": BOT, "account_id": ACCT, "amount": int(target)}
    pending = await _request(service, params)
    unallocated = rig.treasury.unallocated
    fault = Fault(rig.db, statement)
    try:
        failed = await asyncio.wait_for(service.approve(pending.id), 5)
    finally:
        fault.restore()
    assert fault.hits == 1
    assert failed.status == ApprovalStatus.EXECUTION_FAILED
    assert rig.treasury._allocated_of(BOT) == BUDGET
    assert rig.treasury.unallocated == unallocated
    assert await _allocated(rig.db) == BUDGET

    done = await asyncio.wait_for(service.approve(pending.id), 5)
    assert done.status == ApprovalStatus.APPROVED
    assert rig.treasury._allocated_of(BOT) == target
    assert await _allocated(rig.db) == target
    assert rig.treasury.unallocated == unallocated + BUDGET - target


# ── 겹침 ──

CHANGE = 200.0


async def _other_bot(treasury: Treasury, op: str) -> bool:
    from ante.treasury.exceptions import TreasuryInsufficientUnallocatedError

    try:
        await treasury.allocate(B, 400.0 if op == "allocate" else 600.0)
    except TreasuryInsufficientUnallocatedError:
        return False
    return True


async def _filled(treasury: Treasury, op: str) -> bool:
    await treasury._on_order_filled(_fill("ord-open", 40.0))
    return True


async def _synced(treasury: Treasury, op: str) -> bool:
    cash = treasury.unallocated + _held_by(treasury) + 1_000.0
    await treasury.sync_balance({"cash": cash, "cash_d2": cash})
    return True


async def _cancelled(treasury: Treasury, op: str) -> bool:
    await treasury.release_reservation(A, "ord-open")
    return True


OVERLAPS: dict[str, Callable[[Treasury, str], Awaitable[bool]]] = {
    "reserve_within": lambda t, op: t.reserve_for_order(A, "ord-new", 50.0),
    "reserve_beyond": lambda t, op: t.reserve_for_order(
        A, "ord-new", 500.0 if op == "allocate" else 300.0
    ),
    "fill": _filled,
    "cancel": _cancelled,
    "sync": _synced,
    "other_bot": _other_bot,
}


@pytest.mark.parametrize("fails", [True, False], ids=["save_fails", "saved"])
@pytest.mark.parametrize("mode", list(TradingMode))
@pytest.mark.parametrize("op", ["allocate", "deallocate"])
@pytest.mark.parametrize("overlap", OVERLAPS)
async def test_funds_stay_consistent_when_another_operation_overlaps_the_save(
    db: Database, mode: TradingMode, op: str, overlap: str, fails: bool
) -> None:
    """저장을 기다리는 할당과 회수에 겹친 연산의 변화가 남고 메모리와 DB가 같다."""
    treasury = await _boot(db, mode)
    await treasury.set_account_balance(BALANCE)
    await treasury.allocate(A, 500.0)
    assert await treasury.reserve_for_order(A, "ord-done", 100.0)
    await treasury._on_order_filled(_fill("ord-done", 80.0))
    assert await treasury.reserve_for_order(A, "ord-open", 60.0)
    budget = treasury.get_budget(A)
    assert budget is not None
    assert (budget.available, budget.reserved, treasury.unallocated) == (360, 60, 500)

    held = HeldSave(db, fails)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks.append(asyncio.ensure_future(getattr(treasury, op)(A, CHANGE)))
        await until(lambda: held.entered.is_set() or tasks[0].done(), seconds=5)
        assert held.entered.is_set()
        # 할당은 저장되기 전에 가용에 보이지 않고, 회수는 저장되기 전에 가용에서 빠진다.
        assert budget.available == (360 if op == "allocate" else 160)
        tasks.append(asyncio.ensure_future(OVERLAPS[overlap](treasury, op)))
        await until(lambda: tasks[1].done() or bool(db._write_lock._waiters), seconds=5)
        held.gate.set()
        done, _ = await asyncio.wait(tasks, timeout=5)
        assert len(done) == 2
    finally:
        held.restore()
        await _reap(*tasks)

    assert (tasks[0].exception() is not None) is fails
    accepted = tasks[1].result()
    change = 0.0 if fails else (CHANGE if op == "allocate" else -CHANGE)
    expected = {
        "allocated": 500.0 + change,
        "available": 360.0 + change,
        "reserved": 60.0,
        "spent": 80.0,
        "returned": 0.0,
    }
    unallocated = 500.0 - change
    if overlap == "reserve_within":
        assert accepted
        expected["available"] -= 50.0
        expected["reserved"] += 50.0
    elif overlap == "reserve_beyond":
        assert not accepted
    elif overlap == "fill":
        expected |= {"available": 380.0 + change, "reserved": 0.0, "spent": 120.0}
    elif overlap == "cancel":
        expected |= {"available": 420.0 + change, "reserved": 0.0}
    elif overlap == "sync":
        unallocated += 1_000.0
    else:
        # 다른 봇의 할당은 끝난 뒤의 미할당으로 받거나 거부한다.
        assert accepted is (fails if op == "allocate" else not fails)
        if accepted:
            unallocated -= 400.0 if op == "allocate" else 600.0

    assert {name: getattr(budget, name) for name in expected} == expected
    assert treasury.unallocated == unallocated >= 0
    assert budget.available >= 0
    rows = await db.fetch_all("SELECT * FROM bot_budgets ORDER BY bot_id")
    stored = {r["bot_id"]: {name: r[name] for name in expected} for r in rows}
    assert stored == {
        b.bot_id: {name: getattr(b, name) for name in expected}
        for b in treasury.list_budgets()
    }
    again = await _boot(db, mode)
    assert again.get_reservations(A) == treasury.get_reservations(A)
    if overlap == "sync" or mode is TradingMode.VIRTUAL:
        assert again.unallocated == treasury.unallocated
