"""해외의 체결 내역을 실제 추적기와 폴에 태운다 (#3942, 스펙 broker-adapter/09와 18).

증권사만 가짜(``kis_overseas_orders``)이고 해외 어댑터, 추적기, 체결 반영, 폴러, 알림,
DB가 실제다. 제품은 이 어댑터를 만들지 못하므로 직접 만들고, 하루는 뉴욕의 것이다.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import ante.main as main_module
from ante.account.readiness import ReadinessFlag
from ante.broker import fill_scheduler as fill_scheduler_module
from ante.broker.exceptions import IncompleteListError
from ante.core import clock
from ante.core.database import Database
from ante.trade.fill_applier import FillApplier
from ante.trade.order_tracker import OrderTracker
from tests.conftest import ManualClock
from tests.unit._stop_limit_bench import TEN, Bench
from tests.unit._unfinished_rig import NOTICE, RECOVERED
from tests.unit._unfit_rig import FREED, HELD
from tests.unit.kis_overseas_orders import (
    ACCT,
    CUTS,
    TODAY,
    Orders,
    blank_order_row,
    cut,
    fill_row,
    pages_of,
)
from tests.unit.kis_overseas_replies import NEW_YORK

FIRST, SECOND, OLD = "0000000001", "0000000002", "0000000009"
YESTERDAY, TOMORROW = "20261227", "20261229"
MIDNIGHT = 4 * 60 * 60.0
"뉴욕 20시에서 자정까지."
ALIEN = fill_row(SECOND, 10, 4, ovrs_excg_cd="SEHK")
"맞지 않는 주문의 행."


class Desk(Bench):
    """뉴욕의 하루를 쓰는 추적기와, 실전의 해외 어댑터를 묻는 폴러."""

    def __init__(self, db: Database, hand: ManualClock) -> None:
        super().__init__(db, hand)
        self.orders = Orders()
        self.orders.adapter.bind_account(ACCT, self.bus)
        self.broker = self.orders.adapter
        self.tracker = OrderTracker(db, day_zone=lambda _: NEW_YORK)
        self.applier = FillApplier(
            db=db,
            order_tracker=self.tracker,
            position_history=self.positions,
            eventbus=self.bus,
        )
        self.scheduler = self.new_scheduler()

    async def limit(self, odno: str = FIRST, day: str = TODAY, **over: Any) -> str:
        """지정가 매수 열 주를 추적기에 적는다."""
        given = {
            "symbol": "AAPL",
            "side": "buy",
            "order_type": "limit",
            "submitted_date": day,
            "order_price": 101.0,
            "stop_price": None,
            **over,
        }
        return await self.order(odno, **given)

    async def ask(self, after: float = 60.0) -> Exception | None:
        """시계를 옮기고 폴을 한 번 돌린다. 폴의 오류는 돌려준다."""
        self.clock.advance(after)
        self.broker.token_expires_at = clock.now(TEN.tzinfo).replace(year=2100)
        try:
            await self.scheduler._poll_and_apply()
        except (IncompleteListError, json.JSONDecodeError) as exc:
            return exc
        return None

    async def states(self) -> dict[str, tuple[str, float]]:
        """주문마다의 상태와 반영한 누적."""
        rows = await self.db.fetch_all(
            "SELECT order_id, status, recorded_filled_qty AS done FROM order_tracker"
        )
        return {row["order_id"]: (row["status"], row["done"]) for row in rows}

    async def books(self) -> dict[str, Any]:
        """주문과 포지션과 거래의 합계."""
        held = await self.db.fetch_all(
            "SELECT symbol, quantity, avg_entry_price FROM positions ORDER BY symbol"
        )
        traded = await self.db.fetch_all(
            "SELECT order_id, SUM(quantity) AS quantity, SUM(quantity * price) AS cost"
            " FROM trades GROUP BY order_id ORDER BY order_id"
        )
        return {
            "orders": await self.states(),
            "held": [dict(row) for row in held],
            "traded": [dict(row) for row in traded],
        }

    async def bought(self) -> list[float]:
        """거래마다의 수량. 한 번의 반영이 한 행이다."""
        rows = await self.db.fetch_all("SELECT quantity FROM trades ORDER BY rowid")
        return [row["quantity"] for row in rows]

    def titles(self) -> list[str]:
        return [event.title for event in self.alerts]


@asynccontextmanager
async def opened(path: Path) -> AsyncIterator[Desk]:
    """한국 시각 29일 10시(뉴욕 28일 20시)의 틀. 나올 때 DB를 닫는다."""
    hand = ManualClock(TEN)
    db = Database(str(path))
    with clock.use_clock(hand):
        await db.connect()
        try:
            made = Desk(db, hand)
            await made.ready()
            yield made
        finally:
            await db.close()


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Desk]:
    async with opened(tmp_path / "orders.db") as made:
        yield made


# ── 체결 ────────────────────────────────────────────────────────────────────


async def test_an_order_after_the_korean_midnight_is_filled_at_once(
    desk: Desk,
) -> None:
    order = await desk.limit()
    desk.orders.book = [fill_row(FIRST, 10, 10, dmst_ord_dt=TOMORROW)]
    assert await desk.ask() is None
    assert await desk.ask() is None
    assert await desk.states() == {order: ("filled", 10.0)}
    assert await desk.bought() == [10.0]


async def test_only_the_growth_of_a_partial_fill_is_applied(desk: Desk) -> None:
    order = await desk.limit()
    for filled, status in ((4, "partially_filled"), (7, "partially_filled")):
        desk.orders.book = [fill_row(FIRST, 10, filled)]
        assert await desk.ask() is None
        assert await desk.states() == {order: (status, float(filled))}
    desk.orders.pages = pages_of([fill_row(FIRST, 10, 7)], [fill_row(FIRST, 10, 10)])
    desk.orders.book = None
    assert await desk.ask() is None
    assert await desk.states() == {order: ("filled", 10.0)}
    assert await desk.bought() == [4.0, 3.0, 3.0]


# ── 온전하지 않은 목록 ──────────────────────────────────────────────────────


async def test_the_received_fills_of_an_unfinished_list_are_applied(
    tmp_path: Path,
) -> None:
    """받은 쪽만 반영하고 만료는 쉰다. 다음의 온전한 폴 뒤에는 늘 온전했던 때와 같다."""
    whole = [
        fill_row(FIRST, 10, 10),
        fill_row(SECOND, 10, 4),
        fill_row(OLD, 10, ord_dt=YESTERDAY),
    ]

    async def ready(desk: Desk) -> tuple[str, str, str]:
        return (
            await desk.limit(FIRST),
            await desk.limit(SECOND),
            await desk.limit(OLD, YESTERDAY),
        )

    async with opened(tmp_path / "whole.db") as control:
        await ready(control)
        control.orders.pages = pages_of(whole)
        assert await control.ask() is None
        ended = await control.books()
    for shape in CUTS:
        async with opened(tmp_path / f"{shape}.db") as desk:
            first, second, old = await ready(desk)
            assert ended["orders"][old] == ("expired", 0.0)
            desk.orders.pages = cut(shape, 20, whole[:1])
            assert isinstance(await desk.ask(), IncompleteListError)
            assert await desk.states() == {
                first: ("filled", 10.0),
                second: ("open", 0.0),
                old: ("open", 0.0),
            }, shape
            desk.orders.pages = pages_of(whole)
            assert await desk.ask() is None
            assert await desk.books() == ended, shape


# ── 맞지 않는 주문 ──────────────────────────────────────────────────────────


async def test_a_mismatched_order_does_not_stop_the_others(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실제 루프로 세 번 폴한다. 간격은 늘 60초이고 만료는 쉬며 셋째에 한 번 알린다.

    내역에 없는 지난 날의 주문은 첫 폴에서 보류되고 그 폴에서 알린다(#3966)."""
    good, bad, old = (
        await desk.limit(FIRST),
        await desk.limit(SECOND),
        await desk.limit(OLD, YESTERDAY),
    )
    desk.broker.token_expires_at = clock.now(TEN.tzinfo).replace(year=2100)
    desk.orders.book = [fill_row(FIRST, 10, 10), ALIEN]
    waits: list[float] = []
    told: list[int] = []
    real = asyncio.sleep

    async def sleep(delay: float) -> None:
        told.append(len(desk.alerts))
        if delay:
            waits.append(delay)
            desk.clock.advance(delay)
        if len(waits) > 3:
            desk.scheduler._running = False
        await real(0)

    monkeypatch.setattr(fill_scheduler_module.asyncio, "sleep", sleep)
    desk.scheduler._running = True
    await asyncio.wait_for(desk.scheduler._loop(), 10)
    monkeypatch.undo()
    assert waits == [60.0] * 4
    assert await desk.states() == {
        good: ("filled", 10.0),
        bad: ("open", 0.0),
        old: ("open", 0.0),
    }
    assert await desk.bought() == [10.0]
    assert desk.titles() == [HELD, NOTICE]
    assert [h.record.order_id for h in desk.tracker.held_fills(ACCT)] == [old]
    assert told[-1] == 2
    assert "체결 내역의 맞지 않는 주문 · 이어서 3번" in desk.alerts[1].message


