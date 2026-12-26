"""삭제로 가거나 목록에 없는 봇의 주문을 게이트웨이가 내지 않는다 (#3755).

실제 관리자, 규칙 엔진, 자금 관리, 게이트웨이, 추적기, 스탑 관리자와 SQLite DB 위에서
보고 증권사와 계좌 조회만 가짜다. 표 ``DEPARTURES`` 의 칸을 모두 게이트웨이를 지나는
동작으로 보고(스탑의 등록은 묻는 자리가 없어 뺀다, #3867), 손실 통제의 칸은 끝에서
증권사의 호출과 남은 스탑이 0임을 본다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import AccountStatus, TradingMode
from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import Stage
from ante.bot.outbound import DEPARTURES, Answer, Departure, Standing
from ante.broker.exceptions import APIError
from ante.core import Database
from ante.eventbus.events import (
    AccountSuspendedEvent,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.main import _subscribe_order_tracker
from ante.rule.engine import RuleEngine
from ante.strategy import Signal
from tests.unit._readiness_gate_helpers import ready_registry
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    OTHER,
    Calls,
    Failing,
    Idle,
    Rig,
    fill,
    until,
)

WAIT = 10.0
QUICK = 5.0
ORDER = "ord-1"
GHOST = "bot-ghost"
REFUSED = "bot_deleted"
TITLE = "삭제 중이거나 삭제된 봇의 주문을 내지 않음"
POSITION_LINE = "포지션이 남아 있습니다 — 직접 확인하세요"
ACCOUNT_TITLE = "주문 차단: account not_ready"
SWEEP_TITLE = "계좌 정지 — 주문 정리 결과"


class StopOnFill(Idle):
    async def on_fill(self, _fill: Any) -> list[Signal]:
        return [
            Signal(
                symbol="005930",
                side="sell",
                quantity=1.0,
                order_type="stop_limit",
                price=85.0,
                stop_price=90.0,
            )
        ]


class SellOnFill(Idle):
    async def on_fill(self, _fill: Any) -> list[Signal]:
        return [Signal(symbol="005930", side="sell", quantity=1.0)]


class FakeBroker:
    def __init__(self) -> None:
        self.placed: list[dict[str, Any]] = []
        self.modified: list[str] = []
        self.cancelled: list[str] = []
        self.accepts = True
        self.cancelling = Hold()

    async def place_order(self, **kw: Any) -> str:
        self.placed.append(kw)
        return f"bk-{len(self.placed)}"

    async def modify_order(self, broker_order_id: str, **kw: Any) -> bool:
        self.modified.append(broker_order_id)
        return True

    async def cancel_order(self, broker_order_id: str, **_: Any) -> bool:
        self.cancelled.append(broker_order_id)
        await self.cancelling.pass_by()
        return self.accepts


class BrokenGate:
    def refuses(self, bot_id: str, departure: str) -> bool:
        raise RuntimeError("관문의 가짜 결함")


class Hold:
    """켜면 그 자리에 온 호출을 붙든다. 온 수를 세고 닫기가 실패 때도 놓는다."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.seen = 0

    def close(self) -> None:
        self.gate.clear()

    def open(self) -> None:
        self.gate.set()

    async def pass_by(self) -> None:
        if not self.gate.is_set():
            self.seen += 1
        await self.gate.wait()


