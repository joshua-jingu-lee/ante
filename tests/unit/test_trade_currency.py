"""거래의 행은 계좌의 시장의 통화를 적고, 대사 보정의 행은 거래소도 적는다 (#3917).

스펙: ``docs/specs/trade/03-01-trade-record.md`` 의 ``currency``. 부품은 ``main`` 의
배선이 조립한 것이고(``_account_day_orders.daemon``), 계좌의 행은 검사를 지나지 않고
DB에 넣는다.
``DOMESTIC_ROWS`` 는 고치기 전의 소스가 쓴 행을 글자로 떠 둔 것이다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from ante.core import clock
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderModifyExecutedEvent,
    OrderRejectedEvent,
)
from tests.conftest import ManualClock
from tests.unit._account_day import ACCT, BOT, NEW_YORK, STRATEGY, utc
from tests.unit._account_day_orders import Daemon, daemon, live

NOW = utc("2026-07-15T01:00")
RANDOM_IDS = ("broker fill", "adjustment")
"만들 때마다 ``trade_id`` 가 달라지는 종류."

COLUMNS = (
    "trade_id bot_id strategy_id symbol side quantity price status order_type reason "
    "commission timestamp order_id account_id currency exchange"
)
KINDS = {
    "rejected": OrderRejectedEvent,
    "failed": OrderFailedEvent,
    "cancelled": OrderCancelledEvent,
    "modified": OrderModifyExecutedEvent,
}
SEVEN = ("broker fill", "virtual fill", *KINDS, "adjustment")


async def written(made: Daemon) -> dict[str, Any]:
    """방금 쓰인 하나뿐인 거래의 행. 읽고 지운다."""
    db = made.services.db
    [row] = await db.fetch_all("SELECT * FROM trades")
    await db.execute("DELETE FROM trades")
    return dict(row)


async def broker_fill(made: Daemon, account_id: str, exchange: str) -> float:
    services = made.services
    await services.order_tracker.open(
        order_id=f"{account_id}-real",
        account_id=account_id,
        bot_id=BOT,
        strategy_id=STRATEGY,
        broker_order_id="0000001",
        symbol="000001",
        side="buy",
        order_type="limit",
        ordered_qty=10.0,
        submitted_date="20260715",
        exchange=exchange,
    )
    return await services.fill_applier.apply_cumulative(
        account_id=account_id,
        broker_order_id="0000001",
        observed_cumulative=4.0,
        avg_price=100.0,
        submitted_date="20260715",
    )


async def virtual_fill(made: Daemon, account_id: str, exchange: str) -> bool:
    return await made.services.fill_applier.apply_direct_fill(
        account_id=account_id,
        order_id=f"{account_id}-virtual",
        bot_id=BOT,
        strategy_id=STRATEGY,
        symbol="000002",
        side="buy",
        quantity=3.0,
        price=200.0,
        commission=0.5,
        order_type="market",
        exchange=exchange,
        timestamp=NOW,
    )


async def publish(made: Daemon, kind: str, account_id: str, exchange: str) -> None:
    about = "error_message" if kind == "failed" else "reason"
    more: dict[str, Any] = {about: f"why {kind}"}
    if kind in ("rejected", "failed"):
        more["order_type"] = "limit"
    await made.bus.publish(
        KINDS[kind](
            event_id=UUID(int=1 + list(KINDS).index(kind)),
            timestamp=NOW,
            account_id=account_id,
            order_id=f"{account_id}-{kind}",
            bot_id=BOT,
            strategy_id=STRATEGY,
            symbol="000003",
            side="sell",
            quantity=2.0,
            price=300.0,
            exchange=exchange,
            **more,
        )
    )


async def write(made: Daemon, kind: str, account_id: str, exchange: str) -> None:
    if kind == "broker fill":
        assert await broker_fill(made, account_id, exchange) == 4.0
    elif kind == "virtual fill":
        assert await virtual_fill(made, account_id, exchange)
    elif kind == "adjustment":
        await made.services.trade_service.correct_position(
            BOT, "000001", 9.0, account_id=account_id, reason="reconciliation"
        )
    else:
        await publish(made, kind, account_id, exchange)


async def seven(
    made: Daemon, exchange: str, account_id: str = ACCT
) -> dict[str, dict[str, Any]]:
    """일곱 종류의 행. ``exchange`` 는 이벤트와 추적 기록이 싣는 거래소다."""
    rows = {}
    for kind in SEVEN:
        await write(made, kind, account_id, exchange)
        rows[kind] = await written(made)
    return rows


# ── 국내는 고치기 전과 같다 ──

DOMESTIC_ROWS: dict[str, tuple[Any, ...]] = {
    "broker fill": (
        "-",
        "bot-1",
        "s1",
        "000001",
        "buy",
        4.0,
        100.0,
        "filled",
        "limit",
        "",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-real",
        "acc",
        "KRW",
        "KRX",
    ),
    "virtual fill": (
        "25cde9e9-32f4-5f4f-9e35-1ee328188658",
        "bot-1",
        "s1",
        "000002",
        "buy",
        3.0,
        200.0,
        "filled",
        "market",
        "",
        0.5,
        "2026-07-15T01:00:00+00:00",
        "acc-virtual",
        "acc",
        "KRW",
        "KRX",
    ),
    "rejected": (
        "00000000-0000-0000-0000-000000000001",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        300.0,
        "rejected",
        "limit",
        "why rejected",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-rejected",
        "acc",
        "KRW",
        "KRX",
    ),
    "failed": (
        "00000000-0000-0000-0000-000000000002",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        0.0,
        "failed",
        "limit",
        "why failed",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-failed",
        "acc",
        "KRW",
        "KRX",
    ),
    "cancelled": (
        "00000000-0000-0000-0000-000000000003",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        0.0,
        "cancelled",
        "",
        "why cancelled",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-cancelled",
        "acc",
        "KRW",
        "KRX",
    ),
    "modified": (
        "00000000-0000-0000-0000-000000000004",
        "bot-1",
        "s1",
        "000003",
        "sell",
        2.0,
        300.0,
        "modified",
        "",
        "why modified",
        0.0,
        "2026-07-15T01:00:00+00:00",
        "acc-modified",
        "acc",
        "KRW",
        "KRX",
    ),
    "adjustment": (
        "-",
        "bot-1",
        "",
        "000001",
        "adjustment",
        5.0,
        0.0,
        "adjusted",
        "",
        "reconciliation",
        0.0,
        "2026-07-15T01:00:00+00:00",
        None,
        "acc",
        "KRW",
        "KRX",
    ),
}

STORED = {
    "fits": ("KRX", "KRW"),
    "usd": ("KRX", "USD"),
    "blank": ("KRX", ""),
    "lower case": ("KRX", "krw"),
    "nyse": ("NYSE", "KRW"),
    "test": ("TEST", "KRW"),
    "us": ("US", "USD"),
}
"``kis-domestic`` 으로 저장된 (거래소, 통화). 첫 줄만 프리셋과 같다."


@pytest.mark.parametrize("stored", list(STORED))
async def test_every_domestic_row_is_word_for_word_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """어긋난 채 저장된 계좌도 같다. 이벤트의 거래소는 저장된 값이 그대로 실린다."""
    given = live(zone=NEW_YORK) if stored != "fits" else live()
    given.exchange, given.currency = STORED[stored]
    with clock.use_clock(ManualClock(NOW)):
        async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
            kept = made.services.account_service.get_sync(ACCT)
            assert (kept.exchange, kept.currency) == STORED[stored]
            rows = await seven(made, given.exchange)
    for kind, row in rows.items():
        assert row.pop("created_at")
        assert " ".join(row) == COLUMNS
        if kind in RANDOM_IDS:
            assert UUID(row.pop("trade_id"))
            row = {"trade_id": "-", **row}
        *expected, exchange = DOMESTIC_ROWS[kind]
        if kind != "adjustment":
            exchange = given.exchange
        assert tuple(row.values()) == (*expected, exchange), kind
