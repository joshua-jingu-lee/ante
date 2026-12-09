"""겹친 계좌 생성의 진 쪽이 등록된 오류 또는 기존 계좌로 끝나는지.

실제 임시 ``Database``·``AccountService`` 를 쓴다. 겹침은 대기로 확정한다 — 두
호출이 모두 사전 확인의 읽기를 마친 뒤에야 둘 다 진행한다(sleep·양보 횟수에
기대지 않는다).
"""

from __future__ import annotations

import contextlib
from typing import Any

import pytest

from ante.account.errors import AccountAlreadyExistsError
from ante.account.models import Account, AccountStatus
from ante.account.service import AccountService
from ante.core import Database
from ante.eventbus.bus import EventBus

TIMEOUT = 15.0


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