class GateRig(Rig):
    """관리자의 틀에 규칙 엔진과 게이트웨이를 잇는다."""

    async def setup(self, **kwargs: Any) -> None:
        await super().setup(**kwargs)
        self.broker = FakeBroker()
        self.account: Any = SimpleNamespace(
            account_id=ACCT,
            status=AccountStatus.ACTIVE,
            broker_type="kis-domestic",
            broker_config={"is_paper": False},
            trading_mode=TradingMode.LIVE,
            currency="KRW",
            exchange="KRX",
            trading_hours_start="00:00",
            trading_hours_end="23:59",
            timezone="Asia/Seoul",
        )
        self.lookup, self.connect, self.approved = Hold(), Hold(), Hold()
        self.lookup_down = False
        self.tasks: list[asyncio.Future[Any]] = []
        service: Any = SimpleNamespace(get=self._account, get_broker=self._broker)
        ready = ready_registry(ACCT)
        self.treasury._runtime_readiness = ready
        self.treasury._gate_broker_type = "kis-domestic"
        self.treasury._gate_trading_mode = TradingMode.LIVE
        _subscribe_order_tracker(self.bus, self.tracker)
        trades: Any = SimpleNamespace(get_positions=_nothing, get_realized_pnl=_zero)
        RuleEngine(
            self.bus,
            account_id=ACCT,
            account_service=service,
            treasury=self.treasury,
            trade_service=trades,
            runtime_readiness=ready,
        ).start()
        self.gateway = APIGateway(
            account_service=service,
            eventbus=self.bus,
            rate_config=RateLimitConfig(max_requests=1000, window_seconds=60),
            order_tracker=self.tracker,
            runtime_readiness=ready,
            bot_gate=self.manager,
        )
        self.gateway.start()
        self.stops._is_in_session = lambda *a: True  # type: ignore[method-assign]
        self.bus.subscribe(OrderApprovedEvent, self._approved, priority=90)
        self.bus.subscribe(OrderModifyEvent, self._approved, priority=75)
        for kind in (
            OrderFailedEvent,
            OrderRejectedEvent,
            OrderCancelledEvent,
            OrderModifyRejectedEvent,
            OrderModifyExecutedEvent,
        ):
            self.bus.subscribe(kind, self._record)

    async def _account(self, account_id: str) -> Any:
        await self.lookup.pass_by()
        if self.lookup_down:
            raise RuntimeError("계좌 조회 실패")
        return self.account

    async def _broker(self, account_id: str) -> FakeBroker:
        await self.connect.pass_by()
        return self.broker

    async def _approved(self, event: object) -> None:
        await self.approved.pass_by()

    async def _cancel(self, event: OrderCancelEvent) -> None:
        self.cancel_seen.append(event.order_id)

    async def rested(self, strategy: type[Idle] = Idle) -> None:
        """한 번 돌고 쉬는 봇. 그 인스턴스는 체결 통보를 계속 받는다."""
        await self.running(strategy)
        await asyncio.wait_for(self.manager.stop_bot(BOT), QUICK)

    async def running(self, strategy: type[Idle] = Idle) -> None:
        await self.create(strategy)
        await self.treasury.allocate(BOT, 1_000_000.0)
        await self.start()

    async def stalled(self, strategy: type[Idle] = Idle) -> None:
        """열린 주문의 취소가 거절되어 삭제가 멈춘 봇."""
        await self.rested(strategy)
        await self.seed(ORDER)
        self.broker.accepts = False
        with pytest.raises(BotStateConflict):
            await self.delete()
        assert self.sup().state.stage is Stage.DELETE_STALLED
        self.broker.accepts = True
        self.broker.cancelled.clear()

    async def delete(self) -> None:
        await asyncio.wait_for(self.manager.delete_bot(BOT), QUICK)

    async def held_in_cancel(self, work: Awaitable[Any], stage: Stage) -> None:
        """그 일의 열린 주문의 취소를 붙들어 봇을 그 단계에 세운다."""
        self.broker.cancelling.close()
        self.spawn(work)
        await until(lambda: self.broker.cancelling.seen, WAIT)
        assert self.sup().state.stage is stage

    async def let_cancel_go(self) -> None:
        self.broker.cancelling.open()
        await self.drain()

    async def deleted(self) -> None:
        await self.delete()
        assert self.manager.get_bot(BOT) is None

    def spawn(self, work: Awaitable[Any]) -> None:
        self.tasks.append(asyncio.ensure_future(work))

    async def drain(self) -> None:
        await asyncio.wait_for(asyncio.gather(*self.tasks), QUICK)

    async def ask(self, bot_id: str = BOT, side: str = "sell", **kw: Any) -> None:
        price = 1_000.0 if side == "buy" else None
        values = {
            "order_type": "limit" if side == "buy" else "market",
            "price": price,
            **kw,
        }
        event = OrderRequestEvent(
            account_id=ACCT,
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            symbol="005930",
            side=side,
            quantity=1.0,
            reason="",
            **values,
        )
        await asyncio.wait_for(self.bus.publish(event), QUICK)

    async def ask_stop(self, bot_id: str = BOT, **kw: Any) -> None:
        stop = {"order_type": "stop_limit", "stop_price": 90.0, "price": 85.0}
        await self.ask(bot_id, **{**stop, **kw})

    async def ask_modify(self, bot_id: str = BOT) -> None:
        event = OrderModifyEvent(
            account_id=ACCT,
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            order_id=ORDER,
            quantity=0.0,
            price=9_000.0,
            reason="",
        )
        await asyncio.wait_for(self.bus.publish(event), QUICK)

    async def ask_cancel(self, bot_id: str = BOT) -> None:
        event = OrderCancelEvent(
            account_id=ACCT,
            bot_id=bot_id,
            strategy_id=f"s-{bot_id}",
            order_id=ORDER,
            reason="",
        )
        await asyncio.wait_for(self.bus.publish(event), QUICK)

    async def suspend(self) -> None:
        """계좌를 정지하고 봇들의 처리와 계좌의 정리까지 기다린다."""
        self.account.status = AccountStatus.SUSPENDED
        event = AccountSuspendedEvent(account_id=ACCT, reason="t", suspended_by="t")
        await asyncio.wait_for(self.bus.publish(event), QUICK)
        manager = self.manager
        await until(
            lambda: not manager._settling and manager._suspension_cleanups == {}, WAIT
        )

    async def tick(self) -> None:
        await asyncio.wait_for(
            self.stops.on_price_update("005930", 80.0, account_id=ACCT), QUICK
        )

    async def assert_nothing_left(self, bot_id: str = BOT) -> None:
        """그 봇의 스탑이 0이고, 시세가 조건에 닿은 뒤에도 증권사의 호출이 0이다."""
        assert self.stops.get_orders_for_bot(bot_id) == []
        await self.tick()
        assert self.broker.placed == []

    def refused(self, bot_id: str = BOT) -> OrderFailedEvent:
        """거부의 끝: 실패 이벤트 하나와 알림 하나."""
        (failed,) = self.of(OrderFailedEvent)
        assert failed.error_code == failed.error_message == REFUSED
        assert (failed.bot_id, failed.account_id) == (bot_id, ACCT)
        assert len(self.notes(TITLE)) == 1
        return failed

    async def close(self) -> None:
        broker = self.broker.cancelling
        for hold in (self.lookup, self.connect, self.approved, broker):
            hold.open()
        try:
            if self.tasks:
                await asyncio.wait(self.tasks, timeout=QUICK)
        finally:
            self.gateway.stop()
            await super().close()


