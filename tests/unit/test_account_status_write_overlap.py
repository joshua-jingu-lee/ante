"""서버가 읽은 뒤 DB에서 삭제 상태가 된 계좌에 서버의 상태 쓰기가 덮지 않는지.

실제 임시 ``Database`` 의 두 연결(서버 쪽·명령 쪽)을 쓴다. 겹침은 순서로
확정하고, 케이스마다 겹침이 일어났음을 단언한다(sleep·양보 횟수에 기대지 않는다).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from ante.account.errors import AccountDeletedException
from ante.account.models import Account, AccountStatus
from ante.account.service import AccountService
from ante.core import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    BotStopEvent,
    NotificationEvent,
    OrderRequestEvent,
)
from ante.rule import RuleEngine
from ante.rule.base import RuleAction

REASON = "테스트 사유"
ACTOR = "tester"
STATUS_SQL = "SELECT status FROM accounts WHERE account_id = ?"


class _Bus:
    """발행된 이벤트를 모은다."""

    def __init__(self) -> None:
        self.events: list[object] = []

    async def publish(self, event: object) -> None:
        self.events.append(event)

    def subscribe(self, *args: Any, **kwargs: Any) -> None:
        return None

    def summary(self) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        for event in self.events:
            if isinstance(event, NotificationEvent):
                out.append(("notify", event.title, event.message))
            elif isinstance(event, AccountSuspendedEvent):
                out.append(("suspended", event.account_id, event.reason))
            elif isinstance(event, AccountActivatedEvent):
                out.append(("activated", event.account_id, event.activated_by))
            else:
                out.append((type(event).__name__, "", ""))
        return out


@contextlib.asynccontextmanager
async def _open(path: str) -> AsyncIterator[Database]:
    database = Database(path)
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


def _account(account_id: str) -> Account:
    return Account(
        account_id=account_id,
        name="테스트",
        exchange="TEST",
        currency="KRW",
        broker_type="test",
        credentials={"app_key": "test", "app_secret": "test"},
    )


async def _db_status(database: Database, account_id: str) -> str:
    row = await database.fetch_one(STATUS_SQL, (account_id,))
    assert row is not None
    return str(row["status"])


class _World:
    """서버 쪽 서비스와 명령 쪽 연결."""

    def __init__(self, server: AccountService, bus: _Bus, cmd_db: Database) -> None:
        self.server = server
        self.bus = bus
        self.cmd_db = cmd_db

    async def delete_from_command_side(self, account_id: str) -> None:
        cmd = AccountService(self.cmd_db, EventBus())
        await cmd.initialize()
        await cmd.delete(account_id, deleted_by="cmd")

    async def assert_overlapped(self, account_id: str) -> None:
        memory = self.server.get_sync(account_id)
        assert memory is not None
        assert memory.status != AccountStatus.DELETED
        assert await _db_status(self.cmd_db, account_id) == "deleted"


@pytest.fixture
async def world(tmp_path) -> AsyncIterator[_World]:
    path = str(tmp_path / "account_status_overlap.db")
    async with _open(path) as server_db, _open(path) as cmd_db:
        seed = AccountService(cmd_db, EventBus())
        await seed.initialize()
        for account_id in ("acc-a", "acc-b", "acc-c"):
            await seed.create(_account(account_id))
        bus = _Bus()
        server = AccountService(server_db, bus)  # type: ignore[arg-type]
        await server.initialize()
        server.mark_runtime_started()
        yield _World(server, bus, cmd_db)


async def test_suspend_of_account_deleted_after_read_keeps_deleted(
    world: _World,
) -> None:
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")

    with pytest.raises(AccountDeletedException) as info:
        await world.server.suspend("acc-b", REASON, ACTOR)

    assert info.value.code == "ACCOUNT_DELETED"
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"
    assert world.bus.summary() == [("suspended", "acc-b", REASON)]
    memory = world.server.get_sync("acc-b")
    assert memory is not None
    assert memory.status == AccountStatus.SUSPENDED
    assert not world.server.has_unpersisted_suspensions()


async def test_deleted_account_suspend_cut_while_publishing_ends_deleted_on_resend(
    world: _World,
) -> None:
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")
    held = asyncio.Event()
    gate = asyncio.Event()
    publish = world.bus.publish

    async def holding(event: object) -> None:
        if isinstance(event, AccountSuspendedEvent) and not held.is_set():
            held.set()
            await gate.wait()
        await publish(event)

    world.bus.publish = holding  # type: ignore[method-assign]
    task = asyncio.ensure_future(world.server.suspend("acc-b", REASON, ACTOR))
    try:
        await asyncio.wait_for(held.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        gate.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    assert world.bus.events == []
    assert world.server.has_unpersisted_suspensions()

    with pytest.raises(AccountDeletedException):
        await world.server.suspend("acc-b", REASON, ACTOR)

    assert world.bus.summary() == [("suspended", "acc-b", REASON)]
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"
    assert not world.server.has_unpersisted_suspensions()


async def test_activate_of_account_deleted_after_read_keeps_deleted(
    world: _World,
) -> None:
    await world.server.suspend("acc-b", REASON, ACTOR)
    world.bus.events.clear()
    memory = world.server.get_sync("acc-b")
    assert memory is not None
    before = (memory.status, memory.updated_at)
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")

    with pytest.raises(AccountDeletedException) as info:
        await world.server.activate("acc-b", ACTOR)

    assert info.value.code == "ACCOUNT_DELETED"
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"
    assert world.bus.events == []
    assert (memory.status, memory.updated_at) == before


async def test_suspend_all_skips_account_deleted_after_read(world: _World) -> None:
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")

    results = await world.server.suspend_all(REASON, ACTOR)

    assert [r["account_id"] for r in results] == ["acc-a", "acc-c"]
    assert all(r["changed"] for r in results)
    assert await _db_status(world.cmd_db, "acc-a") == "suspended"
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"
    assert await _db_status(world.cmd_db, "acc-c") == "suspended"
    suspended = [e[1] for e in world.bus.summary() if e[0] == "suspended"]
    assert suspended == ["acc-a", "acc-b", "acc-c"]
    notified = [e[2] for e in world.bus.summary() if e[0] == "notify"]
    assert len(notified) == 2
    assert all("acc-b" not in message for message in notified)
    assert not world.server.has_unpersisted_suspensions()

    second = await world.server.suspend_all(REASON, ACTOR)
    assert second == [
        {
            "account_id": account_id,
            "previous_status": "suspended",
            "status": "suspended",
            "changed": False,
        }
        for account_id in ("acc-a", "acc-b", "acc-c")
    ]
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"

    from ante.account.errors import AccountAlreadySuspendedError

    with pytest.raises(AccountAlreadySuspendedError):
        await world.server.suspend("acc-b", REASON, ACTOR)
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"


async def test_activate_all_skips_account_deleted_after_read(world: _World) -> None:
    await world.server.suspend_all(REASON, ACTOR)
    world.bus.events.clear()
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")

    results = await world.server.activate_all(ACTOR)

    assert [r["account_id"] for r in results] == ["acc-a", "acc-c"]
    assert all(r["changed"] for r in results)
    assert await _db_status(world.cmd_db, "acc-a") == "active"
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"
    assert await _db_status(world.cmd_db, "acc-c") == "active"
    activated = [e[1] for e in world.bus.summary() if e[0] == "activated"]
    assert activated == ["acc-a", "acc-c"]
    memory = world.server.get_sync("acc-b")
    assert memory is not None
    assert memory.status == AccountStatus.SUSPENDED


async def test_kill_switch_records_accounts_around_deleted_one(
    world: _World,
) -> None:
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")
    order: list[str] = []
    blocked_before_first_write = asyncio.Event()
    execute = world.server._db.execute

    async def recording_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
        if sql.lstrip().startswith("UPDATE accounts SET status"):
            if not order:
                statuses = {
                    a: world.server.get_sync(a).status  # type: ignore[union-attr]
                    for a in ("acc-a", "acc-b", "acc-c")
                }
                if all(s == AccountStatus.SUSPENDED for s in statuses.values()):
                    blocked_before_first_write.set()
            order.append(str(params[-1]))
        await execute(sql, params)

    world.server._db.execute = recording_execute  # type: ignore[method-assign]

    await world.server.suspend_all(REASON, ACTOR)

    assert blocked_before_first_write.is_set()
    assert order == ["acc-a", "acc-b", "acc-c"]
    assert await _db_status(world.cmd_db, "acc-a") == "suspended"
    assert await _db_status(world.cmd_db, "acc-c") == "suspended"
    assert await _db_status(world.cmd_db, "acc-b") == "deleted"


async def test_rule_engine_halt_of_account_deleted_after_read_continues(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    await world.delete_from_command_side("acc-b")
    await world.assert_overlapped("acc-b")
    engine = RuleEngine(
        eventbus=world.bus,  # type: ignore[arg-type]
        account_id="acc-b",
        account_service=world.server,
    )
    event = OrderRequestEvent(
        account_id="acc-b",
        bot_id="bot1",
        strategy_id="s1",
        symbol="005930",
        side="buy",
        quantity=10.0,
        order_type="market",
        price=50000.0,
    )

    with caplog.at_level(logging.WARNING):
        await engine._execute_actions(
            [RuleAction.HALT_ACCOUNT, RuleAction.STOP_BOT], event
        )

    assert await _db_status(world.cmd_db, "acc-b") == "deleted"
    assert [type(e).__name__ for e in world.bus.events] == [
        "AccountSuspendedEvent",
        "BotStopEvent",
    ]
    stop = world.bus.events[-1]
    assert isinstance(stop, BotStopEvent)
    assert stop.bot_id == "bot1"
    assert any(
        r.levelno == logging.WARNING and r.name == "ante.rule.engine"
        for r in caplog.records
    )


async def test_rule_engine_other_errors_still_propagate() -> None:
    class _Failing:
        async def suspend(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("boom")

    bus = _Bus()
    engine = RuleEngine(
        eventbus=bus,  # type: ignore[arg-type]
        account_id="acc-x",
        account_service=_Failing(),  # type: ignore[arg-type]
    )
    event = OrderRequestEvent(
        account_id="acc-x",
        bot_id="bot1",
        strategy_id="s1",
        symbol="005930",
        side="buy",
        quantity=10.0,
        order_type="market",
        price=50000.0,
    )
    with pytest.raises(RuntimeError):
        await engine._execute_actions(
            [RuleAction.HALT_ACCOUNT, RuleAction.STOP_BOT], event
        )
    assert bus.events == []


async def _run_plain(world: _World) -> list[Any]:
    out: list[Any] = []
    await world.server.suspend("acc-a", REASON, ACTOR)
    await world.server.activate("acc-a", ACTOR)
    out.append(await world.server.suspend_all(REASON, ACTOR))
    out.append(await world.server.activate_all(ACTOR))
    for account_id in ("acc-a", "acc-b", "acc-c"):
        out.append(await _db_status(world.cmd_db, account_id))
    out.append(world.bus.summary())
    return out


async def test_plain_paths_without_overlap_are_unchanged(world: _World) -> None:
    out = await _run_plain(world)

    flow = [
        (
            "notify",
            "거래 상태 변경 (킬 스위치)",
            f"계좌 `{a}` 정지(SUSPENDED)\n사유: {REASON}\n실행: `{ACTOR}`",
        )
        for a in ("acc-a",)
    ]
    assert out[0] == [
        {
            "account_id": a,
            "previous_status": "active",
            "status": "suspended",
            "changed": True,
        }
        for a in ("acc-a", "acc-b", "acc-c")
    ]
    assert out[1] == [
        {
            "account_id": a,
            "previous_status": "suspended",
            "status": "active",
            "changed": True,
        }
        for a in ("acc-a", "acc-b", "acc-c")
    ]
    assert out[2:5] == ["active", "active", "active"]
    events = out[5]
    assert events[0] == flow[0]
    assert events[1] == ("suspended", "acc-a", REASON)
    assert events[2] == ("activated", "acc-a", ACTOR)
    assert events[3] == (
        "notify",
        "거래 상태 변경 (킬 스위치 해제)",
        f"계좌 `acc-a` 재활성(ACTIVE)\n실행: `{ACTOR}`",
    )
    assert len(events) == 4 + 6 + 6


def _fail_status_read(service: AccountService) -> list[str]:
    failed: list[str] = []
    fetch_one = service._db.fetch_one

    async def failing_fetch_one(sql: str, params: tuple[Any, ...] = ()) -> Any:
        if sql == STATUS_SQL:
            failed.append(str(params[0]))
            raise RuntimeError("read failed")
        return await fetch_one(sql, params)

    service._db.fetch_one = failing_fetch_one  # type: ignore[method-assign]
    return failed


async def test_suspend_when_status_read_fails_follows_plain_path(
    world: _World,
) -> None:
    failed = _fail_status_read(world.server)

    await world.server.suspend("acc-a", REASON, ACTOR)

    assert failed == ["acc-a"]
    assert world.bus.summary() == [
        (
            "notify",
            "거래 상태 변경 (킬 스위치)",
            f"계좌 `acc-a` 정지(SUSPENDED)\n사유: {REASON}\n실행: `{ACTOR}`",
        ),
        ("suspended", "acc-a", REASON),
    ]
    memory = world.server.get_sync("acc-a")
    assert memory is not None
    assert memory.status == AccountStatus.SUSPENDED
    assert await _db_status(world.cmd_db, "acc-a") == "suspended"
    assert not world.server.has_unpersisted_suspensions()


async def test_suspend_all_when_status_read_fails_follows_plain_path(
    world: _World,
) -> None:
    failed = _fail_status_read(world.server)

    results = await world.server.suspend_all(REASON, ACTOR)

    assert failed == ["acc-a", "acc-b", "acc-c"]
    assert results == [
        {
            "account_id": a,
            "previous_status": "active",
            "status": "suspended",
            "changed": True,
        }
        for a in ("acc-a", "acc-b", "acc-c")
    ]
    for account_id in ("acc-a", "acc-b", "acc-c"):
        assert await _db_status(world.cmd_db, account_id) == "suspended"
    suspended = [e[1] for e in world.bus.summary() if e[0] == "suspended"]
    assert suspended == ["acc-a", "acc-b", "acc-c"]
    assert not world.server.has_unpersisted_suspensions()


async def test_activate_when_status_read_fails_follows_plain_path(
    world: _World,
) -> None:
    await world.server.suspend("acc-a", REASON, ACTOR)
    world.bus.events.clear()
    failed = _fail_status_read(world.server)

    await world.server.activate("acc-a", ACTOR)

    assert failed == ["acc-a"]
    assert world.bus.summary() == [
        ("activated", "acc-a", ACTOR),
        (
            "notify",
            "거래 상태 변경 (킬 스위치 해제)",
            f"계좌 `acc-a` 재활성(ACTIVE)\n실행: `{ACTOR}`",
        ),
    ]
    memory = world.server.get_sync("acc-a")
    assert memory is not None
    assert memory.status == AccountStatus.ACTIVE
    assert await _db_status(world.cmd_db, "acc-a") == "active"
    assert not world.server.has_unpersisted_suspensions()
