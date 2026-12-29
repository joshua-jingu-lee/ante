"""스톱지정가의 조건 가격의 저장과, 그것으로 하는 취소와 조회 (#3856)."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from dataclasses import fields, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.bot.providers.live import LiveOrderView
from ante.bot.signal_channel import SignalChannel
from ante.core.database import Database
from ante.db.migrations import MIGRATIONS, get_applied_seqs, run_migrations
from ante.eventbus.bus import EventBus
from ante.eventbus.events import OrderApprovedEvent, OrderSubmittedEvent
from ante.gateway.gateway import APIGateway
from ante.trade.order_tracker import (
    ORDER_TRACKER_SCHEMA,
    OrderTracker,
    OrderTrackerRecord,
)
from tests.unit._kis_wire import Wire, adapter
from tests.unit._order_type_chain import FakeBroker
from tests.unit._readiness_gate_helpers import make_account, ready_registry

ACCT, BOT = "acct1", "bot1"
BEFORE_NINE = datetime(2026, 12, 27, 23, 30, tzinfo=UTC)
"한국 시각으로 12월 28일 오전 8시 30분."


def on_the_day(test: Any) -> Any:
    """「지금」을 제출한 때로 고정한다. 지난 날의 주문의 취소는 나가지 않는다."""
    fixed = pytest.mark.parametrize("manual_clock", [BEFORE_NINE], indirect=True)
    return pytest.mark.usefixtures("manual_clock")(fixed(test))


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    made = Database(str(tmp_path / "tracker.db"))
    await made.connect()
    try:
        yield made
    finally:
        await made.close()


@pytest.fixture
async def tracker(db: Database) -> OrderTracker:
    made = OrderTracker(db)
    await made.initialize()
    return made


def submitted(kind: str = "stop_limit", **over: Any) -> OrderSubmittedEvent:
    return OrderSubmittedEvent(
        **{
            "timestamp": BEFORE_NINE,
            "account_id": ACCT,
            "order_id": f"ord-{kind}",
            "bot_id": BOT,
            "strategy_id": "st1",
            "broker_order_id": f"bk-{kind}",
            "symbol": "005930",
            "side": "sell",
            "quantity": 3.0,
            "order_type": kind,
            "price": 69_000.0,
            "stop_price": 69_500.0 if kind == "stop_limit" else None,
            "exchange": "KRX",
            **over,
        }
    )


def gateway(broker: Any, order_tracker: OrderTracker, bus: EventBus) -> APIGateway:
    account = make_account(
        ACCT, trading_mode=TradingMode.LIVE, broker_config={"is_paper": False}
    )

    async def get(_: str) -> Any:
        return account

    async def get_broker(_: str) -> Any:
        return broker

    service: Any = SimpleNamespace(get=get, get_broker=get_broker)
    return APIGateway(
        account_service=service,
        eventbus=bus,
        order_tracker=order_tracker,
        runtime_readiness=ready_registry(ACCT),
    )


# ── 제출 이벤트와 추적기 ──


@pytest.mark.parametrize(
    ("kind", "stored"), [("stop_limit", 69_500.0), ("limit", None), ("market", None)]
)
async def test_the_gateway_submits_the_stop_price_of_a_stop_limit_only(
    tracker: OrderTracker, kind: str, stored: float | None
) -> None:
    """전략이 다른 유형에 조건 가격을 적어도 제출 이벤트와 추적기에는 남지 않는다."""
    bus = EventBus()
    made = gateway(FakeBroker(), tracker, bus)
    seen: list[OrderSubmittedEvent] = []

    async def keep(event: OrderSubmittedEvent) -> None:
        seen.append(event)
        await tracker.open_submitted(event)

    bus.subscribe(OrderSubmittedEvent, keep)
    made.start()
    try:
        await bus.publish(
            OrderApprovedEvent(
                order_id="ord-1",
                account_id=ACCT,
                bot_id=BOT,
                strategy_id="st1",
                symbol="005930",
                side="sell",
                quantity=3.0,
                order_type=kind,
                price=69_000.0,
                stop_price=69_500.0,
                reserved_amount=0.0,
            )
        )
    finally:
        made.stop()
    assert [event.stop_price for event in seen] == [stored]
    record = await tracker.get("ord-1")
    assert record is not None
    assert (record.order_type, record.stop_price) == (kind, stored)


async def test_every_field_survives_a_partial_fill_and_a_restart(
    db: Database, tracker: OrderTracker
) -> None:
    """캐시와 DB와 재기동 뒤의 레코드가 모든 칸에서 같다."""
    await tracker.open_submitted(submitted())
    (cached,) = tracker.get_open_orders_for_bot_sync(ACCT, BOT)
    expected = OrderTrackerRecord(
        order_id="ord-stop_limit",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id="st1",
        broker_order_id="bk-stop_limit",
        symbol="005930",
        side="sell",
        order_type="stop_limit",
        ordered_qty=3.0,
        recorded_filled_qty=0.0,
        avg_fill_price=0.0,
        status="open",
        submitted_at=BEFORE_NINE.isoformat(),
        submitted_date="20261228",
        order_price=69_000.0,
        exchange="KRX",
        stop_price=69_500.0,
    )
    assert {f.name for f in fields(OrderTrackerRecord)} == {
        f.name for f in fields(expected) if getattr(expected, f.name) is not None
    }
    assert cached == expected == await tracker.get("ord-stop_limit")

    async with db.transaction():
        await tracker.record_fill("ord-stop_limit", 1.0, 69_000.0)
    tracker.mirror_fill_to_cache("ord-stop_limit", 1.0, "partially_filled")
    filled = replace(expected, recorded_filled_qty=1.0, status="partially_filled")
    (cached,) = tracker.get_open_orders_for_bot_sync(ACCT, BOT)
    assert cached == filled

    restarted = OrderTracker(db)
    await restarted.initialize()
    (warmed,) = restarted.get_open_orders_for_bot_sync(ACCT, BOT)
    assert warmed == replace(filled, avg_fill_price=69_000.0)


# ── 취소 ──


@on_the_day
async def test_a_cancel_after_a_restart_carries_the_original_prices(
    db: Database, tracker: OrderTracker
) -> None:
    await tracker.open_submitted(submitted())
    restarted = OrderTracker(db)
    await restarted.initialize()
    wire = Wire()

    made = gateway(adapter(wire), restarted, EventBus())
    assert await made.cancel_order("ord-stop_limit", account_id=ACCT)

    ((_, body),) = wire.sent
    assert body["ORGN_ODNO"] == "bk-stop_limit"
    assert (body["ORD_DVSN"], body["ORD_UNPR"]) == ("22", "69000")
    assert body["CNDT_PRIC"] == "69500"


@on_the_day
@pytest.mark.parametrize(
    ("kind", "over"),
    [
        ("limit", {}),
        ("limit", {"stop_price": 69_500.0}),
        ("market", {"price": None}),
    ],
)
async def test_any_other_cancel_passes_the_order_number_alone(
    tracker: OrderTracker, kind: str, over: dict[str, Any]
) -> None:
    event = submitted(kind, **over)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def cancel_order(*args: Any, **kwargs: Any) -> bool:
        calls.append((args, kwargs))
        return True

    await tracker.open_submitted(event)
    broker = SimpleNamespace(cancel_order=cancel_order)
    made = gateway(broker, tracker, EventBus())
    assert await made.cancel_order(event.order_id, account_id=ACCT)
    assert calls == [((event.broker_order_id,), {})]


@on_the_day
@pytest.mark.parametrize("blank", [["stop_price"], ["price"], ["price", "stop_price"]])
async def test_a_stop_limit_record_without_a_price_still_passes_the_breaker(
    tracker: OrderTracker, blank: list[str]
) -> None:
    """값이 빈 추적 행의 취소도 차단기가 열린 채로 나간다. 바디는 옛 것 하나다."""
    event = submitted(**dict.fromkeys(blank))
    await tracker.open_submitted(event)
    wire = Wire()
    broker = adapter(wire)
    for _ in range(broker.circuit_breaker._failure_threshold):
        broker.circuit_breaker.record_failure()
    made = gateway(broker, tracker, EventBus())
    assert await made.cancel_order(event.order_id, account_id=ACCT)
    ((_, body),) = wire.sent
    assert (body["ORD_DVSN"], "CNDT_PRIC" in body) == ("01", False)


# ── 열린 주문의 조회 ──

OPENED = (
    '{"order_id": "ord-stop_limit", "symbol": "005930", "side": "sell",'
    ' "ordered_qty": 3.0, "recorded_filled_qty": 0.0, "remaining_qty": 3.0,'
    ' "status": "open", "submitted_at": "2026-12-27T23:30:00+00:00",'
    ' "order_type": "stop_limit", "stop_price": 69500.0,'
    ' "submitted_date": "20261228"}'
)
LIMIT = (
    OPENED.replace("ord-stop_limit", "ord-limit")
    .replace('"order_type": "stop_limit"', '"order_type": "limit"')
    .replace("69500.0", "null")
)


async def test_the_open_orders_a_strategy_and_a_signal_channel_see(
    tracker: OrderTracker,
) -> None:
    """한국 시각 9시 앞에 낸 주문의 날짜는 UTC의 날짜가 아니라 한국의 날짜다."""
    await tracker.open_submitted(submitted())
    await tracker.open_submitted(submitted("limit"))
    view = LiveOrderView(order_tracker=tracker, account_id=ACCT)
    limit, stop = view.get_open_orders(BOT)
    assert [json.dumps(stop), json.dumps(limit)] == [OPENED, LIMIT]

    out = io.StringIO()
    ctx: Any = SimpleNamespace(get_open_orders=lambda: view.get_open_orders(BOT))
    bot: Any = SimpleNamespace(bot_id=BOT)
    channel = SignalChannel(bot, EventBus(), ctx, output_stream=out)
    await channel._handle_line('{"type": "query", "method": "open_orders"}')
    assert out.getvalue() == (
        f'{{"type": "result", "method": "open_orders", "data": [{LIMIT}, {OPENED}]}}\n'
    )


# ── 마이그레이션 ──

OLD_SCHEMA = "\n".join(
    line for line in ORDER_TRACKER_SCHEMA.splitlines() if "stop_price" not in line
)


async def columns(db: Database) -> list[str]:
    return [r["name"] for r in await db.fetch_all("PRAGMA table_info(order_tracker)")]


@pytest.fixture
async def seventh(tmp_path: Path) -> AsyncIterator[Database]:
    """순번 7까지 올라간, 열린 주문이 하나 있는 DB."""
    made = Database(str(tmp_path / "seventh.db"))
    await made.connect()
    try:
        await run_migrations(made)
        await made.execute("DELETE FROM schema_version WHERE seq > 7")
        await made.execute("DROP TABLE IF EXISTS order_tracker")
        await made.execute_script(OLD_SCHEMA)
        await made.execute(
            """INSERT INTO order_tracker
                   (order_id, account_id, bot_id, strategy_id, broker_order_id,
                    symbol, side, order_type, ordered_qty, order_price, exchange,
                    submitted_at, submitted_date)
               VALUES ('ord-old', 'acct1', 'bot1', 'st1', 'bk-old', '005930',
                       'sell', 'limit', 3.0, 69000.0, 'KRX',
                       '2026-12-27T23:30:00+00:00', '20261228')"""
        )
        yield made
    finally:
        await made.close()


def test_the_eighth_migration_is_registered() -> None:
    ((seq, version, _),) = [m for m in MIGRATIONS if m[0] == 8]
    assert (seq, version) == (8, "0.14.0")


async def test_an_old_database_is_upgraded(seventh: Database, tmp_path: Path) -> None:
    assert "stop_price" not in await columns(seventh)

    assert await run_migrations(seventh) == [
        "008_0.14.0",
        "009_0.15.0",
        "010_0.15.0",
    ]
    assert await run_migrations(seventh) == []

    assert (await columns(seventh)).count("stop_price") == 1
    assert max(await get_applied_seqs(seventh)) == 10
    assert (tmp_path / "seventh.db.bak.v0.14.0").is_file()
    upgraded = OrderTracker(seventh)
    await upgraded.initialize()
    (order,) = LiveOrderView(upgraded, ACCT).get_open_orders(BOT)
    assert json.dumps(order) == LIMIT.replace("ord-limit", "ord-old")


async def test_a_database_that_has_the_column_or_no_table_is_left_alone(
    db: Database,
) -> None:
    ((_, _, migrate),) = [m for m in MIGRATIONS if m[0] == 8]
    await migrate(db)
    assert await columns(db) == []
    await db.execute_script(ORDER_TRACKER_SCHEMA)
    before = await columns(db)
    await migrate(db)
    assert await columns(db) == before
    assert "stop_price" in before
