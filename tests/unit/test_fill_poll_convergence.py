"""체결이 주기 조회의 누적만으로 반영되고 정산된다 (#3870).

실제 DB, 추적기, 반영기, outbox와 발행기, 자금, 폴러의 루프를 돌린다. 가짜는 증권사의
체결 이력과 루프의 기다림뿐이다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ante.broker import fill_scheduler as fill_scheduler_module
from ante.broker.exceptions import APIError
from ante.broker.fill_scheduler import FillReconcileScheduler, business_date_kst
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import OrderFilledEvent
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox, FillOutboxPublisher
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from ante.treasury import Treasury

ACCOUNT = "acc-live"
BOT = "bot-1"
SYMBOL = "005930"
ORDER = "ord-1"
BROKER_ORDER = "0001"
QUANTITY = 100.0
LIMIT = 10_000.0
FILL_PRICE = 9_900.0
BUDGET = 5_000_000.0
RESERVED = QUANTITY * LIMIT
WAIT_SECONDS = 10.0

pytestmark = pytest.mark.usefixtures("manual_clock")


class _History:
    """폴마다 답을 하나씩 준다: 누적 체결 수량이나 던질 예외."""

    history_proofs = None

    def __init__(self) -> None:
        self.answers: list[float | Exception] = []
        self.calls = 0

    async def get_order_history(
        self, from_date: str | None = None, to_date: str | None = None
    ) -> list[dict[str, Any]]:
        answer = self.answers[self.calls]
        self.calls += 1
        if isinstance(answer, Exception):
            raise answer
        return [
            {
                "order_id": BROKER_ORDER,
                "symbol": SYMBOL,
                "side": "buy",
                "quantity": QUANTITY,
                "filled_quantity": answer,
                "price": FILL_PRICE,
                "status": "filled",
                "timestamp": business_date_kst(),
            }
        ]


@dataclass
class _Desk:
    db: Database
    tracker: OrderTracker
    positions: PositionHistory
    treasury: Treasury
    publisher: FillOutboxPublisher
    history: _History
    poller: FillReconcileScheduler
    fills: list[OrderFilledEvent]

    async def held(self) -> float:
        current = await self.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
        return float(current["quantity"])


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[_Desk]:
    """예산 안에서 100주의 지정가 매수가 예약되고 접수된 상태."""
    db = Database(str(tmp_path / "poll.db"))
    await db.connect()
    try:
        bus = EventBus()
        positions = PositionHistory(db)
        await positions.initialize()
        recorder = TradeRecorder(db, positions)
        await recorder.initialize()
        recorder.subscribe(bus)
        tracker = OrderTracker(db)
        await tracker.initialize()
        outbox = FillOutbox(db)
        await outbox.initialize()
        publisher = FillOutboxPublisher(outbox=outbox, eventbus=bus)
        treasury = Treasury(
            db=db,
            eventbus=bus,
            account_id=ACCOUNT,
            buy_commission_rate=0.0,
            sell_commission_rate=0.0,
            order_tracker=tracker,
        )
        await treasury.initialize()
        await treasury.set_account_balance(BUDGET)
        await treasury.allocate(BOT, BUDGET)
        fills: list[OrderFilledEvent] = []
        bus.subscribe(OrderFilledEvent, fills.append, priority=-1000)
        assert await treasury.reserve_for_order(BOT, ORDER, RESERVED)
        await tracker.open(
            order_id=ORDER,
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="strategy-1",
            broker_order_id=BROKER_ORDER,
            symbol=SYMBOL,
            side="buy",
            order_type="limit",
            ordered_qty=QUANTITY,
            submitted_date=business_date_kst(),
            order_price=LIMIT,
        )
        history = _History()
        poller = FillReconcileScheduler(
            broker=history,  # type: ignore[arg-type]
            order_tracker=tracker,
            fill_applier=FillApplier(
                db=db,
                order_tracker=tracker,
                position_history=positions,
                eventbus=bus,
                outbox=outbox,
                publisher=publisher,
            ),
            account_id=ACCOUNT,
        )
        yield _Desk(db, tracker, positions, treasury, publisher, history, poller, fills)
    finally:
        await db.close()


async def _run_polls(
    desk: _Desk,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[float | Exception],
    after_poll: Callable[[], Awaitable[None]] | None = None,
) -> list[float]:
    """폴러의 실제 루프를 답의 수만큼 돌리고, 루프가 기다린 간격들을 돌려준다."""
    desk.history.answers = answers
    waits: list[float] = []

    async def _sleep(delay: float) -> None:
        if after_poll is not None and waits:
            await after_poll()
        waits.append(delay)
        if desk.history.calls == len(answers):
            desk.poller._running = False

    monkeypatch.setattr(fill_scheduler_module.asyncio, "sleep", _sleep)
    desk.poller._running = True
    await asyncio.wait_for(desk.poller._loop(), WAIT_SECONDS)
    return waits


async def test_repeated_polls_apply_and_settle_a_buy_once(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """누적 40, 40, 100을 차례로 본 매수는 40과 60으로 두 번만 반영된다. 끝나면
    예약이 0이고 지출이 체결 금액이다."""
    held: list[float] = []
    budgets: list[tuple[float, float]] = []

    async def _look() -> None:
        await desk.publisher.catch_up_once()
        held.append(await desk.held())
        budget = desk.treasury.get_budget(BOT)
        assert budget is not None
        budgets.append((budget.reserved, budget.spent))

    waits = await _run_polls(desk, monkeypatch, [40.0, 40.0, 100.0], _look)

    assert waits == [60.0] * 4
    assert held == [40.0, 40.0, 100.0]
    assert [f.quantity for f in desk.fills] == [40.0, 60.0]
    trades = await desk.db.fetch_all(
        "SELECT quantity, price FROM trades WHERE status = 'filled' ORDER BY rowid"
    )
    assert [(t["quantity"], t["price"]) for t in trades] == [
        (40.0, FILL_PRICE),
        (60.0, FILL_PRICE),
    ]
    assert budgets == [
        (RESERVED - 40.0 * FILL_PRICE, 40.0 * FILL_PRICE),
        (RESERVED - 40.0 * FILL_PRICE, 40.0 * FILL_PRICE),
        (0.0, QUANTITY * FILL_PRICE),
    ]
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None
    assert budget.available == BUDGET - QUANTITY * FILL_PRICE
    record = await desk.tracker.get(ORDER)
    assert record is not None
    assert (record.status, record.recorded_filled_qty) == ("filled", QUANTITY)


async def test_transient_errors_widen_the_wait_and_the_next_poll_still_applies(
    desk: _Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """증권사의 일시 오류가 이어지면 120, 240, 480, 480초로 늘고, 그 밖의 예외 뒤에는
    60초로 돌아간다. 그 뒤 처음 성공한 조회가 그동안의 체결을 반영한다."""
    down = [APIError("busy", retryable=True, status_code=503) for _ in range(4)]

    waits = await _run_polls(desk, monkeypatch, [*down, ValueError("bug"), 100.0])

    assert waits == [60.0, 120.0, 240.0, 480.0, 480.0, 60.0, 60.0]
    assert await desk.held() == QUANTITY