async def _nothing(*_a: Any, **_k: Any) -> list[Any]:
    return []


async def _zero(*_a: Any, **_k: Any) -> float:
    return 0.0


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[GateRig]:
    db = Database(str(tmp_path / "gate.db"))
    await db.connect()
    made = GateRig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


# ── 표의 칸 ──


async def _stand(rig: GateRig, standing: Standing) -> None:
    """봇을 그 처지에 두고 열린 주문 하나를 추적기에 둔다."""
    if standing is Standing.DELETING:
        await rig.stalled()
        return
    await rig.rested()
    if standing is Standing.ABSENT:
        await rig.deleted()
    await rig.seed(ORDER)


ASK: dict[Departure, Callable[[GateRig], Awaitable[None]]] = {
    Departure.SUBMIT: GateRig.ask,
    Departure.MODIFY: GateRig.ask_modify,
    Departure.CANCEL: GateRig.ask_cancel,
}
REFUSABLE = {
    "submit": GateRig.ask,
    "stop_limit": GateRig.ask_stop,
    "modify": GateRig.ask_modify,
}


def _went(rig: GateRig) -> dict[Departure, int]:
    return {
        Departure.SUBMIT: len(rig.broker.placed),
        Departure.REGISTER_STOP: len(rig.stops.get_orders_for_bot(BOT)),
        Departure.MODIFY: len(rig.broker.modified),
        Departure.CANCEL: len(rig.broker.cancelled),
    }


