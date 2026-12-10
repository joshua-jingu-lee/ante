"""겹친 계좌 생성의 진 쪽이 등록된 오류 또는 기존 계좌로 끝나는지.

실제 임시 ``Database``·``AccountService`` 를 쓴다. 겹침은 대기로 확정한다 — 두
호출이 모두 사전 확인의 읽기를 마친 뒤에야 둘 다 진행한다(sleep·양보 횟수에
기대지 않는다).
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.account.errors import AccountAlreadyExistsError
from ante.account.models import Account, AccountStatus
from ante.account.service import AccountService
from ante.core import Database
from ante.eventbus.bus import EventBus

TIMEOUT = 15.0
DELETED_CHECK_SQL = (
    "SELECT account_id FROM accounts WHERE account_id = ? AND status = ?"
)


class _Gate:
    """사전 확인의 읽기를 두 호출이 모두 마칠 때까지 붙잡고 삽입의 결과를 모은다."""

    def __init__(self, account_id: str) -> None:
        self.params = (account_id, AccountStatus.DELETED)
        self.reads = 0
        self.both_read = asyncio.Event()
        self.inserts: dict[asyncio.Task[Any] | None, BaseException | None] = {}

    def install(self, db: Database) -> None:
        fetch_one = db.fetch_one
        execute = db.execute

        async def gated_fetch_one(sql: str, params: tuple[Any, ...] = ()) -> Any:
            row = await fetch_one(sql, params)
            if (
                sql == DELETED_CHECK_SQL
                and params == self.params
                and not self.both_read.is_set()
            ):
                self.reads += 1
                if self.reads >= 2:
                    self.both_read.set()
                await self.both_read.wait()
            return row

        async def gated_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            if not sql.lstrip().startswith("INSERT INTO accounts"):
                await execute(sql, params)
                return
            task = asyncio.current_task()
            try:
                await execute(sql, params)
            except BaseException as exc:
                self.inserts[task] = exc
                raise
            self.inserts[task] = None

        db.fetch_one = gated_fetch_one  # type: ignore[method-assign]
        db.execute = gated_execute  # type: ignore[method-assign]

    def assert_overlapped(self) -> None:
        assert self.both_read.is_set()
        assert self.reads == 2
        assert len(self.inserts) == 2


@pytest.fixture
async def db_path(tmp_path) -> str:
    return str(tmp_path / "account_create_overlap.db")


@contextlib.asynccontextmanager
async def _open(path: str):
    database = Database(path)
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


async def _service(database: Database) -> AccountService:
    service = AccountService(database, EventBus())
    await service.initialize()
    return service


def _account(account_id: str = "main") -> Account:
    return Account(
        account_id=account_id,
        name="테스트",
        exchange="TEST",
        currency="KRW",
        broker_type="test",
        credentials={"app_key": "test", "app_secret": "test"},
    )


async def _gather(
    first: Callable[[], Awaitable[Any]], second: Callable[[], Awaitable[Any]]
) -> tuple[list[Any], list[asyncio.Task[Any]]]:
    tasks = [asyncio.create_task(first()), asyncio.create_task(second())]
    results = await asyncio.wait_for(
        asyncio.gather(*tasks, return_exceptions=True), timeout=TIMEOUT
    )
    return list(results), tasks


def _split(results: list[Any], tasks: list[asyncio.Task[Any]]) -> tuple[Any, Any]:
    pairs = list(zip(tasks, results, strict=True))
    winners = [p for p in pairs if not isinstance(p[1], BaseException)]
    losers = [p for p in pairs if isinstance(p[1], BaseException)]
    assert len(winners) == 1, results
    assert len(losers) == 1, results
    return winners[0], losers[0]


async def _ids(path: str, account_id: str) -> list[str]:
    async with _open(path) as database:
        rows = await database.fetch_all(
            "SELECT account_id FROM accounts WHERE account_id = ?", (account_id,)
        )
    return [row["account_id"] for row in rows]


def _assert_pk_cause(exc: BaseException) -> None:
    cause = exc.__cause__
    assert type(cause) is sqlite3.IntegrityError, repr(cause)
    assert cause.sqlite_errorname == "SQLITE_CONSTRAINT_PRIMARYKEY"


def _error_shape(exc: BaseException) -> tuple[Any, ...]:
    return (type(exc), getattr(exc, "code", None), str(exc))


async def _mark_deleted(database: Database, account_id: str) -> None:
    await database.execute(
        "UPDATE accounts SET status = ? WHERE account_id = ?",
        (AccountStatus.DELETED, account_id),
    )


async def test_default_test_account_with_only_deleted_row_keeps_error(
    db_path: str,
) -> None:
    async with _open(db_path) as database:
        first = await _service(database)
        await first.create_default_test_account()
        await _mark_deleted(database, "test")
        service = await _service(database)
        with pytest.raises(AccountAlreadyExistsError) as raised:
            await service.create_default_test_account()
        rows = await database.fetch_all(
            "SELECT status FROM accounts WHERE account_id = ?", ("test",)
        )

    assert _error_shape(raised.value) == (
        AccountAlreadyExistsError,
        "ACCOUNT_ALREADY_EXISTS",
        "계좌가 이미 존재합니다 (삭제 상태): 'test'",
    )
    assert raised.value.__cause__ is None
    assert "test" not in {a.account_id for a in await service.list()}
    assert [row["status"] for row in rows] == [AccountStatus.DELETED]


async def test_create_with_deleted_row_keeps_error(db_path: str) -> None:
    async with _open(db_path) as database:
        first = await _service(database)
        await first.create(_account())
        await _mark_deleted(database, "main")
        service = await _service(database)
        with pytest.raises(AccountAlreadyExistsError) as raised:
            await service.create(_account())

    assert _error_shape(raised.value) == (
        AccountAlreadyExistsError,
        "ACCOUNT_ALREADY_EXISTS",
        "계좌가 이미 존재합니다 (삭제 상태): 'main'",
    )
    assert raised.value.__cause__ is None


async def test_serial_duplicate_create_keeps_error(db_path: str) -> None:
    async with _open(db_path) as database:
        service = await _service(database)
        await service.create(_account())
        with pytest.raises(AccountAlreadyExistsError) as raised:
            await service.create(_account())

    assert _error_shape(raised.value) == (
        AccountAlreadyExistsError,
        "ACCOUNT_ALREADY_EXISTS",
        "계좌가 이미 존재합니다: 'main'",
    )
    assert raised.value.__cause__ is None


async def test_overlapping_create_on_two_connections_ends_with_registered_error(
    db_path: str,
) -> None:
    gate = _Gate("main")
    async with _open(db_path) as db_a, _open(db_path) as db_b:
        svc_a = await _service(db_a)
        svc_b = await _service(db_b)
        gate.install(db_a)
        gate.install(db_b)
        results, tasks = await _gather(
            lambda: svc_a.create(_account()), lambda: svc_b.create(_account())
        )
        gate.assert_overlapped()
        winner, loser = _split(results, tasks)
        loser_service = svc_a if loser[0] is tasks[0] else svc_b
        with pytest.raises(AccountAlreadyExistsError) as serial:
            await (svc_b if loser_service is svc_a else svc_a).create(_account())

    assert gate.inserts[winner[0]] is None
    assert gate.inserts[loser[0]] is not None
    assert _error_shape(loser[1]) == _error_shape(serial.value)
    assert _error_shape(loser[1]) == (
        AccountAlreadyExistsError,
        "ACCOUNT_ALREADY_EXISTS",
        "계좌가 이미 존재합니다: 'main'",
    )
    _assert_pk_cause(loser[1])
    assert await _ids(db_path, "main") == ["main"]


async def test_overlapping_create_in_one_service_ends_with_registered_error(
    db_path: str,
) -> None:
    gate = _Gate("main")
    async with _open(db_path) as database:
        service = await _service(database)
        gate.install(database)
        results, tasks = await _gather(
            lambda: service.create(_account()), lambda: service.create(_account())
        )
        gate.assert_overlapped()
        winner, loser = _split(results, tasks)
        with pytest.raises(AccountAlreadyExistsError) as serial:
            await service.create(_account())
        listed = [a.account_id for a in await service.list()]

    assert gate.inserts[winner[0]] is None
    assert _error_shape(loser[1]) == _error_shape(serial.value)
    assert loser[1].code == "ACCOUNT_ALREADY_EXISTS"
    _assert_pk_cause(loser[1])
    assert listed == ["main"]
    assert await _ids(db_path, "main") == ["main"]


async def test_create_does_not_translate_other_integrity_error(db_path: str) -> None:
    async with _open(db_path) as database:
        service = await _service(database)
        await database.execute("CREATE TABLE other_t (x TEXT NOT NULL)")
        execute = database.execute

        async def failing_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            if sql.lstrip().startswith("INSERT INTO accounts"):
                await execute("INSERT INTO other_t (x) VALUES (NULL)")
                return
            await execute(sql, params)

        database.execute = failing_execute  # type: ignore[method-assign]
        with pytest.raises(sqlite3.IntegrityError) as raised:
            await service.create(_account())
        listed = [a.account_id for a in await service.list()]

    assert type(raised.value) is sqlite3.IntegrityError
    assert raised.value.sqlite_errorname == "SQLITE_CONSTRAINT_NOTNULL"
    assert listed == []


async def test_create_does_not_translate_other_database_error(db_path: str) -> None:
    async with _open(db_path) as database:
        service = await _service(database)
        execute = database.execute

        async def failing_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            if sql.lstrip().startswith("INSERT INTO accounts"):
                await execute("SELECT * FROM missing_t")
                return
            await execute(sql, params)

        database.execute = failing_execute  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            await service.create(_account())


def _same_account(left: Account, right: Account) -> None:
    for field in (
        "account_id",
        "name",
        "exchange",
        "broker_type",
        "trading_mode",
        "status",
        "credentials",
        "created_at",
        "updated_at",
    ):
        assert getattr(left, field) == getattr(right, field), field


@pytest.mark.parametrize("shared", [False, True], ids=["two-connections", "one"])
async def test_overlapping_default_test_account_returns_existing(
    db_path: str, shared: bool
) -> None:
    gate = _Gate("test")
    async with _open(db_path) as db_a, _open(db_path) as db_b:
        svc_a = await _service(db_a)
        svc_b = svc_a if shared else await _service(db_b)
        gate.install(db_a)
        if not shared:
            gate.install(db_b)
        results, tasks = await _gather(
            svc_a.create_default_test_account, svc_b.create_default_test_account
        )
        gate.assert_overlapped()
        assert not any(isinstance(r, BaseException) for r in results), results
        losers = [i for i, t in enumerate(tasks) if gate.inserts[t] is not None]
        winners = [i for i, t in enumerate(tasks) if gate.inserts[t] is None]
        assert len(losers) == 1 and len(winners) == 1
        loser_service = (svc_a, svc_b)[losers[0]]
        listed = await loser_service.list()
        stored = await (await _service(db_a)).get("test")

    loser_value = results[losers[0]]
    winner_value = results[winners[0]]
    assert loser_value.account_id == "test"
    _same_account(loser_value, stored)
    _same_account(winner_value, stored)
    assert [a.account_id for a in listed] == ["test"]
    assert await _ids(db_path, "test") == ["test"]
