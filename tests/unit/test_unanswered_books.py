"""모르는 주문의 끝과 대사와 매수의 규칙의 맞물림 (#3945, 18 4.7절의 대가).

규칙 엔진, 자금의 동기화, 대사와 추적기가 실제이고, 증권사는 제 장부로 보유를 답한다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.bot.config import BotStatus
from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.core import clock
from ante.eventbus.events import (
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
)
from ante.rule.engine import build_rules
from ante.trade.order_tracker import FillDoubt
from ante.trade.reconciler import PositionReconciler
from tests.unit import _unanswered_rig as rig
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Hands,
    _Answer,
    ok,
    signal,
    within,
)
from tests.unit._unanswered_rig import (
    DAY,
    GONE,
    ORDERS,
    TITLE,
    LosingExchange,
    World,
    lose,
    world,
)
from tests.unit._unanswered_table import _stray
from tests.unit.test_kis_order_outcome_unknown import _status

PRICE = 500.0
"증권사의 지금 가격. 산 가격보다 낮아 손실이다."
RULES: dict[str, dict[str, Any]] = {
    "position_size": {"max_position_amount": 22000.0, "max_position_percent": 1.0},
    "unrealized_loss_limit": {"max_unrealized_loss_percent": 0.0055},
}


class Books(LosingExchange):
    """이력의 모든 체결을 셈한 보유와 잔고로 답하는 증권사."""

    def holdings(self) -> dict[str, tuple[float, float]]:
        found: dict[str, tuple[float, float]] = {}
        for row in [*(o.row for o in self.orders.values()), *self.extra]:
            have, cost = found.get(row["pdno"], (0.0, 0.0))
            more = float(row["tot_ccld_qty"] or 0), float(row["tot_ccld_amt"] or 0)
            found[row["pdno"]] = (have + more[0], cost + more[1])
        return {name: held for name, held in found.items() if held[0]}

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if url.endswith("inquire-psbl-order"):
            return _Answer(self, ok(ord_psbl_cash="1", nrcvb_buy_amt="1"))
        if url.endswith("inquire-price"):
            return _Answer(self, ok(stck_prpr=f"{PRICE:g}"))
        if not url.endswith("inquire-balance"):
            return super().get(url, headers, params)
        held = self.holdings()
        rows = [
            {
                "pdno": name,
                "prdt_name": "f",
                "hldg_qty": f"{quantity:g}",
                "pchs_avg_pric": f"{cost / quantity:g}",
                "prpr": f"{PRICE:g}",
                "evlu_amt": f"{quantity * PRICE:g}",
            }
            for name, (quantity, cost) in held.items()
        ]
        worth = sum(quantity for quantity, _ in held.values()) * PRICE
        total = {
            "dnca_tot_amt": "10000000",
            "tot_evlu_amt": f"{1e7 + worth:g}",
            "evlu_amt_smtl_amt": f"{worth:g}",
            "pchs_amt_smtl_amt": "0",
        }
        body = {"rt_cd": "0", "output1": rows, "output2": [total]}
        return _Answer(self, _status(200, json.dumps(body)))


@pytest.fixture
async def at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    monkeypatch.setattr(rig, "LosingExchange", Books)
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            made.repeat()
            await made.desk.hold()
            made.told.clear()
            yield made


async def judged(at: World, rule: str) -> str:
    """그 규칙만 켠 봇의 매수의 거부의 사유. 통과하면 빈 글이다."""
    desk = at.desk
    desk.treasury._sync_interval_seconds = 300
    await desk.treasury._do_sync(desk.broker, desk.positions)
    desk.engine.clear_rules()
    for made in build_rules([{"type": rule, **RULES[rule]}]):
        desk.engine.add_account_rule(made)
    seen: list[Any] = []

    async def publish(event: Any) -> None:
        seen.append(event)

    bus = desk.engine._eventbus
    desk.engine._eventbus = SimpleNamespace(publish=publish)  # type: ignore[assignment]
    try:
        await desk.engine._on_order_request(
            OrderRequestEvent(
                account_id=ACCOUNT,
                bot_id=BOT,
                strategy_id="s1",
                symbol=SYMBOL,
                side="buy",
                quantity=10.0,
                price=1000.0,
                order_type="limit",
                exchange="KRX",
            )
        )
    finally:
        desk.engine._eventbus = bus
        desk.engine.clear_rules()
    refused = [e.reason for e in seen if isinstance(e, OrderRejectedEvent)]
    assert refused or any(isinstance(e, OrderValidatedEvent) for e in seen)
    return refused[0] if refused else ""


async def reconcile(at: World) -> None:
    desk = at.desk
    bots = [{"bot_id": BOT, "account_id": ACCOUNT, "status": BotStatus.RUNNING}]
    reconciler = PositionReconciler(
        trade_service=desk.trades,
        eventbus=desk.bus,
        order_tracker=desk.tracker,
        account_service=desk.accounts,
    )
    scheduler = ReconcileScheduler(
        reconciler,
        desk.broker,
        SimpleNamespace(list_bots=lambda: bots),  # type: ignore[arg-type]
        desk.bus,
        broker_account_id=ACCOUNT,
    )
    await within(scheduler.run_once())


async def book(at: World) -> float:
    held = await at.desk.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
    return float(held["quantity"])


async def _next_day(at: World) -> None:
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await at.poll()


@pytest.mark.parametrize("rule", RULES)
async def test_after_the_doubt_of_the_day_ends_a_buy_waits_for_the_reconcile(
    at: World, rule: str
) -> None:
    """까닭이 풀린 뒤에도 대사가 다시 판정할 때까지는 고치지 못한 보유로 매수를
    판정하지 않고 막는다. 대사의 뒤에는 규칙대로다."""
    await lose(at, *ORDERS["지정가 매수"], None)
    at.exchange.extra = [_stray(at)]
    await _next_day(at)
    await reconcile(at)
    assert (await judged(at, rule)).startswith("fills_unsettled: unowned_fill")
    before = await book(at)

    at.exchange.extra[0]["odno"] = "0000000077"
    await _next_day(at)
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    assert [d.kind for d in at.desk.tracker.doubts(ACCOUNT)] == [FillDoubt.RESTED]
    pending = "fills_unsettled: reconcile_pending"
    assert (await judged(at, rule), await book(at)) == (pending, before)

    await reconcile(at)
    assert await book(at) == at.exchange.holdings()[SYMBOL][0] != before
    refused = await judged(at, rule)
    assert refused and "fills_unsettled" not in refused


async def test_a_fill_that_appears_after_the_last_look_is_not_told(at: World) -> None:
    """받아들이는 대가: 행을 지운 뒤에 나타난 체결은 알리지 않는다. 대사만 고친다."""
    await lose(at, *ORDERS["지정가 매수"], 10.0)
    at.exchange.hidden = {at.number}
    before = await book(at)
    for _ in range(2):
        await _next_day(at)
    await at.poll()
    assert at.desk.tracker.submissions.left(ACCOUNT) == []
    assert [n.title for n in at.told if n.title == GONE] == [GONE]
    at.told.clear()
    at.exchange.hidden = set()
    for _ in range(3):
        await _next_day(at)
    assert [n for n in at.told if at.order_id in n.message] == []
    await reconcile(at)
    assert await book(at) == before + 10.0


async def test_the_unknown_order_is_told_before_the_history_is_asked(
    at: World,
) -> None:
    await lose(at, *ORDERS["지정가 매수"], None)
    await at.desk.give(signal("limit"))
    await at.reboot()
    at.told.clear()
    told: list[bool] = []
    real = at.exchange.get

    def get(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        told.append(any(n.title == TITLE for n in at.told))
        return real(url, headers, params)

    at.exchange.get = get  # type: ignore[method-assign]
    await at.poll()
    assert told and all(told)


async def test_a_cancelled_poll_does_not_ask_the_day(at: World) -> None:
    """서버의 정지가 증권사의 조회를 기다리지 않는다. 본 조회를 읽은 뒤에 끊는다."""
    await lose(at, *ORDERS["지정가 매수"], None)
    at.hands.clock.advance(DAY)
    await at.desk.give(signal("limit"))
    tracker: Any = at.desk.tracker
    real, reached = tracker.expire_stale, asyncio.Event()

    async def held(*_: Any, **__: Any) -> int:
        reached.set()
        await asyncio.Event().wait()
        return 0

    tracker.expire_stale = held
    at.exchange.asked.clear()
    poll = asyncio.ensure_future(at.desk.poller._poll_and_apply())
    try:
        await until(reached.is_set, "만료에 닿음")
        poll.cancel()
        await asyncio.wait({poll}, timeout=10.0)
        assert poll.cancelled()
    finally:
        tracker.expire_stale = real
    assert at.exchange.asked == [("20261230", "20261230")]
    assert len(at.desk.tracker.submissions.unknown(ACCOUNT)) == 1


async def test_the_first_time_of_the_end_is_kept(at: World) -> None:
    """뒤의 PR이 기댈 값이다. 다시 끝낸다고 적어도 처음 적은 때가 남는다."""
    await lose(at, *ORDERS["지정가 매수"], None)
    store = at.desk.tracker.submissions
    for when in ("2026-12-30T00:00:00+00:00", "2026-12-31T00:00:00+00:00"):
        await store.end([at.order_id], when)
        [row] = await at.desk.db.fetch_all("SELECT absent_at FROM order_submissions")
        [left] = store.left(ACCOUNT)
        assert row["absent_at"] == left.absent_at == "2026-12-30T00:00:00+00:00"