EXPECTED = {
    (what, standing): what is Departure.CANCEL or standing is Standing.LISTED
    for what in Departure
    for standing in Standing
}


def test_the_table_has_every_pair_and_the_agreed_answers() -> None:
    assert len(EXPECTED) == 12
    assert {k: v is Answer.SEND for k, v in DEPARTURES.items()} == EXPECTED


@pytest.mark.parametrize("standing", list(Standing))
@pytest.mark.parametrize("what", list(ASK))
async def test_each_cell_through_the_gateway(
    rig: GateRig, what: Departure, standing: Standing
) -> None:
    await _stand(rig, standing)
    goes = EXPECTED[(what, standing)]
    await ASK[what](rig)
    assert _went(rig) == {d: int(d is what and goes) for d in Departure}
    refused = rig.of(OrderFailedEvent), rig.of(OrderModifyRejectedEvent)
    if goes:
        assert refused == ([], [])
        assert rig.notes(TITLE) == []
    elif what is Departure.MODIFY:
        (event,) = refused[1]
        assert event.reason == REFUSED and refused[0] == []
        assert rig.notes(TITLE) == []
    else:
        rig.refused()
        assert refused[1] == []


@pytest.mark.parametrize("what", REFUSABLE)
async def test_a_running_delete_lets_nothing_out(rig: GateRig, what: str) -> None:
    await rig.rested()
    await rig.seed(ORDER)
    await rig.held_in_cancel(rig.delete(), Stage.DELETING)
    assert rig.manager.is_bot_deleting(BOT)
    await REFUSABLE[what](rig)
    assert rig.sup().state.stage is Stage.DELETING
    assert (rig.broker.placed, rig.broker.modified) == ([], [])
    assert rig.stops.get_orders_for_bot(BOT) == []
    if what == "modify":
        (event,) = rig.of(OrderModifyRejectedEvent)
        assert event.reason == REFUSED
    else:
        rig.refused()
    await rig.let_cancel_go()
    assert rig.manager.get_bot(BOT) is None
    await rig.assert_nothing_left()


@pytest.mark.parametrize("stage", [Stage.STOPPING, Stage.RESTART_WAIT])
async def test_a_stopping_or_waiting_bot_is_not_refused(
    rig: GateRig, stage: Stage
) -> None:
    if stage is Stage.STOPPING:
        await rig.running()
        await rig.seed(ORDER)
        await rig.held_in_cancel(rig.manager.stop_bot(BOT), stage)
    else:
        await rig.create(Failing)
        await asyncio.wait_for(rig.manager.start_bot(BOT), QUICK)
        await until(lambda: rig.sup().state.stage is stage, WAIT)
        await rig.seed(ORDER)
    await rig.ask()
    await rig.ask_stop()
    await rig.ask_modify()
    assert rig.sup().state.stage is stage
    assert [p["order_type"] for p in rig.broker.placed] == ["market", "stop_limit"]
    assert rig.stops.get_orders_for_bot(BOT) == []
    assert rig.broker.modified == [f"bk-{ORDER}"]
    assert rig.of(OrderFailedEvent) == [] and rig.of(OrderModifyRejectedEvent) == []
    await rig.let_cancel_go()


