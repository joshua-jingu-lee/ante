"""실전투자의 stop_limit이 지금 지나는 길을 실제 부품으로 잠근다 (#3856).

규칙 엔진, 자금, 게이트웨이, 스탑 관리자, 국내 어댑터가 실제이고 HTTP만 가짜다.
어댑터가 stop_limit을 낼 수 있게 된 뒤에도 게이트웨이는 관리자에 등록한다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.core.database import Database
from ante.eventbus.events import NotificationEvent, OrderApprovedEvent, OrderFailedEvent
from tests.unit._kis_wire import Wire, adapter
from tests.unit._order_type_chain import ACCT, BOT, SYMBOL, Chain
from tests.unit._readiness_gate_helpers import make_account

LIMIT, STOP = 890.0, 900.0


@pytest.fixture
async def chain(tmp_path: Path) -> AsyncIterator[tuple[Chain, Wire]]:
    db = Database(str(tmp_path / "chain.db"))
    await db.connect()
    account = make_account(
        ACCT,
        broker_type="kis-domestic",
        trading_mode=TradingMode.LIVE,
        broker_config={"is_paper": False},
    )
    made, wire = Chain(db, account), Wire()
    made.broker = adapter(wire)
    try:
        await made.start()
        yield made, wire
    finally:
        try:
            await made.stops.stop()
            made.gateway.stop()
        finally:
            await db.close()


def approved(side: str) -> OrderApprovedEvent:
    return OrderApprovedEvent(
        order_id="ord-1",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id="st1",
        symbol=SYMBOL,
        side=side,
        quantity=1.0,
        order_type="stop_limit",
        price=LIMIT,
        stop_price=STOP,
        reserved_amount=0.0,
    )


@pytest.mark.parametrize(
    ("side", "before", "tr_id"),
    [("sell", 1000.0, "TTTC0011U"), ("buy", 800.0, "TTTC0012U")],
)
async def test_a_live_stop_limit_is_registered_and_fires_as_a_limit_order(
    chain: tuple[Chain, Wire], side: str, before: float, tr_id: str
) -> None:
    """승인은 요청 없이 등록 하나이고, 가격이 닿으면 지정가의 요청이 한 번 나간다."""
    made, wire = chain
    made.stops._is_in_session = lambda *_: True  # type: ignore[method-assign]

    await made.bus.publish(approved(side))
    assert len(made.stops.active_orders) == 1
    assert wire.sent == []

    await made.stops.on_price_update(SYMBOL, before, account_id=ACCT)
    assert wire.sent == []

    await made.stops.on_price_update(SYMBOL, STOP, account_id=ACCT)
    ((sent_tr, body),) = wire.sent
    assert sent_tr == tr_id
    assert (body["ORD_DVSN"], body["ORD_UNPR"]) == ("00", "890")
    assert "CNDT_PRIC" not in body
    assert made.stops.active_orders == []
    assert made.seen[OrderFailedEvent] == made.seen[NotificationEvent] == []


async def test_without_a_manager_nothing_is_sent(chain: tuple[Chain, Wire]) -> None:
    """관리자가 없는 게이트웨이의 stop_limit은 요청 없이 실패로 끝난다."""
    made, wire = chain
    made.gateway._stop_order_manager = None

    await made.bus.publish(approved("sell"))

    assert wire.sent == []
    failed: list[Any] = made.seen[OrderFailedEvent]
    assert [f.order_type for f in failed] == ["stop_limit"]