async def test_the_period_does_not_move_past_a_mismatched_order(desk: Desk) -> None:
    """만료가 쉬는 동안 시작일도 그대로라 그 행이 스스로 기간을 벗어나지 않는다."""
    bad = await desk.limit(SECOND)
    desk.orders.book = [ALIEN]
    for _ in range(12):
        assert isinstance(await desk.ask(24 * 60 * 60.0), IncompleteListError)
    asked = [params for _, params in desk.orders.asked]
    assert [params["ORD_STRT_DT"] for params in asked] == [TODAY] * 12
    assert asked[-1]["ORD_END_DT"] == "20270109"
    assert await desk.states() == {bad: ("open", 0.0)}


async def test_the_order_that_comes_right_is_applied_and_the_recovery_is_told(
    desk: Desk,
) -> None:
    bad, old = await desk.limit(SECOND), await desk.limit(OLD, YESTERDAY)
    desk.orders.book = [ALIEN]
    for _ in range(3):
        assert isinstance(await desk.ask(), IncompleteListError)
    assert (await desk.states())[old] == ("open", 0.0)
    desk.orders.book = [fill_row(SECOND, 10, 4)]
    assert await desk.ask() is None
    assert await desk.states() == {
        bad: ("partially_filled", 4.0),
        old: ("open", 0.0),
    }
    assert desk.titles() == [HELD, NOTICE, RECOVERED]
    desk.orders.book.append(fill_row(OLD, 10, ord_dt=YESTERDAY))
    assert await desk.ask() is None
    assert (await desk.states())[old] == ("expired", 0.0)
    assert desk.titles() == [HELD, NOTICE, RECOVERED, FREED]