@pytest.mark.parametrize("standing", list(Standing))
async def test_a_stop_limit_follows_the_same_row(
    rig: GateRig, standing: Standing
) -> None:
    await _stand(rig, standing)
    await rig.ask_stop()
    if standing is Standing.LISTED:
        [placed] = rig.broker.placed
        assert (placed["order_type"], placed["stop_price"]) == ("stop_limit", 90.0)
        return
    await rig.assert_nothing_left()
    assert rig.refused().order_type == "stop_limit"


@pytest.mark.parametrize("broken", [False, True], ids=["refused", "broken"])
@pytest.mark.parametrize("what", REFUSABLE)
async def test_a_refusal_is_a_warning_and_a_failure_is_an_error(
    rig: GateRig, what: str, broken: bool, caplog: pytest.LogCaptureFixture
) -> None:
    await _stand(rig, Standing.LISTED if broken else Standing.DELETING)
    if broken:
        rig.gateway._bot_gate = BrokenGate()
    caplog.clear()
    await REFUSABLE[what](rig)
    levels = [r.levelno for r in caplog.records if r.name == "ante.gateway.gateway"]
    assert levels == [logging.ERROR if broken else logging.WARNING]


@pytest.mark.parametrize("standing", list(Standing))
async def test_direct_submit_raises_without_an_event(
    rig: GateRig, standing: Standing
) -> None:
    await _stand(rig, standing)
    call = rig.gateway.submit_order(BOT, "005930", "sell", 1.0, account_id=ACCT)
    if standing is Standing.LISTED:
        assert await call == "bk-1"
        return
    with pytest.raises(APIError) as caught:
        await call
    assert caught.value.error_code == REFUSED
    assert rig.broker.placed == []
    assert rig.of(OrderFailedEvent) == [] and rig.notes(TITLE) == []


# ── 손실 통제의 전용 칸 ──


async def test_a_late_stop_of_a_deleted_bot_is_not_submitted(rig: GateRig) -> None:
    await rig.rested(StopOnFill)
    rig.lookup.close()
    rig.spawn(rig.bus.publish(fill()))
    await until(lambda: rig.lookup.seen, WAIT)
    await rig.deleted()
    rig.lookup.open()
    await rig.drain()
    await rig.assert_nothing_left()
    assert rig.refused().order_type == "stop_limit"


async def test_a_stop_waiting_for_its_submit_is_not_submitted(
    rig: GateRig,
) -> None:
    await rig.rested(StopOnFill)
    rig.approved.close()
    rig.spawn(rig.bus.publish(fill()))
    await until(lambda: rig.approved.seen, WAIT)
    rig.lookup.close()
    rig.approved.open()
    await until(lambda: rig.lookup.seen, WAIT)
    await rig.deleted()
    rig.lookup.open()
    await rig.drain()
    await rig.assert_nothing_left()
    assert rig.refused().order_type == "stop_limit"


async def test_a_requested_sell_of_a_deleted_bot_is_not_submitted(
    rig: GateRig,
) -> None:
    await rig.rested(SellOnFill)
    rig.lookup.close()
    rig.spawn(rig.bus.publish(fill()))
    await until(lambda: rig.lookup.seen, WAIT)
    await rig.deleted()
    rig.lookup.open()
    await rig.drain()
    await rig.assert_nothing_left()
    assert rig.refused().side == "sell"
    assert await rig.tracker.get_open_orders(ACCT) == []


async def test_a_triggered_stop_of_a_deleted_bot_is_not_submitted(
    rig: GateRig,
) -> None:
    """시스템에 등록하는 자리가 없는 지금은 관리자에 직접 넣는다(#3867)."""
    await rig.rested()
    await rig.register_stop()
    rig.lookup.close()
    rig.spawn(rig.tick())
    await until(lambda: rig.lookup.seen, WAIT)
    await rig.deleted()
    rig.lookup.open()
    await rig.drain()
    await rig.assert_nothing_left()
    assert rig.refused().order_type == "market"


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_an_approved_order_of_a_deleted_bot_is_not_submitted(
    rig: GateRig, side: str
) -> None:
    await rig.rested()
    rig.connect.close()
    rig.spawn(rig.ask(side=side))
    await until(lambda: rig.connect.seen, WAIT)
    assert len(rig.treasury.get_reservations(BOT)) == int(side == "buy")
    await rig.deleted()
    rig.connect.open()
    await rig.drain()
    await rig.assert_nothing_left()
    assert rig.refused().side == side
    assert rig.treasury.get_reservations(BOT) == {}


