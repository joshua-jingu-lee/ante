"""순번 9의 이행은 아무 계좌도 바꾸지 않는다 (#3962).

릴리스되지 않은 이행이라 비웠고 순번만 남았다. 0으로 저장된 율은 0 그대로이고, 그
계좌의 예약과 가상 체결에는 비용이 없다. 표는 타입 넷, 율의 짝 일곱, 거래 모드 둘,
상태 셋의 모든 조합이다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.account.crypto import encrypt_credentials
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
DOMESTIC = (0.00015, 0.00195)
TYPES = ("test", "mock", "kis-domestic", "kis-overseas")
PAIRS = (
    (0.0, 0.0),
    (0.0, 0.0031),
    (0.0004, 0.0),
    DOMESTIC,
    (0.0004, 0.0031),
    (-0.0004, -0.0031),
    (1e-12, 1e-12),
)
CELLS = tuple(
    product(TYPES, PAIRS, ("virtual", "live"), ("active", "suspended", "deleted"))
)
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


async def test_no_account_changes(db: Database) -> None:
    before = await rows(db)
    assert len(before) == len(CELLS) == 168

    assert await run_migrations(db) == FROM_NINTH

    assert await rows(db) == before


async def test_running_it_again_changes_nothing(db: Database) -> None:
    await run_migrations(db)
    once = await rows(db)

    assert await run_migrations(db) == []
    await migrate()(db)

    assert await rows(db) == once
    assert SEQ in await get_applied_seqs(db)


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


async def test_a_failed_record_is_made_the_next_time(db: Database) -> None:
    before = await rows(db)
    await db.execute(
        "CREATE TRIGGER stop BEFORE INSERT ON schema_version"
        " BEGIN SELECT RAISE(ABORT, 'stop'); END"
    )

    with pytest.raises(Exception, match="stop"):
        await run_migrations(db)

    assert SEQ not in await get_applied_seqs(db)
    await db.execute("DROP TRIGGER stop")
    assert await run_migrations(db) == FROM_NINTH
    assert await rows(db) == before


async def test_a_rate_set_to_zero_stays_zero(db: Database) -> None:
    """0이 아니던 율을 0으로 고친 계좌는 다시 떠도 0이다."""
    name = cell("test", DOMESTIC)
    await run_migrations(db)
    service = AccountService(db, EventBus())
    await service.initialize()
    await service.update(
        name, buy_commission_rate=Decimal("0"), sell_commission_rate=Decimal("0")
    )

    assert await run_migrations(db) == []

    again = AccountService(db, EventBus())
    await again.initialize()
    kept = await again.get(name)
    assert (kept.buy_commission_rate, kept.sell_commission_rate) == (0, 0)


@pytest.mark.parametrize("kind", TYPES)
async def test_a_virtual_account_with_zeros_trades_without_a_fee(
    db: Database, tmp_path: Path, kind: str
) -> None:
    """이행 안내: 두 율이 0인 가상 계좌는 예약에도 체결에도 비용이 없다."""
    await run_migrations(db)
    book = await reopened(db, tmp_path, kind, "virtual")
    try:
        await book.send("buy", 1.0, 70_000.0)
        await book.send("sell", 1.0, 71_000.0)
        (approved, _) = book.of(OrderApprovedEvent)
        assert approved.reserved_amount == 70_000.0
        assert await book.commissions() == [0.0, 0.0]
        assert await book.realized() == 1_000.0
    finally:
        await book.db.close()


async def test_a_live_domestic_account_with_zeros_reserves_as_before(
    db: Database, tmp_path: Path
) -> None:
    await run_migrations(db)
    book = await reopened(db, tmp_path, "kis-domestic", "live")
    try:
        await book.send("buy", 1.0, 70_000.0)
        (approved,) = book.of(OrderApprovedEvent)
        assert approved.reserved_amount == 70_000.0
    finally:
        await book.db.close()


def cell(kind: str, pair: tuple[float, float], mode: str = "virtual") -> str:
    """표에서 그 활성 계좌의 ID."""
    return f"a{CELLS.index((kind, pair, mode, 'active'))}"


async def reopened(db: Database, tmp_path: Path, kind: str, mode: str) -> Book:
    """두 율이 0인 계좌를 이행이 끝난 DB에서 다시 읽어 연 장부."""
    service = AccountService(db, EventBus())
    await service.initialize()
    stored = await service.get(cell(kind, (0.0, 0.0), mode))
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


async def test_the_default_test_account_is_made_without_a_rate(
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
        assert tuple(stored[rate] for rate in RATES) == ("0.0", "0.0")
    finally:
        await made.close()