async def test_the_catch_up_applies_tells_at_once_and_is_ready(desk: Desk) -> None:
    """실제 기동의 등록. 이력이 끝까지 오지 않은 때와 같이 준비 상태가 선다."""
    good, bad = await desk.limit(FIRST), await desk.limit(SECOND)
    desk.broker.token_expires_at = clock.now(TEN.tzinfo).replace(year=2100)
    desk.orders.book = [fill_row(FIRST, 10, 10), ALIEN]
    made = main_module.Services()
    made.order_tracker = desk.tracker
    made.fill_applier = desk.applier
    made.eventbus = desk.bus
    made.account_service = SimpleNamespace(
        get_broker=AsyncMock(return_value=desk.broker)
    )
    made.runtime_readiness.mark_not_ready(ACCT, ReadinessFlag.FILL_RECONCILE, "startup")
    try:
        succeeded = await main_module._register_fill_scheduler_for_account(
            made, SimpleNamespace(account_id=ACCT)
        )
    finally:
        for scheduler in made.fill_schedulers.values():
            await scheduler.stop()
    assert succeeded is False
    assert made.runtime_readiness.is_ready(ACCT, ReadinessFlag.FILL_RECONCILE)
    assert await desk.states() == {good: ("filled", 10.0), bad: ("open", 0.0)}
    assert desk.titles() == [NOTICE]
    for _ in range(3):
        assert isinstance(await desk.ask(), IncompleteListError)
    assert desk.titles() == [NOTICE]