async def test_an_approved_buy_of_a_stalled_delete_frees_its_reservation(
    rig: GateRig,
) -> None:
    await rig.stalled()
    before = rig.treasury.get_available(BOT)
    await rig.ask(side="buy")
    await rig.assert_nothing_left()
    rig.refused()
    assert len(rig.of(OrderRejectedEvent)) == 0
    assert rig.treasury.get_reservations(BOT) == {}
    assert rig.treasury.get_available(BOT) == pytest.approx(before)


async def test_a_waiting_modify_of_a_deleted_bot_is_not_sent(rig: GateRig) -> None:
    await rig.rested()
    await rig.seed(ORDER)
    rig.approved.close()
    rig.spawn(rig.ask_modify())
    await until(lambda: rig.approved.seen, WAIT)
    rig.lookup.close()
    rig.approved.open()
    await until(lambda: rig.lookup.seen, WAIT)
    await rig.deleted()
    rig.lookup.open()
    await rig.drain()
    assert rig.broker.modified == []
    (event,) = rig.of(OrderModifyRejectedEvent)
    assert event.reason == REFUSED


async def test_orders_of_a_stalled_delete_stay_inside(rig: GateRig) -> None:
    await rig.stalled()
    await rig.ask()
    await rig.ask_stop()
    await rig.assert_nothing_left()
    failed = rig.of(OrderFailedEvent)
    assert [e.error_code for e in failed] == [REFUSED, REFUSED]
    assert len(rig.notes(TITLE)) == 2


async def test_orders_of_an_unknown_bot_stay_inside(rig: GateRig) -> None:
    await rig.rested()
    await rig.ask(GHOST)
    await rig.ask_stop(GHOST)
    await rig.assert_nothing_left(GHOST)
    failed = rig.of(OrderFailedEvent)
    assert [e.error_code for e in failed] == [REFUSED, REFUSED]


async def test_another_bot_is_not_refused(rig: GateRig) -> None:
    await rig.stalled()
    await rig.create(bot_id=OTHER)
    await rig.ask(OTHER)
    assert len(rig.broker.placed) == 1
    assert rig.of(OrderFailedEvent) == []


# ── 관문에 묻는 일이 예외를 내는 칸 ──


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_broken_question_fails_the_submit(rig: GateRig, side: str) -> None:
    await rig.rested()
    rig.gateway._bot_gate = BrokenGate()
    await rig.ask(side=side)
    await rig.assert_nothing_left()
    (failed,) = rig.of(OrderFailedEvent)
    assert "가짜 결함" in failed.error_message
    assert rig.treasury.get_reservations(BOT) == {}


async def test_a_broken_question_fails_the_stop_limit(rig: GateRig) -> None:
    await rig.rested()
    rig.gateway._bot_gate = BrokenGate()
    await rig.ask_stop()
    await rig.assert_nothing_left()
    (failed,) = rig.of(OrderFailedEvent)
    assert "가짜 결함" in failed.error_message


async def test_a_broken_question_rejects_the_modify(rig: GateRig) -> None:
    await rig.rested()
    await rig.seed(ORDER)
    rig.gateway._bot_gate = BrokenGate()
    await rig.ask_modify()
    assert rig.broker.modified == []
    (event,) = rig.of(OrderModifyRejectedEvent)
    assert "가짜 결함" in event.reason


# ── 알림 ──


