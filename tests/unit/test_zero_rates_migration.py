"""두 율이 0으로 저장된 계좌를 한 번 옮기는 마이그레이션 (#3918).

옮기는 행은 두 율이 모두 정확히 0이고, 타입이 ``test`` 나 ``mock`` 이거나 가상 모드의
``kis-domestic`` 인 것뿐이다. 표는 타입 넷, 율의 짝 일곱, 거래 모드 둘, 상태 셋의
모든 조합이다.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.account.crypto import encrypt_credentials
from ante.account.presets import BROKER_PRESETS
from ante.account.service import AccountService
from ante.core.database import Database
from ante.db.migrations import (
    MIGRATIONS,
    ensure_schema_version_table,
    get_applied_seqs,
    run_migrations,
)
from ante.eventbus import EventBus
from ante.eventbus.events import OrderApprovedEvent
from tests.unit._virtual_fee_rig import Book, account

SEQ, VERSION = 9, "0.15.0"
NEW = (0.00015, 0.00195)
TYPES = ("test", "mock", "kis-domestic", "kis-overseas")
PAIRS = (
    (0.0, 0.0),
    (0.0, 0.0031),
    (0.0004, 0.0),
    NEW,
    (0.0004, 0.0031),
    (-0.0004, -0.0031),
    (1e-12, 1e-12),
)
CELLS = tuple(
    product(TYPES, PAIRS, ("virtual", "live"), ("active", "suspended", "deleted"))
)
MOVED = {
    f"a{index}"
    for index, (kind, pair, mode, _) in enumerate(CELLS)
    if pair == (0.0, 0.0)
    and (kind in ("test", "mock") or (kind, mode) == ("kis-domestic", "virtual"))
}
RATES = ("buy_commission_rate", "sell_commission_rate")
STAMP = "2026-12-23T14:11:31.482711+00:00"


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    """여덟째까지 돈 DB. ``accounts`` 표에 표의 모든 칸이 있다."""
    made = Database(str(tmp_path / "eighth.db"))
    await made.connect()
    try:
        await eighth(made)
        await AccountService(made, EventBus()).initialize()
        for index, (kind, (buy, sell), mode, status) in enumerate(CELLS):
            await insert(made, f"a{index}", kind, buy, sell, mode, status)
        yield made
    finally:
        await made.close()


async def eighth(made: Database) -> None:
    await ensure_schema_version_table(made)
    for seq, version, _ in MIGRATIONS:
        if seq < SEQ:
            await made.execute(
                "INSERT INTO schema_version (seq, version) VALUES (?, ?)",
                (seq, version),
            )


async def insert(
    made: Database,
    name: str,
    kind: str,
    buy: float,
    sell: float,
    mode: str = "virtual",
    status: str = "active",
) -> None:
    sealed = encrypt_credentials({})
    await made.execute(
        "INSERT INTO accounts (account_id, name, exchange, currency, trading_mode,"
        " broker_type, credentials, broker_config,"
        " buy_commission_rate, sell_commission_rate,"
        " status, created_at, updated_at)"
        " VALUES (?, ?, 'TEST', 'KRW', ?, ?, ?, '{\"seed\": 7}', ?, ?, ?, ?, ?)",
        (name, f"이름 {name}", mode, kind, sealed, buy, sell, status, STAMP, STAMP),
    )


async def rows(made: Database) -> dict[str, dict[str, Any]]:
    """계좌마다의 모든 칸을 SQL의 글자로."""
    columns = [r["name"] for r in await made.fetch_all("PRAGMA table_info(accounts)")]
    quoted = ", ".join(f'quote("{name}") AS "{name}"' for name in columns)
    found = await made.fetch_all(f"SELECT account_id AS id, {quoted} FROM accounts")
    return {row["id"]: {name: row[name] for name in columns} for row in found}


def migrate() -> Any:
    ((_, _, found),) = [m for m in MIGRATIONS if m[0] == SEQ]
    return found


FROM_NINTH = [f"{seq:03d}_{version}" for seq, version, _ in MIGRATIONS if seq >= SEQ]
"아홉째와 그 뒤의 이행."


def test_the_ninth_migration_is_registered() -> None:
    assert [(seq, version) for seq, version, _ in MIGRATIONS if seq == 9] == [
        (SEQ, VERSION)
    ]


async def test_only_the_inherited_zeros_move(db: Database) -> None:
    before = await rows(db)
    assert (len(before), len(MOVED)) == (168, 15)

    assert await run_migrations(db) == FROM_NINTH

    after = await rows(db)
    changed = {
        (name, column)
        for name, row in before.items()
        for column, value in row.items()
        if after[name][column] != value
    }
    assert after.keys() == before.keys()
    assert changed == set(product(MOVED, RATES))
    assert {tuple(after[name][rate] for rate in RATES) for name in MOVED} == {
        ("0.00015", "0.00195")
    }


async def test_running_it_again_changes_nothing(db: Database) -> None:
    await run_migrations(db)
    once = await rows(db)

    assert await run_migrations(db) == []
    await migrate()(db)

    assert await rows(db) == once
    assert SEQ in await get_applied_seqs(db)


async def test_it_says_which_accounts_moved(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)

    await migrate()(db)
    await migrate()(db)

    (said,) = [r for r in caplog.records if "수수료율" in r.getMessage()]
    assert said.levelno == logging.INFO
    assert set(said.getMessage().rpartition(": ")[2].split(", ")) == MOVED


@pytest.mark.parametrize("table", [False, True], ids=["no-table", "no-row"])
async def test_a_database_without_accounts(tmp_path: Path, table: bool) -> None:
    made = Database(str(tmp_path / "empty.db"))
    await made.connect()
    try:
        if table:
            await AccountService(made, EventBus()).initialize()
        assert f"{SEQ:03d}_{VERSION}" in await run_migrations(made)
        assert await run_migrations(made) == []
    finally:
        await made.close()


@pytest.mark.parametrize(
    "trigger",
    [
        "BEFORE UPDATE ON accounts WHEN NEW.account_id = 'a42'",
        "BEFORE INSERT ON schema_version",
    ],
    ids=["mid-update", "after-update"],
)
async def test_a_failure_rolls_back_the_rates_and_the_record(
    db: Database, trigger: str
) -> None:
    assert "a42" in MOVED
    before = await rows(db)
    await db.execute(
        f"CREATE TRIGGER stop {trigger} BEGIN SELECT RAISE(ABORT, 'stop'); END"
    )

    with pytest.raises(Exception, match="stop"):
        await run_migrations(db)

    assert await rows(db) == before
    assert SEQ not in await get_applied_seqs(db)
    await db.execute("DROP TRIGGER stop")
    assert await run_migrations(db) == FROM_NINTH


async def test_a_zero_set_after_the_move_stays(db: Database) -> None:
    """옮긴 뒤에 0으로 둔 계좌는 다시 떠도 0이다."""
    await run_migrations(db)
    service = AccountService(db, EventBus())
    await service.initialize()
    await service.update(
        "a0", buy_commission_rate=Decimal("0"), sell_commission_rate=Decimal("0")
    )

    assert await run_migrations(db) == []

    again = AccountService(db, EventBus())
    await again.initialize()
    kept = await again.get("a0")
    assert (kept.buy_commission_rate, kept.sell_commission_rate) == (0, 0)


async def test_an_account_made_by_an_old_version_afterwards_is_not_moved(
    db: Database,
) -> None:
    """이행 안내: DB를 되돌리지 않고 옛 버전으로 만든 계좌는 다시 올려도 0이다."""
    await run_migrations(db)
    await insert(db, "late", "test", 0.0, 0.0)
    before = await rows(db)

    assert await run_migrations(db) == []

    assert await rows(db) == before
    assert before["late"]["buy_commission_rate"] == "0.0"


async def test_a_moved_domestic_virtual_account_pays_the_domestic_fee(
    db: Database, tmp_path: Path
) -> None:
    """이행 안내: 두 율이 0이던 국내 가상 계좌는 옮긴 율로 예약하고 체결한다."""
    await run_migrations(db)
    book = await reopened(db, tmp_path, "virtual")
    try:
        await book.send("buy", 1.0, 70_000.0)
        await book.send("sell", 1.0, 71_000.0)
        (approved, _) = book.of(OrderApprovedEvent)
        assert approved.reserved_amount == 70_010.5
        assert await book.commissions() == pytest.approx([10.5, 138.45])
    finally:
        await book.db.close()


async def test_a_live_domestic_account_with_zeros_reserves_as_before(
    db: Database, tmp_path: Path
) -> None:
    """이행 안내: 실전 모드의 국내 계좌는 옮기지 않아 예약이 그대로다."""
    await run_migrations(db)
    book = await reopened(db, tmp_path, "live")
    try:
        await book.send("buy", 1.0, 70_000.0)
        (approved,) = book.of(OrderApprovedEvent)
        assert approved.reserved_amount == 70_000.0
    finally:
        await book.db.close()


async def reopened(db: Database, tmp_path: Path, mode: str) -> Book:
    """두 율이 0이던 국내 계좌를 옮긴 DB에서 다시 읽어 연 장부."""
    service = AccountService(db, EventBus())
    await service.initialize()
    name = f"a{CELLS.index(('kis-domestic', (0.0, 0.0), mode, 'active'))}"
    stored = await service.get(name)
    made = Database(str(tmp_path / "book.db"))
    await made.connect()
    acct = account(
        "domestic",
        stored.broker_type,
        stored.buy_commission_rate,
        stored.sell_commission_rate,
        mode=stored.trading_mode,
    )
    return await Book(made, acct).open(1_000_000.0)


async def test_the_default_test_account_is_made_with_the_new_rates(
    tmp_path: Path,
) -> None:
    made = Database(str(tmp_path / "fresh.db"))
    await made.connect()
    try:
        await run_migrations(made)
        service = AccountService(made, EventBus())
        await service.initialize()
        created = await service.create_default_test_account()
        stored = (await rows(made))[created.account_id]
        assert tuple(stored[rate] for rate in RATES) == ("0.00015", "0.00195")
    finally:
        await made.close()


@pytest.mark.parametrize("kind", ["test", "mock", "kis-domestic"])
def test_the_moved_rates_are_the_preset_rates(kind: str) -> None:
    preset = BROKER_PRESETS[kind]
    assert (preset.buy_commission_rate, preset.sell_commission_rate) == (
        Decimal("0.00015"),
        Decimal("0.00195"),
    )
