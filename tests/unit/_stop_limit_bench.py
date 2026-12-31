"""스톱지정가의 감시를 실제 추적기와 폴러로 돌리는 틀 (#3858).

증권사만 가짜다. 이력은 증권사의 원시 행을 실제 ``_fold_order_history`` 에 흘려 만든다.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.broker.kis import KISDomesticAdapter
from ante.core import clock
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.trade.fill_applier import FillApplier
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from tests.conftest import ManualClock

ACCT, BOT, SYMBOL = "acct1", "bot1", "005930"
TODAY, YESTERDAY = "20261229", "20261228"
TEN = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
"한국 시각으로 12월 29일 10시."

UNKNOWN = "스톱지정가와 맞아떨어지는 모르는 체결 — 직접 확인 필요"
PRICE = "스톱지정가의 조건 가격이 다름 — 직접 확인 필요"
MISSING = "스톱지정가가 증권사의 주문 내역에 없음 — 직접 확인 필요"
ENDED = "스톱지정가가 증권사에서 거부되거나 취소됨 — 직접 확인 필요"

type Raw = dict[str, Any]
type Alerts = list[tuple[str, tuple[str, ...]]]


def own(odno: str = "0000000001", **over: Any) -> Raw:
    """걸려 있는 주문의 행. 조건 가격 900, 열 주의 매도."""
    return {
        "ord_dt": TODAY,
        "odno": odno,
        "orgn_odno": "",
        "pdno": SYMBOL,
        "sll_buy_dvsn_cd": "01",
        "ord_qty": "10",
        "tot_ccld_qty": "0",
        "tot_ccld_amt": "0",
        "ord_unpr": "890",
        "stpm_cndt_pric": "900",
        "rjct_qty": "0",
        "cncl_yn": "",
        "cncl_cfrm_qty": "0",
        **over,
    }


def filled(odno: str = "0000000001", **over: Any) -> Raw:
    """열 주가 다 체결된 행."""
    return own(odno, **{"tot_ccld_qty": "10", "tot_ccld_amt": "8900", **over})


def stranger(**over: Any) -> Raw:
    """낸 주문과 내용이 같은 다른 번호의 체결."""
    return filled("0000000077", **over)


class History:
    """원시 행을 실제 접기에 흘려 주는 증권사. 주문과 취소의 길은 없다."""

    history_proofs = None

    def __init__(self) -> None:
        self.raw: list[Raw] = []
        self.calls = 0
        self.error: Exception | None = None

    async def get_order_history(
        self, from_date: str | None = None, to_date: str | None = None
    ) -> list[dict[str, Any]]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return KISDomesticAdapter._fold_order_history(self.raw)


class Bench:
    """계좌 하나의 추적기와 체결 반영과 폴러와 버스."""

    def __init__(self, db: Database, hand: ManualClock) -> None:
        self.db = db
        self.clock = hand
        self.bus = EventBus()
        self.tracker = OrderTracker(db)
        self.positions = PositionHistory(db)
        self.recorder = TradeRecorder(db, self.positions)
        self.applier = FillApplier(
            db=db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
        )
        self.broker: Any = History()
        self.alerts: list[NotificationEvent] = []
        self.bus.subscribe(NotificationEvent, self.alerts.append)
        self.scheduler = self.new_scheduler()

    async def ready(self) -> Bench:
        await self.tracker.initialize()
        await self.positions.initialize()
        await self.recorder.initialize()
        return self

    def new_scheduler(self, **over: Any) -> FillReconcileScheduler:
        given = {"eventbus": self.bus, "broker": self.broker, **over}
        return FillReconcileScheduler(
            order_tracker=self.tracker,
            fill_applier=self.applier,
            account_id=ACCT,
            **given,
        )

    async def order(self, odno: str = "0000000001", **over: Any) -> str:
        """주문을 추적기에 적는다. 기본은 조건 가격 900.7의 스톱지정가 매도 열 주."""
        order_id = f"ord-{int(odno)}"
        await self.tracker.open(
            **{
                "order_id": order_id,
                "account_id": ACCT,
                "bot_id": BOT,
                "strategy_id": "st1",
                "broker_order_id": odno,
                "symbol": SYMBOL,
                "side": "sell",
                "order_type": "stop_limit",
                "ordered_qty": 10.0,
                "submitted_date": TODAY,
                "order_price": 890.0,
                "stop_price": 900.7,
                **over,
            }
        )
        return order_id

    async def poll(self, *raw: Raw, after: float = 60.0) -> Alerts:
        """시계를 옮기고 폴을 한 번 돌려 그 폴이 낸 알림을 돌려준다."""
        self.broker.raw = list(raw)
        return await self.poll_as_is(after)

    async def poll_as_is(self, after: float = 60.0) -> Alerts:
        """증권사의 이력을 바꾸지 않고 폴을 한 번 돌린다."""
        self.clock.advance(after)
        before = len(self.alerts)
        await self.scheduler._poll_and_apply()
        return told(self.alerts[before:])

    async def rows(self) -> Mapping[str, list[dict[str, Any]]]:
        """추적기와 포지션과 거래의 행 전부."""
        return {
            table: await self.db.fetch_all(f"SELECT * FROM {table} ORDER BY 1")
            for table in ("order_tracker", "positions", "trades")
        }


def told(events: list[NotificationEvent]) -> Alerts:
    """알림의 제목과, 그것이 우리 주문으로 적은 번호. 읽기의 회복은 뺀다."""
    events = [event for event in events if event.title != "체결 내역의 읽기 회복"]
    for event in events:
        assert (event.level, event.category) == ("error", "trade")
        assert f"계좌 `{ACCT}`" in event.message
    mine = re.compile(rf"봇 `{BOT}` · 주문번호 `0*(\d+)`")
    return [(e.title, tuple(mine.findall(e.message))) for e in events]


def seconds_to(hand: ManualClock, at: datetime) -> float:
    return (at - hand.now(UTC)) / timedelta(seconds=1)


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncIterator[Bench]:
    """한국 시각 10시에 선 시계와 빈 DB의 틀."""
    hand = ManualClock(TEN)
    db = Database(str(tmp_path / "watch.db"))
    with clock.use_clock(hand):
        await db.connect()
        try:
            yield await Bench(db, hand).ready()
        finally:
            await db.close()