@pytest.mark.parametrize("state", ["stalled", "deleted"])
@pytest.mark.parametrize("kind", ["buy", "sell", "stop"])
async def test_the_notice_names_the_order_and_the_remaining_position(
    rig: GateRig, state: str, kind: str
) -> None:
    if state == "stalled":
        await rig.stalled()
    else:
        await rig.rested()
    if kind == "stop":
        work = rig.ask_stop()
    else:
        work = rig.ask(side=kind)
    if state == "deleted":
        rig.approved.close()
        rig.spawn(work)
        await until(lambda: rig.approved.seen, WAIT)
        await rig.deleted()
        rig.approved.open()
        await rig.drain()
    else:
        await work
    rig.refused()
    (note,) = rig.notes(TITLE)
    assert (note.level, note.category) == ("warning", "trade")
    lines = note.message.splitlines()
    side = "매수" if kind == "buy" else "매도"
    assert lines[0] == f"봇 `{BOT}`"
    assert lines[1] == f"{side} `005930` 1주"
    assert lines[2:] == ([] if kind == "buy" else [POSITION_LINE])


# ── 취소는 나간다 ──


async def test_the_cancel_of_the_delete_goes_out(rig: GateRig) -> None:
    await rig.rested()
    await rig.seed(ORDER)
    await rig.deleted()
    assert rig.broker.cancelled == [f"bk-{ORDER}"]
    assert await rig.tracker.get_open_orders(ACCT) == []


@pytest.mark.parametrize("standing", [Standing.DELETING, Standing.ABSENT])
async def test_the_cancel_of_the_account_sweep_goes_out(
    rig: GateRig, standing: Standing
) -> None:
    await _stand(rig, standing)
    await rig.suspend()
    assert rig.broker.cancelled == [f"bk-{ORDER}"]
    assert await rig.tracker.get_open_orders(ACCT) == []
    assert len(rig.notes(SWEEP_TITLE)) == 1


# ── 정지된 계좌의 스톱지정가 ──


@pytest.mark.parametrize("running", [False, True], ids=["resting", "running"])
async def test_a_suspended_account_keeps_no_stop(rig: GateRig, running: bool) -> None:
    """걸려 있던 것은 취소하고, 늦은 후속은 계좌의 정지로 거부한다."""
    if running:
        await rig.running(StopOnFill)
    else:
        await rig.rested(StopOnFill)
    await rig.ask_stop()
    assert len(await rig.tracker.get_open_orders(ACCT)) == 1
    rig.approved.close()
    rig.spawn(rig.bus.publish(fill()))
    await until(lambda: rig.approved.seen, WAIT)
    await rig.suspend()
    rig.approved.open()
    await rig.drain()
    assert (len(rig.broker.placed), rig.broker.cancelled) == (1, ["bk-1"])
    assert await rig.tracker.get_open_orders(ACCT) == []
    (failed,) = rig.of(OrderFailedEvent)
    assert failed.error_code == failed.error_message == "account_suspended"
    assert len(rig.notes(ACCOUNT_TITLE)) == 1
    assert rig.notes(TITLE) == []


async def test_a_plain_stop_never_reaches_the_gateway(rig: GateRig) -> None:
    """일반 스탑은 규칙 엔진이 거부해 등록도 관문의 거부도 없다."""
    await rig.rested()
    await rig.ask_stop(order_type="stop", price=None)
    (rejected,) = rig.of(OrderRejectedEvent)
    assert rejected.reason.startswith("Order type not accepted by this account: 'stop'")
    assert rig.of(OrderFailedEvent) == []
    await rig.assert_nothing_left()


async def test_an_unreadable_account_refuses_the_stop(rig: GateRig) -> None:
    await rig.rested()
    rig.approved.close()
    rig.spawn(rig.ask_stop())
    await until(lambda: rig.approved.seen, WAIT)
    rig.lookup_down = True
    rig.approved.open()
    await rig.drain()
    assert rig.broker.placed == []
    (failed,) = rig.of(OrderFailedEvent)
    assert failed.error_code == "account_status_unavailable"
    assert len(rig.notes(ACCOUNT_TITLE)) == 1
