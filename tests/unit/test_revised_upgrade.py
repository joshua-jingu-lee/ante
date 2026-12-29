"""이미 정정된 채 열린 주문의 이행 (#3946, 순번 10)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.core.database import Database
from ante.db.migrations import MIGRATIONS, get_applied_seqs, run_migrations
from ante.trade.order_tracker import ORDER_TRACKER_SCHEMA, OrderTracker
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import Hands, hands

__all__ = ["hands"]

SEQ = 10
TABLE = "order_broker_numbers"
STATUSES = ("open", "partially_filled", "filled", "cancelled", "expired")


def _migrate() -> Any:
    ((_, version, found),) = [m for m in MIGRATIONS if m[0] == SEQ]
    assert version == "0.15.0"
    return found


async def _exists(db: Database) -> bool:
    found = await db.fetch_all("SELECT 1 FROM sqlite_master WHERE name = ?", (TABLE,))
    return bool(found)


async def _schema(db: Database) -> list[tuple[str, str]]:
    rows = await db.fetch_all(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL",
        (TABLE,),
    )
    return sorted((r["name"], " ".join(r["sql"].split())) for r in rows)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "a.db"))
    await made.connect()
    try:
        yield made
    finally:
        await made.close()


async def _old(db: Database) -> None:
    """옛 표의 주문. 상태마다 정정한 것과 하지 않은 것 하나씩이다."""
    old, _, _ = ORDER_TRACKER_SCHEMA.partition(f"CREATE TABLE IF NOT EXISTS {TABLE}")
    await db.execute_script(old)
    await db.execute("CREATE TABLE trades (order_id TEXT, status TEXT)")
    for number, status in enumerate(STATUSES):
        for modified in (False, True):
            order_id = f"{status}-{modified}"
            await db.execute(
                """INSERT INTO order_tracker
                       (order_id, account_id, bot_id, strategy_id, broker_order_id,
                        symbol, side, ordered_qty, recorded_filled_qty,
                        avg_fill_price, status, submitted_date)
                   VALUES (?, 'acc', 'b', 's', ?, '005930', 'buy', 10, 3, 100, ?,
                           '20261229')""",
                (order_id, f"{number}{int(modified)}", status),
            )
            kinds = ["filled", "modified", "modified"] if modified else ["filled"]
            for kind in kinds:
                await db.execute("INSERT INTO trades VALUES (?, ?)", (order_id, kind))


async def test_only_an_open_revised_order_is_unknown(db: Database) -> None:
    await _old(db)
    await _migrate()(db)
    rows = await db.fetch_all(f"SELECT * FROM {TABLE} ORDER BY order_id, seq")
    assert {r["order_id"] for r in rows} == {"open-True", "partially_filled-True"}
    for order_id, number in (("open-True", "01"), ("partially_filled-True", "11")):
        first, unknown = [r for r in rows if r["order_id"] == order_id]
        assert (first["seq"], first["broker_order_id"]) == (0, number)
        assert (first["row_qty"], first["filled_qty"]) == (10.0, 3.0)
        assert first["filled_amount"] == 300.0
        assert (unknown["seq"], unknown["broker_order_id"]) == (1, None)
    await _migrate()(db)
    assert await db.fetch_all(f"SELECT * FROM {TABLE} ORDER BY order_id, seq") == rows
    tracker = OrderTracker(db)
    await tracker.initialize()
    opened = await tracker.get_open_orders("acc")
    assert {o.order_id for o in opened if o.number_unknown} == {
        "open-True",
        "partially_filled-True",
    }


async def test_the_table_is_the_one_the_tracker_makes(
    db: Database, tmp_path: Path
) -> None:
    await _old(db)
    await _migrate()(db)
    other = Database(str(tmp_path / "b.db"))
    await other.connect()
    try:
        await OrderTracker(other).initialize()
        made = await _schema(other)
        by_key = [row for row in made if row[0] == "idx_order_broker_numbers_key"]
        assert len(by_key) == 1
        assert await _schema(db) == [row for row in made if row not in by_key]
        await OrderTracker(db).initialize()
        assert await _schema(db) == made
    finally:
        await other.close()


async def test_a_new_database_is_skipped(db: Database) -> None:
    await run_migrations(db)
    assert SEQ in await get_applied_seqs(db)
    assert not await _exists(db)
    await OrderTracker(db).initialize()
    assert await _exists(db)


async def test_a_database_without_trades_only_gets_the_table(db: Database) -> None:
    await _old(db)
    await db.execute("DROP TABLE trades")
    await _migrate()(db)
    assert await db.fetch_all(f"SELECT * FROM {TABLE}") == []


async def _upgraded(hands: Hands, *, revise: bool, filled: float = 0.0) -> Revised:
    """옛 버전이 정정한 것처럼 번호를 모르는 채 이행하고 다시 띄운 자리."""
    at = await revised(hands)
    first = await at.submit()
    if revise:
        number = at.exchange.revise(first)
        assert number is not None
        if filled:
            at.exchange.fill(filled, odno=number)
    db = at.desk.db
    await db.execute(
        "INSERT INTO trades (trade_id, bot_id, strategy_id, symbol, side, quantity,"
        " price, status, timestamp, order_id, account_id)"
        " VALUES ('m', 'bot-a', 's1', '005930', 'buy', 10, 990, 'modified',"
        " '2026-12-29T01:00:00+00:00', ?, 'acc')",
        (at.order_id,),
    )
    await db.execute(f"DROP TABLE {TABLE}")
    await _migrate()(db)
    again = Revised(await hands.reboot(start=True), at.exchange)
    again.order_id = at.order_id
    return again


async def test_the_first_poll_after_the_upgrade_finds_the_number(hands: Hands) -> None:
    at = await _upgraded(hands, revise=True)
    assert (await at.record()).number_unknown
    await at.poll()
    record = await at.record()
    living = next(reversed(at.exchange.orders))
    assert (record.number_unknown, record.broker_order_id) == (False, living)


async def test_an_order_filled_before_the_upgrade_is_attached(hands: Hands) -> None:
    at = await _upgraded(hands, revise=True, filled=10.0)
    await at.poll()
    assert ((await at.record()).status, at.filled) == ("filled", 10.0)


async def test_an_order_that_was_not_moved_waits_for_two_polls(hands: Hands) -> None:
    at = await _upgraded(hands, revise=False)
    await at.poll()
    assert (await at.record()).number_unknown
    await at.poll()
    assert not (await at.record()).number_unknown


async def test_the_numbers_survive_a_restart(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    at.exchange.fill(2.0)
    await at.modify()
    at.exchange.fill(3.0, odno=next(reversed(at.exchange.orders)))
    await at.poll()
    before, record = await at.numbers(), await at.record()
    order_id = at.order_id
    again = Revised(await hands.reboot(start=True), at.exchange)
    again.order_id = order_id
    assert await again.numbers() == before
    assert await again.record() == record
    at.exchange.fill(5.0, odno=next(reversed(at.exchange.orders)))
    await again.poll()
    assert ((await again.record()).status, again.filled) == ("filled", 5.0)