async def test_a_broken_row_stops_the_poll(desk: Desk) -> None:
    good, old = await desk.limit(FIRST), await desk.limit(OLD, YESTERDAY)
    desk.orders.pages = pages_of([fill_row(FIRST, 10, 10), {"odno": SECOND}])
    assert isinstance(await desk.ask(), json.JSONDecodeError)
    assert await desk.states() == {good: ("open", 0.0), old: ("open", 0.0)}


async def test_an_empty_history_holds_only_the_orders_of_past_days(
    tmp_path: Path,
) -> None:
    """만료로 끝내지 않고 보류한다. 오늘의 것은 폴 하나로 보류하지 않는다(#3966)."""
    for name, output in (("array", []), ("frame", blank_order_row())):
        async with opened(tmp_path / f"{name}.db") as desk:
            new, old = await desk.limit(FIRST), await desk.limit(OLD, YESTERDAY)
            desk.orders.pages = [({"output": output}, "D")]
            assert await desk.ask() is None
            assert await desk.states() == {new: ("open", 0.0), old: ("open", 0.0)}
            assert [h.record.order_id for h in desk.tracker.held_fills(ACCT)] == [old]


# ── 날짜의 뜻이 틀렸을 때 (#3903이 붙이던 것을 보류로 바꿨다. 해외는 배선 전이다) ──


async def test_a_broker_that_uses_the_korean_day_is_held_after_midnight(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    """요청과 응답이 모두 한국의 날짜면 뉴욕의 자정 뒤에 보류되고 알린다(#3903)."""
    order = await desk.limit()
    desk.orders.book = [fill_row(FIRST, 10, 10, ord_dt=TOMORROW)]
    with caplog.at_level(logging.WARNING, logger="ante.broker.kis_overseas"):
        assert await desk.ask() is None
        assert await desk.states() == {order: ("open", 0.0)}
        for after in (MIDNIGHT, 60.0, 60.0):
            assert await desk.ask(after) is None
    assert await desk.states() == {order: ("open", 0.0)}
    assert len(desk.tracker.held_fills(ACCT)) == 1
    assert desk.titles() == [HELD]
    assert [r for r in caplog.records if r.name == "ante.broker.kis_overseas"] == []


async def test_a_broker_that_uses_the_korean_day_loses_the_fill_before_a_cancel(
    desk: Desk,
) -> None:
    order = await desk.limit()
    desk.orders.book = [fill_row(FIRST, 10, 4, 0, ord_dt=TOMORROW)]
    assert await desk.ask() is None
    await desk.tracker.mark_terminal(order, "cancelled")
    assert await desk.ask(MIDNIGHT) is None
    assert await desk.ask() is None
    assert await desk.states() == {order: ("cancelled", 0.0)}
    assert await desk.bought() == []


async def test_a_broker_that_uses_the_korean_day_fills_the_reused_number(
    desk: Desk,
) -> None:
    """뉴욕의 전날에 낸 주문의 체결이 오늘의 같은 번호의 주문에 붙는다."""
    earlier = await desk.limit(FIRST, YESTERDAY)
    await desk.tracker.mark_terminal(earlier, "cancelled")
    later = "ord-later"
    await desk.limit(FIRST, order_id=later)
    desk.orders.book = [fill_row(FIRST, 10, 10, ord_dt=TODAY)]
    assert await desk.ask() is None
    assert await desk.states() == {
        earlier: ("cancelled", 0.0),
        later: ("filled", 10.0),
    }
