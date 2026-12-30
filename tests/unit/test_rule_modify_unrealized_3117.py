"""매수 주문의 정정은 미실현 손실 룰을 빼고 평가한다 (#3117).

스펙: `docs/specs/rule-engine/07-rule-engine-core.md`의 ``OrderModifyEvent`` 구독 줄,
`05-rule-context.md`의 ``unrealized_pnl``의 설명, `06-rule-catalog.md`의 매수 정정 문장.

실제 Database·FillApplier·PositionHistory·TradeService·Treasury 동기화(가상·실전)·
OrderTracker·RuleEngine·APIGateway로 돈다. 브로커만 가짜다. 정정 이벤트는 ``Bot``처럼
종목·방향 없이 발행해 엔진이 주문 추적 기록으로 채우게 한다.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.account.models import TradingMode
from ante.core import clock
from ante.core.database import Database
from ante.eventbus.events import (
    OrderModifyEvent,
    OrderModifyExecutedEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.rule import RuleEngine
from ante.rule.global_rules import TotalExposureLimitRule
from ante.rule.strategy_rules import PositionSizeRule
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit.test_rule_engine_holdings_price_3102 import (
    _H,
    ACCT,
    BOT,
    A,
    B,
    C,
    _Clock,
)

UL_REASON = "Unrealized loss"
GATED = "modify_partial_or_terminal_unsupported"
"가상 계좌의 정정을 규칙의 승인 뒤에 막는 게이트웨이의 관문의 사유(#3965)."


class _M(_H):
    """주문 추적기를 넣은 엔진과 게이트웨이까지 붙인 하네스."""

    def __init__(self, db: Database, clk: _Clock, *, live: bool) -> None:
        super().__init__(db, clk, live=live)
        mode = TradingMode.LIVE if live else TradingMode.VIRTUAL
        broker_type = "kis-domestic" if live else "test"
        account = make_account(
            ACCT,
            broker_type=broker_type,
            trading_mode=mode,
            broker_config={"is_paper": False},
        )
        self.engine = RuleEngine(
            eventbus=self.bus,
            account_id=ACCT,
            treasury=self.treasury,
            trade_service=self.trade_service,
            account=account,
            runtime_readiness=ready_registry(
                ACCT, broker_type=broker_type, trading_mode=mode
            ),
            order_tracker=self.tracker,
        )
        self.broker = AsyncMock()
        self.broker.modify_order = AsyncMock(side_effect=lambda n, **_: f"{n}+")
        service = AsyncMock()
        service.get_broker = AsyncMock(return_value=self.broker)
        service.get = AsyncMock(return_value=account)
        self.gateway = APIGateway(
            account_service=service,
            eventbus=self.bus,
            rate_config=RateLimitConfig(max_requests=100, window_seconds=60),
            order_tracker=self.tracker,
        )
        self.executed: list[OrderModifyExecutedEvent] = []
        self.asked: list[OrderModifyEvent] = []

    async def start(self, budget: float | None = 1_000_000.0) -> None:
        await super().start(budget)
        self.gateway.start()
        self.bus.subscribe(
            OrderModifyExecutedEvent, self.executed.append, priority=-1000
        )

    async def open_order(
        self, order_id: str, symbol: str, *, side: str = "buy", price: float
    ) -> None:
        await self.tracker.open(
            order_id=order_id,
            account_id=ACCT,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=f"brk-{order_id}",
            symbol=symbol,
            side=side,
            order_type="limit",
            ordered_qty=1.0,
            submitted_date="2026-01-02",
            order_price=price,
        )

    async def modify(self, order_id: str, price: float, quantity: float = 0.0) -> None:
        event = OrderModifyEvent(
            account_id=ACCT,
            order_id=order_id,
            bot_id=BOT,
            strategy_id="s1",
            quantity=quantity,
            price=price,
        )
        self.asked.append(event)
        await self.bus.publish(event)

    def modify_reasons(self) -> list[str]:
        return [e.reason for e in self.modify_rejected]

    def assert_approved_then_gated(self, count: int) -> None:
        """규칙은 모두 승인했고, 막은 것은 그 뒤의 계좌 모드의 관문이다.

        게이트웨이는 받은 승인만 거짓으로 바꾼다. 규칙이 거부한 정정에는 그 표지가 없다.
        """
        assert not self.live
        used = [getattr(event, "_approved", None) for event in self.asked]
        assert used == [False] * count
        assert len(self.rec.contexts) == count
        assert self.modify_reasons() == [GATED] * count
        assert self.broker.modify_order.await_count == 0
        assert self.executed == []


@pytest.fixture
def clk() -> Iterator[_Clock]:
    manual = _Clock(datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC))
    with clock.use_clock(manual):
        yield manual


@pytest.fixture
async def db(tmp_path: Any) -> Any:
    database = Database(str(tmp_path / "modify_3117.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture(params=["live", "virtual"])
async def m(request: pytest.FixtureRequest, db: Database, clk: _Clock) -> _M:
    stack = _M(db, clk, live=request.param == "live")
    await stack.start()
    return stack


TIERS = pytest.mark.parametrize("account", [False, True], ids=["strategy", "account"])


@TIERS
async def test_t1_no_loss_bot_lowers_buy_price(m: _M, account: bool) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 60_000.0})
    m.ul(0.05, account=account)
    await m.open_order("o-a", A, price=55_000.0)

    await m.modify("o-a", 50_000.0)

    if not m.live:
        m.assert_approved_then_gated(1)
        return
    assert m.modify_reasons() == []
    assert m.broker.modify_order.await_count == 1
    assert len(m.executed) == 1


@TIERS
async def test_t2_loss_bot_judges_held_and_unheld_alike(m: _M, account: bool) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.fill(B, 10, 60_000.0)
    await m.sync({A: 50_000.0, B: 50_000.0})
    m.ul(0.05, account=account)
    await m.open_order("o-a", A, price=55_000.0)
    await m.open_order("o-c", C, price=50_000.0)

    await m.modify("o-a", 45_000.0)
    await m.modify("o-c", 45_000.0)

    if not m.live:
        m.assert_approved_then_gated(2)
        return
    assert m.modify_reasons() == []
    assert m.broker.modify_order.await_count == 2


@TIERS
async def test_t3_loss_bot_new_buy_still_rejected(m: _M, account: bool) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.fill(B, 10, 60_000.0)
    await m.sync({A: 50_000.0, B: 50_000.0})
    m.ul(0.05, account=account)

    await m.order(A, price=45_000.0)

    assert m.validated == []
    assert any(UL_REASON in r for r in m.reasons())


async def test_t4_position_size_still_evaluated_on_modify(m: _M) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 60_000.0})
    m.ul(0.05)
    m.engine.add_strategy_rule(
        "s1", PositionSizeRule("ps", {"max_position_amount": 10_000.0})
    )
    await m.open_order("o-a", A, price=55_000.0)

    await m.modify("o-a", 50_000.0, quantity=1.0)

    assert any("Position size" in r for r in m.modify_reasons())
    assert m.broker.modify_order.await_count == 0


async def test_t4_total_exposure_still_evaluated_on_modify(m: _M) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 60_000.0})
    await m.treasury.sync_balance({"total_assets": 10_000_000.0})
    m.ul(0.05, account=True)
    m.engine.add_account_rule(
        TotalExposureLimitRule("te", {"max_exposure_amount": 1.0})
    )
    await m.open_order("o-a", A, price=55_000.0)

    await m.modify("o-a", 50_000.0, quantity=1.0)

    assert any("Total exposure" in r for r in m.modify_reasons())
    assert m.broker.modify_order.await_count == 0


async def test_t5_sell_modify_unchanged(m: _M) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 50_000.0})
    m.ul(0.05)
    await m.open_order("o-s", A, side="sell", price=52_000.0)

    await m.modify("o-s", 51_000.0)

    if not m.live:
        m.assert_approved_then_gated(1)
        assert m.rec.contexts[-1].side == "sell"
        return
    assert m.modify_reasons() == []
    assert m.broker.modify_order.await_count == 1
    assert m.rec.contexts[-1].side == "sell"


@TIERS
async def test_t6_buy_modify_raising_amount_rejected_by_gateway(
    m: _M, account: bool
) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 50_000.0})
    m.ul(0.05, account=account)
    await m.open_order("o-a", A, price=45_000.0)

    await m.modify("o-a", 90_000.0)

    assert m.modify_reasons() == ["modify_budget_increase_unsupported"]
    assert m.broker.modify_order.await_count == 0


@TIERS
async def test_t6b_lowered_buy_raised_back_up_to_original_price_only(
    m: _M, account: bool
) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 50_000.0})
    m.ul(0.05, account=account)
    await m.open_order("o-a", A, price=55_000.0)

    await m.modify("o-a", 45_000.0)
    await m.modify("o-a", 55_000.0)

    if not m.live:
        m.assert_approved_then_gated(2)
        await m.modify("o-a", 56_000.0)
        assert m.modify_reasons()[2:] == ["modify_budget_increase_unsupported"]
        return
    assert m.modify_reasons() == []
    assert m.broker.modify_order.await_count == 2

    await m.modify("o-a", 56_000.0)

    assert m.modify_reasons() == ["modify_budget_increase_unsupported"]
    assert m.broker.modify_order.await_count == 2


async def test_t7_unknown_direction_modify(m: _M) -> None:
    await m.fill(A, 10, 60_000.0)
    await m.sync({A: 50_000.0})
    m.ul(0.05)

    await m.modify("o-missing", 45_000.0)

    assert m.modify_reasons() == ["modify_partial_or_terminal_unsupported"]
    assert m.rec.contexts[-1].side == ""
    assert m.broker.modify_order.await_count == 0
