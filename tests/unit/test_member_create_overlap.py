"""겹친 멤버 생성이 유일성의 판정을 함께 통과하지 않는지.

실제 임시 ``Database``·``MemberService`` 를 쓴다. 겹침은 대기로 확정한다 — 두
호출이 모두 사전 판정의 읽기를 마친 뒤에야 둘 다 진행한다(sleep·양보 횟수에
기대지 않는다).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.core import Database
from ante.core import database as core_database
from ante.member.errors import MemberAlreadyExistsError
from ante.member.models import MemberRole, MemberType
from ante.member.service import MemberService

MASTER_CHECK_SQL = "SELECT member_id FROM members WHERE role = ?"
GET_SQL = "SELECT * FROM members WHERE member_id = ?"
TIMEOUT = 15.0
OWNER = "owner"
MASTER_ERROR = "master가 이미 존재합니다"


class _Bus:
    """발행된 이벤트를 (태스크, 타입 이름)으로 모은다."""

    def __init__(self) -> None:
        self.events: list[tuple[asyncio.Task[Any] | None, str]] = []

    async def publish(self, event: object) -> None:
        self.events.append((asyncio.current_task(), type(event).__name__))


class _Gate:
    """사전 판정의 읽기를 두 호출이 모두 마칠 때까지 붙잡는다."""

    def __init__(self, sql: str, params: tuple[Any, ...]) -> None:
        self.sql = sql
        self.params = params
        self.reads = 0
        self.both_read = asyncio.Event()
        self.writes: dict[asyncio.Task[Any] | None, Any] = {}
        self.writes_started = 0
        self.both_writing = asyncio.Event()

    def install(self, db: Database) -> None:
        fetch_one = db.fetch_one
        execute = db.execute
        execute_fetch_one = db.execute_fetch_one

        async def gated_fetch_one(sql: str, params: tuple[Any, ...] = ()) -> Any:
            row = await fetch_one(sql, params)
            if (
                sql == self.sql
                and params == self.params
                and not self.both_read.is_set()
            ):
                self.reads += 1
                if self.reads >= 2:
                    self.both_read.set()
                await self.both_read.wait()
            return row

        def _mark_write(sql: str) -> bool:
            if not sql.lstrip().startswith("INSERT INTO members"):
                return False
            self.writes_started += 1
            if self.writes_started >= 2:
                self.both_writing.set()
            return True

        async def gated_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            write = _mark_write(sql)
            await execute(sql, params)
            if write:
                self.writes[asyncio.current_task()] = "executed"

        async def gated_execute_fetch_one(
            sql: str, params: tuple[Any, ...] = ()
        ) -> Any:
            write = _mark_write(sql)
            row = await execute_fetch_one(sql, params)
            if write:
                self.writes[asyncio.current_task()] = row
            return row

        db.fetch_one = gated_fetch_one  # type: ignore[method-assign]
        db.execute = gated_execute  # type: ignore[method-assign]
        db.execute_fetch_one = gated_execute_fetch_one  # type: ignore[method-assign]


@pytest.fixture
async def db_path(tmp_path) -> str:
    return str(tmp_path / "create_overlap.db")


@contextlib.asynccontextmanager
async def _open(path: str):
    database = Database(path)
    await database.connect()
    try:
        yield database
    finally:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(database.close(), timeout=5.0)


async def _gather(
    first: Callable[[], Awaitable[Any]], second: Callable[[], Awaitable[Any]]
) -> tuple[list[Any], list[asyncio.Task[Any]]]:
    tasks = [asyncio.create_task(first()), asyncio.create_task(second())]
    results = await asyncio.wait_for(
        asyncio.gather(*tasks, return_exceptions=True), timeout=TIMEOUT
    )
    return list(results), tasks


async def _master_rows(path: str) -> list[str]:
    async with _open(path) as database:
        rows = await database.fetch_all(
            "SELECT member_id FROM members WHERE role = ?", (MemberRole.MASTER,)
        )
    return [row["member_id"] for row in rows]


def _split(results: list[Any], tasks: list[asyncio.Task[Any]]) -> tuple[Any, Any]:
    winners = [
        (task, value)
        for task, value in zip(tasks, results, strict=True)
        if not isinstance(value, BaseException)
    ]
    losers = [
        (task, value)
        for task, value in zip(tasks, results, strict=True)
        if isinstance(value, BaseException)
    ]
    assert len(winners) == 1, results
    assert len(losers) == 1, results
    return winners[0], losers[0]


def _assert_master_loser(loser: Any) -> None:
    exc = loser[1]
    assert type(exc) is ValueError, repr(exc)
    assert str(exc) == MASTER_ERROR


@pytest.mark.parametrize("same_id", [False, True], ids=["distinct", "same"])
async def test_overlapping_master_bootstrap_in_one_database_leaves_one_master(
    db_path: str, same_id: bool
) -> None:
    bus = _Bus()
    gate = _Gate(MASTER_CHECK_SQL, (MemberRole.MASTER,))
    async with _open(db_path) as database:
        service = MemberService(database, bus)  # type: ignore[arg-type]
        await service.initialize()
        gate.install(database)
        second_id = "boss-a" if same_id else "boss-b"
        results, tasks = await _gather(
            lambda: service.bootstrap_master("boss-a", "fake-pass-123", emoji=""),
            lambda: service.bootstrap_master(second_id, "fake-pass-456", emoji=""),
        )

    assert gate.both_read.is_set()
    assert gate.reads == 2
    winner, loser = _split(results, tasks)
    _assert_master_loser(loser)
    assert gate.writes.get(loser[0]) is None
    assert [task for task, _ in bus.events] == [winner[0]]
    assert [name for _, name in bus.events] == ["MemberRegisteredEvent"]
    assert await _master_rows(db_path) == [winner[1][0].member_id]


@pytest.mark.parametrize("same_id", [False, True], ids=["distinct", "same"])
async def test_overlapping_master_bootstrap_on_two_connections_leaves_one_master(
    db_path: str, same_id: bool
) -> None:
    gate = _Gate(MASTER_CHECK_SQL, (MemberRole.MASTER,))
    buses = [_Bus(), _Bus()]
    async with _open(db_path) as db_a, _open(db_path) as db_b:
        svc_a = MemberService(db_a, buses[0])  # type: ignore[arg-type]
        svc_b = MemberService(db_b, buses[1])  # type: ignore[arg-type]
        await svc_a.initialize()
        await svc_b.initialize()
        gate.install(db_a)
        gate.install(db_b)

        blocker = sqlite3.connect(db_path, timeout=0, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        released = False

        async def release_when_both_write() -> None:
            nonlocal released
            await gate.both_writing.wait()
            blocker.execute("COMMIT")
            released = True

        releaser = asyncio.create_task(release_when_both_write())
        second_id = "boss-a" if same_id else "boss-b"
        try:
            results, tasks = await _gather(
                lambda: svc_a.bootstrap_master("boss-a", "fake-pass-123", emoji=""),
                lambda: svc_b.bootstrap_master(second_id, "fake-pass-456", emoji=""),
            )
            await asyncio.wait_for(releaser, timeout=TIMEOUT)
        finally:
            releaser.cancel()
            blocker.close()

    assert released
    assert gate.both_read.is_set()
    assert gate.writes_started == 2
    winner, loser = _split(results, tasks)
    assert not isinstance(loser[1], sqlite3.OperationalError), repr(loser[1])
    _assert_master_loser(loser)
    assert gate.writes.get(loser[0]) is None
    events = buses[0].events + buses[1].events
    assert [task for task, _ in events] == [winner[0]]
    assert [name for _, name in events] == ["MemberRegisteredEvent"]
    assert await _master_rows(db_path) == [winner[1][0].member_id]


def _error_shape(exc: BaseException) -> tuple[Any, ...]:
    return (type(exc), getattr(exc, "code", None), str(exc))


async def test_overlapping_register_of_same_id_ends_with_registered_error(
    db_path: str,
) -> None:
    bus = _Bus()
    gate = _Gate(GET_SQL, ("agent-x",))
    async with _open(db_path) as database:
        service = MemberService(database, bus)  # type: ignore[arg-type]
        await service.initialize()
        await service.bootstrap_master(OWNER, "fake-pass-123", emoji="")
        bus.events.clear()
        gate.install(database)

        def call() -> Awaitable[Any]:
            return service.register(
                "agent-x",
                MemberType.AGENT,
                emoji="",
                scopes=["account:read"],
                registered_by=OWNER,
            )

        results, tasks = await _gather(call, call)
        assert gate.both_read.is_set()
        assert gate.writes_started == 2
        winner, loser = _split(results, tasks)

        with pytest.raises(MemberAlreadyExistsError) as serial:
            await call()
        rows = await database.fetch_all(
            "SELECT member_id FROM members WHERE member_id = ?", ("agent-x",)
        )

    assert isinstance(loser[1], MemberAlreadyExistsError), repr(loser[1])
    assert _error_shape(loser[1]) == _error_shape(serial.value)
    assert loser[1].code == "MEMBER_ALREADY_EXISTS"
    assert [task for task, _ in bus.events] == [winner[0]]
    assert len(rows) == 1


async def test_register_does_not_translate_other_integrity_error(
    db_path: str,
) -> None:
    bus = _Bus()
    async with _open(db_path) as database:
        service = MemberService(database, bus)  # type: ignore[arg-type]
        await service.initialize()
        await service.bootstrap_master(OWNER, "fake-pass-123", emoji="")
        bus.events.clear()
        await database.execute("CREATE TABLE other_t (x TEXT NOT NULL)")
        execute = database.execute

        async def failing_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            if sql.lstrip().startswith("INSERT INTO members"):
                await execute("INSERT INTO other_t (x) VALUES (NULL)")
                return
            await execute(sql, params)

        database.execute = failing_execute  # type: ignore[method-assign]
        with pytest.raises(sqlite3.IntegrityError) as raised:
            await service.register(
                "agent-y",
                MemberType.AGENT,
                emoji="",
                scopes=["account:read"],
                registered_by=OWNER,
            )

    assert type(raised.value) is sqlite3.IntegrityError
    assert raised.value.sqlite_errorname == "SQLITE_CONSTRAINT_NOTNULL"
    assert bus.events == []


def _raise_from(conn: sqlite3.Connection, sql: str) -> BaseException:
    with pytest.raises(sqlite3.Error) as raised:
        conn.execute(sql)
    return raised.value


def test_is_primary_key_violation_classifies_by_extended_code() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE t (id TEXT PRIMARY KEY, u TEXT UNIQUE, n TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO t VALUES ('a', 'u1', 'n')")
        pk = _raise_from(conn, "INSERT INTO t VALUES ('a', 'u2', 'n')")
        unique = _raise_from(conn, "INSERT INTO t VALUES ('b', 'u1', 'n')")
        not_null = _raise_from(conn, "INSERT INTO t VALUES ('c', 'u3', NULL)")
        operational = _raise_from(conn, "SELECT * FROM missing_t")
    finally:
        conn.close()

    assert isinstance(pk, sqlite3.IntegrityError)
    assert core_database.is_primary_key_violation(pk) is True
    assert isinstance(unique, sqlite3.IntegrityError)
    assert core_database.is_primary_key_violation(unique) is False
    assert isinstance(not_null, sqlite3.IntegrityError)
    assert core_database.is_primary_key_violation(not_null) is False
    assert isinstance(operational, sqlite3.OperationalError)
    assert core_database.is_primary_key_violation(operational) is False
    assert core_database.is_primary_key_violation(ValueError("x")) is False


def test_is_primary_key_violation_is_false_without_error_name() -> None:
    exc = sqlite3.IntegrityError("UNIQUE constraint failed: members.member_id")
    assert not hasattr(exc, "sqlite_errorname")
    assert core_database.is_primary_key_violation(exc) is False
