"""규칙 엔진을 거치지 않고 온 매수 스탑과, 매도와 시장가와 지정가의 예약 (#3867).

매수 ``stop_limit`` 의 예약은 ``test_stop_limit_reservation.py`` 가 본다. ``stop`` 은
규칙 엔진이 앞에서 거부한다. 그래도 닿으면 예약할 가격이 없으므로 거부로 끝난다.
"""

from __future__ import annotations

import pytest

from ante.account.readiness import ReadinessFlag, RuntimeReadinessRegistry
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderRejectedEvent,
    OrderValidatedEvent,
)
from ante.treasury import Treasury

ACCOUNT_ID = "domestic"
CURRENCY = "KRW"


def _gate_ready_registry(account_id: str = ACCOUNT_ID) -> RuntimeReadinessRegistry:
    """#2398 계층2 gate 통과용 ready registry((test, virtual) → treasury_sync)."""
    reg = RuntimeReadinessRegistry()
    reg.mark_ready(account_id, ReadinessFlag.TREASURY_SYNC)
    return reg


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def eventbus():
    return EventBus()


@pytest.fixture
async def treasury(db, eventbus):
    t = Treasury(
        db=db,
        eventbus=eventbus,
        account_id=ACCOUNT_ID,
        currency=CURRENCY,
        buy_commission_rate=0.00015,
        sell_commission_rate=0.00195,
        # #2398: 계층2 gate 통과(기존 stop no-reserve 동작 보존).
        runtime_readiness=_gate_ready_registry(),
    )
    await t.initialize()
    await t.set_account_balance(10_000_000.0)
    return t


class TestReserveByType:
    async def test_a_buy_stop_without_a_price_is_refused(self, treasury, eventbus):
        """예약 없이 승인되지 않고, 예산도 바뀌지 않는다."""
        await treasury.allocate("bot1", 1_000_000.0)
        approved: list[OrderApprovedEvent] = []
        rejected: list[OrderRejectedEvent] = []
        eventbus.subscribe(OrderApprovedEvent, lambda e: approved.append(e))
        eventbus.subscribe(OrderRejectedEvent, lambda e: rejected.append(e))

        await eventbus.publish(
            OrderValidatedEvent(
                order_id="ord-stop-2",
                bot_id="bot1",
                strategy_id="A7",
                symbol="069500",
                side="buy",
                quantity=1.0,
                price=None,
                order_type="stop",
                stop_price=1000.0,
                account_id=ACCOUNT_ID,
            )
        )

        assert approved == []
        assert [e.reason.split(":")[0] for e in rejected] == ["reserve_amount_invalid"]
        assert treasury.get_available("bot1") == 1_000_000.0
        assert treasury.get_reservations("bot1") == {}

    async def test_sell_stop_unaffected(self, treasury, eventbus):
        """매도 stop은 기존 sell-side no-reserve 동작이 유지된다."""
        await treasury.allocate("bot1", 1_000_000.0)

        approved: list[OrderApprovedEvent] = []
        eventbus.subscribe(OrderApprovedEvent, lambda e: approved.append(e))

        await eventbus.publish(
            OrderValidatedEvent(
                order_id="ord-sell-stop-1",
                bot_id="bot1",
                strategy_id="A7",
                symbol="069500",
                side="sell",
                quantity=1.0,
                price=None,
                order_type="stop",
                stop_price=900.0,
                account_id=ACCOUNT_ID,
            )
        )

        assert len(approved) == 1
        assert approved[0].side == "sell"
        assert approved[0].order_type == "stop"
        assert approved[0].reserved_amount == 0.0

    async def test_buy_market_unchanged(self, treasury, eventbus):
        """일반 market buy의 reserve 동작은 회귀 없이 유지된다."""
        await treasury.allocate("bot1", 1_000_000.0)

        approved: list[OrderApprovedEvent] = []
        eventbus.subscribe(OrderApprovedEvent, lambda e: approved.append(e))

        await eventbus.publish(
            OrderValidatedEvent(
                order_id="ord-mkt-1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                price=50_000.0,
                order_type="market",
                account_id=ACCOUNT_ID,
            )
        )

        assert len(approved) == 1
        evt = approved[0]
        assert evt.order_type == "market"
        assert evt.reserved_amount > 0.0
        budget = treasury.get_budget("bot1")
        assert budget is not None
        assert budget.reserved > 0.0
        assert budget.available < 1_000_000.0

    async def test_buy_limit_unchanged(self, treasury, eventbus):
        """일반 limit buy의 reserve 동작은 회귀 없이 유지된다."""
        await treasury.allocate("bot1", 1_000_000.0)

        approved: list[OrderApprovedEvent] = []
        eventbus.subscribe(OrderApprovedEvent, lambda e: approved.append(e))

        await eventbus.publish(
            OrderValidatedEvent(
                order_id="ord-lim-1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=5.0,
                price=60_000.0,
                order_type="limit",
                account_id=ACCOUNT_ID,
            )
        )

        assert len(approved) == 1
        evt = approved[0]
        assert evt.order_type == "limit"
        # 5 * 60000 + commission(0.00015) ≈ 300_045
        assert evt.reserved_amount == pytest.approx(
            5.0 * 60_000.0 * (1 + 0.00015), rel=1e-6
        )
        budget = treasury.get_budget("bot1")
        assert budget is not None
        assert budget.reserved == pytest.approx(evt.reserved_amount, rel=1e-6)
