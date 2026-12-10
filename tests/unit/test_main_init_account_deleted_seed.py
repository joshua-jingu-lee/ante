"""기동의 계좌 초기화가 삭제 상태의 테스트 계좌만 남은 경우에 내는 오류의 문구."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from ante.account import Account, AccountService
from ante.account.errors import AccountAlreadyExistsError
from ante.config import Config
from ante.core import Database
from ante.eventbus import EventBus
from ante.main import Services, _init_account

ORIGINAL_MESSAGE = "계좌가 이미 존재합니다 (삭제 상태): 'test'"
GUIDANCE = (
    " — 삭제되지 않은 계좌가 없어 테스트 계좌를 만들려 했지만 "
    "같은 ID가 삭제 상태로 남아 있습니다. "
    "서버를 끈 상태에서 `ante account create`로 `test`가 아닌 ID의 계좌를 "
    "만든 뒤 다시 기동하세요."
)


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "boot.db"))
    await database.connect()
    yield database
    await database.close()


def _services(db: Database) -> Services:
    return Services(db=db, eventbus=EventBus(), config=Config(static={}, secrets={}))


def _other_account(account_id: str = "main") -> Account:
    return Account(
        account_id=account_id,
        name="다른 계좌",
        exchange="TEST",
        currency="KRW",
        broker_type="test",
        credentials={"app_key": "k", "app_secret": "s"},
    )


async def _leave_only_deleted_seed(db: Database) -> None:
    svc = AccountService(db, EventBus())
    await svc.initialize()
    await svc.create_default_test_account()
    await svc.delete("test", deleted_by="system")


@pytest.fixture
def mark_calls(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    calls: list[bool] = []
    original = AccountService.mark_runtime_started

    def spy(self: AccountService) -> None:
        calls.append(True)
        original(self)

    monkeypatch.setattr(AccountService, "mark_runtime_started", spy)
    return calls


async def test_deleted_seed_only_boot_error_carries_guidance(
    db: Database, mark_calls: list[bool]
) -> None:
    """삭제 상태만 남은 경우 오류의 종류와 코드는 그대로이고 문구에 안내가 붙는다."""
    await _leave_only_deleted_seed(db)

    with pytest.raises(AccountAlreadyExistsError) as excinfo:
        await _init_account(_services(db))

    err = excinfo.value
    assert type(err) is AccountAlreadyExistsError
    assert err.code == "ACCOUNT_ALREADY_EXISTS"
    assert str(err) == ORIGINAL_MESSAGE + GUIDANCE
    assert type(err.__cause__) is AccountAlreadyExistsError
    assert str(err.__cause__) == ORIGINAL_MESSAGE
    assert mark_calls == []


async def test_guidance_path_lets_boot_finish(
    db: Database, mark_calls: list[bool]
) -> None:
    """안내대로 다른 ID의 계좌를 만들면 기동의 계좌 초기화가 끝까지 간다."""
    await _leave_only_deleted_seed(db)
    with pytest.raises(AccountAlreadyExistsError):
        await _init_account(_services(db))

    cold = AccountService(db, EventBus())
    await cold.initialize()
    await cold.create(_other_account())

    s = _services(db)
    await _init_account(s)
    assert s.account_service is not None
    assert [a.account_id for a in await s.account_service.list()] == ["main"]
    assert mark_calls == [True]


async def test_empty_db_boot_creates_seed(db: Database) -> None:
    """계좌 행이 없으면 테스트 계좌를 만들고 끝까지 간다."""
    s = _services(db)
    await _init_account(s)
    assert s.account_service is not None
    assert [a.account_id for a in await s.account_service.list()] == ["test"]
    assert s.account_service._runtime_started is True


async def test_live_account_boot_unchanged(db: Database) -> None:
    """삭제되지 않은 계좌가 있으면 테스트 계좌를 만들지 않고 끝까지 간다."""
    await _leave_only_deleted_seed(db)
    cold = AccountService(db, EventBus())
    await cold.initialize()
    await cold.create(_other_account())

    s = _services(db)
    await _init_account(s)
    assert s.account_service is not None
    assert [a.account_id for a in await s.account_service.list()] == ["main"]
    assert s.account_service._runtime_started is True


async def test_plain_create_deleted_id_message_unchanged(db: Database) -> None:
    """일반 생성의 삭제 상태 ID 문구에는 안내가 붙지 않는다."""
    svc = AccountService(db, EventBus())
    await svc.initialize()
    await svc.create(_other_account())
    await svc.delete("main", deleted_by="system")

    with pytest.raises(AccountAlreadyExistsError) as excinfo:
        await svc.create(_other_account())
    assert str(excinfo.value) == "계좌가 이미 존재합니다 (삭제 상태): 'main'"
    assert "기동" not in str(excinfo.value)
