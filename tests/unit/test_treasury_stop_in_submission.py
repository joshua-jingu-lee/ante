"""정지의 예약 회수는 제출 중인 매수의 예약을 남긴다 (#3816).

실제 관리자, 규칙 엔진, 자금 관리, 게이트웨이(가상은 가상 실행기), 추적기와 SQLite DB
위에서 보고 증권사와 계좌 조회만 가짜다. 예약이 남는 칸의 주문은 봇의 실행 밖의 태스크가
낸다(체결의 후속, 외부 시그널). 붙든 자리는 틀의 닫기가 실패 때도 놓는다.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from ante.bot.lifecycle import STOP_PLAN, Reason, Stage, StopStep
from ante.broker.exceptions import APIError
from ante.core import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    BotStopEvent,
    OrderFailedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
    OrderValidatedEvent,
)
from ante.main import _shutdown
from ante.rule.engine import RuleEngine
from ante.strategy import Signal
from ante.trade import PositionHistory, TradeRecorder
from ante.treasury import Treasury
from tests.unit._async_test_utils import until
from tests.unit._bot_supervisor_fakes import stop_all_waiting
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    ALLOCATED,
    LIVE,
    SYMBOL,
    VIRTUAL,
    Stack,
    within,
)
from tests.unit.test_bot_delete_pending_submit import (
    BUDGET,
    BuyOnFill,
    FailingBuy,
    Relay,
    StepBuy,
    SubmitRig,
    _external,
    _signal,
)
from tests.unit.test_bot_delete_refund_stall import BALANCE
from tests.unit.test_bot_entries_supervised import ZERO
from tests.unit.test_bot_gateway_refusal import QUICK, WAIT, Hold
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    OTHER,
    Calls,
    Idle,
    _prepared,
    fill,
)
from tests.unit.test_virtual_fill_overlap import suspend

SPENT = 100.0
"틀의 체결 하나(``fill``)가 정산하는 금액."
FREE = BUDGET - SPENT
RESERVED = 1_000.0 * 1.00015
VIRTUAL_PRICE = 50_000.0
VIRTUAL_COST = VIRTUAL_PRICE * 1.00015


class BuyOnSignal(Relay):
    """외부 시그널에 매수로 답한다."""

    async def on_data(self, data: dict[str, Any]) -> list[Signal]:
        return [_signal("buy")]


class BuyAtMarket(Idle):
    """체결에 시장가 매수로 답한다."""

    async def on_fill(self, _fill: Any) -> list[Signal]:
        return [Signal(symbol="005930", side="buy", quantity=1.0)]


class FailsWhenTold(BuyOnFill):
    """알릴 때까지 쉬다가 스텝이 실패한다."""

    told = asyncio.Event()

    async def on_step(self, context: Any) -> list[Signal]:
        await self.told.wait()
        raise RuntimeError("boom")


class SlowStore:
    """예약이 걸린 뒤의 첫 트랜잭션을 여는 자리를 붙든다(쓰기 잠금의 대기와 같다)."""

    def __init__(self, treasury: Treasury, hold: Hold) -> None:
        self._db, self._treasury, self._hold = treasury._db, treasury, hold
        self._used = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        if not self._used and self._treasury.get_reservations(BOT):
            self._used = True
            await self._hold.pass_by()
        async with self._db.transaction():
            yield


class DownStore:
    """트랜잭션을 열면 저장소 오류를 낸다."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)

    def transaction(self) -> Any:
        raise RuntimeError("저장소 오류")


class StopRig(SubmitRig):
    """제출의 틀에 붙들 자리의 이름과 회수의 기록과 예산의 단언을 더한다."""

    async def setup(self, **kwargs: Any) -> None:
        await super().setup(**kwargs)
        self.reclaimed: list[str] = []
        reclaim = self.treasury.reclaim_bot_reservations

        async def seen(bot_id: str) -> None:
            await reclaim(bot_id)
            self.reclaimed.append(bot_id)

        self.treasury.reclaim_bot_reservations = seen  # type: ignore[method-assign]

    def hold_at(self, place: str) -> Hold:
        """예약의 저장부터 추적 기록의 저장까지의 자리 가운데 하나를 막는다."""
        named = {
            "approved": self.approved,
            "connecting": self.connect,
            "response": self.broker.placing,
        }
        hold = named.get(place) or Hold()
        self.holds.append(hold)
        hold.close()
        if place == "reserving":
            self.treasury._db = SlowStore(self.treasury, hold)  # type: ignore[assignment]
        elif place == "recording":
            record = self.tracker.open_submitted

            async def slow(event: OrderSubmittedEvent) -> None:
                await hold.pass_by()
                await record(event)

            self.tracker.open_submitted = slow  # type: ignore[method-assign]
        return hold

    async def buying(self, place: str = "response", by: Any = None) -> str:
        """체결의 후속(이나 ``by``)이 낸 매수를 그 자리에 세운다. 주문의 ID를 준다."""
        hold = self.hold_at(place)
        self.spawn(self.bus.publish(by or fill()))
        await until(lambda: hold.seen, seconds=WAIT)
        (order_id,) = self.treasury.get_reservations(BOT)
        assert await self.left() == []
        await self.settled({order_id: RESERVED}, saved=place != "reserving")
        return order_id

    async def let_go(self) -> None:
        for hold in self.holds:
            hold.open()
        await self.drain()
        self.tasks.clear()

    async def settled(
        self, reservations: dict[str, float], *, saved: bool = True
    ) -> None:
        """메모리와 DB의 예약이 그것뿐이고 가용이 그만큼만 작다."""
        held = sum(reservations.values())
        assert self.treasury.get_reservations(BOT) == pytest.approx(reservations)
        budget = self.treasury.get_budget(BOT)
        assert budget is not None
        assert budget.available == pytest.approx(FREE - held)
        assert budget.reserved == pytest.approx(held)
        rows = await self.db.fetch_all(
            "SELECT order_id, remaining FROM treasury_reservations WHERE bot_id = ?",
            (BOT,),
        )
        assert {r["order_id"]: r["remaining"] for r in rows} == pytest.approx(
            reservations if saved else {}
        )

    async def released(self) -> list[tuple[float, str]]:
        rows = await self.db.fetch_all(
            "SELECT amount, description FROM treasury_transactions "
            "WHERE transaction_type = 'bot_stopped_release' ORDER BY id"
        )
        return [(row["amount"], row["description"]) for row in rows]

    async def stop(self) -> None:
        await asyncio.wait_for(self.manager.stop_bot(BOT), QUICK)

    async def idle(self) -> None:
        await until(lambda: self.sup().state.stage is Stage.IDLE, seconds=WAIT)


@pytest.fixture(autouse=True)
def _reset() -> None:
    Calls.starts = Calls.stops = Calls.steps = 0
    FailsWhenTold.told = asyncio.Event()


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[StopRig]:
    db = Database(str(tmp_path / "stop.db"))
    await db.connect()
    made = StopRig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


# ── 자리마다: 명령의 정지, 실전 ──

PLACES = ["reserving", "approved", "connecting", "response", "recording"]


@pytest.mark.parametrize("place", PLACES)
async def test_a_stop_keeps_the_reservation_of_a_buy_in_submission(
    rig: StopRig, place: str
) -> None:
    """게이트웨이에서 기다리던 매수는 정지 뒤에 나가지 않고 실패가 푼다(#2998)."""
    await rig.running(BuyOnFill)
    order_id = await rig.buying(place)
    assert rig.pending() == ([order_id] if place in {"response", "recording"} else [])
    await rig.stop()
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED}, saved=place != "reserving")
    assert await rig.released() == []
    await rig.let_go()
    if place == "connecting":
        assert (await rig.left(), rig.broker.placed) == ([], [])
        await rig.settled({})
        return
    assert await rig.left() == [order_id]
    await rig.settled({order_id: RESERVED})


async def test_a_market_buy_in_submission_is_kept(rig: StopRig) -> None:
    async def quote(_symbol: str) -> float:
        return 1_000.0

    rig.treasury.set_order_reserve_price_resolver(quote)
    (rules,) = (
        owner
        for _, handler in rig.bus.get_handlers(OrderRequestEvent)
        if isinstance(owner := getattr(handler, "__self__", None), RuleEngine)
    )
    rules.set_market_price_resolver(quote)
    await rig.running(BuyAtMarket)
    order_id = await rig.buying()
    assert rig.broker.placed[0]["order_type"] == "market"
    await rig.stop()
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    assert await rig.left() == [order_id]
    await rig.settled({order_id: RESERVED})


async def test_the_answer_of_the_stop_does_not_count_the_buy(rig: StopRig) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    reply = await rig.send("bot.stop", bot_id=BOT)
    assert reply["status"] == "ok"
    assert reply["result"]["cleanup"] == ZERO
    await rig.settled({order_id: RESERVED})


async def test_the_stop_cancels_the_open_order_and_not_the_buy_in_submission(
    rig: StopRig,
) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    await rig.seed("open")
    reply = await rig.send("bot.stop", bot_id=BOT)
    assert reply["result"]["cleanup"] == {**ZERO, "cancelled": 1}
    assert rig.cancel_seen == ["open"]
    assert rig.broker.cancelled == ["bk-open"]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    assert await rig.left() == [order_id]


async def test_a_buy_of_an_external_signal_is_kept(rig: StopRig) -> None:
    await rig.running(BuyOnSignal)
    await rig.treasury.reserve_for_order(BOT, "closed", 3_000.0)
    await rig.in_flight(rig.bus.publish(_external()))
    (order_id,) = rig.pending()
    await rig.stop()
    assert rig.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
    assert rig.treasury.get_available(BOT) == pytest.approx(BUDGET - RESERVED)
    assert await rig.released() == [(3_000.0, "1건 예약 해제, 1건 유지(열린 주문)")]


async def test_the_order_that_opens_while_the_tracker_is_read_is_kept(
    rig: StopRig,
) -> None:
    """추적기의 답이 오기 전에 접수와 기록이 끝나도 남긴다.

    붙드는 것은 정지의 조회다. 접수 뒤의 확인도 같은 조회를 하지만 붙들지 않는다."""
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    read = rig.tracker.get
    reading = Hold()
    rig.holds.append(reading)
    reading.close()

    async def slow(asked: str) -> Any:
        found = await read(asked)
        if not stopping.done():
            await reading.pass_by()
        return found

    rig.tracker.get = slow  # type: ignore[method-assign]
    stopping = asyncio.ensure_future(rig.stop())
    try:
        await until(lambda: reading.seen or stopping.done(), seconds=WAIT)
        rig.broker.placing.open()
        await rig.drain()
        assert await rig.left() == [order_id]
    finally:
        reading.open()
        await asyncio.wait_for(stopping, QUICK)
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})


# ── 끝마다 ──


@pytest.mark.parametrize("stopped", [True, False], ids=["stopped", "running"])
@pytest.mark.parametrize(
    "error",
    [APIError("거절", error_code="refused"), RuntimeError("결함")],
    ids=["refused", "error"],
)
async def test_only_a_clear_refusal_frees_the_reservation(
    rig: StopRig, error: Exception, stopped: bool
) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    rig.broker.fails = error
    if stopped:
        await rig.stop()
        await rig.settled({order_id: RESERVED})
    await rig.let_go()
    assert [e.order_id for e in rig.of(OrderFailedEvent)] == [order_id]
    await rig.settled({} if isinstance(error, APIError) else {order_id: RESERVED})


async def _untracked(rig: StopRig) -> str:
    """정지가 지난 뒤 접수됐지만 추적 기록의 저장이 실패한 매수."""
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    record = rig.tracker.open_submitted

    async def broken(event: OrderSubmittedEvent) -> None:
        raise RuntimeError("저장 실패")

    rig.tracker.open_submitted = broken  # type: ignore[method-assign]
    await rig.stop()
    await rig.let_go()
    rig.tracker.open_submitted = record  # type: ignore[method-assign]
    return order_id


async def _cut_before_the_submit(rig: StopRig) -> str:
    """정지가 지난 뒤 제출 앞에서 끊긴 매수."""
    await rig.running(BuyOnFill)
    order_id = await rig.buying("connecting")
    await rig.stop()
    (task,) = rig.manager._bots[BOT]._fill_line._works.values()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, QUICK)
    rig.tasks.clear()
    await rig.let_go()
    assert rig.broker.placed == []
    return order_id


async def _unreleased(rig: StopRig) -> str:
    """정지가 지난 뒤 거절됐지만 예약의 해제의 저장이 실패한 매수."""
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    rig.broker.fails = APIError("거절", error_code="refused")
    await rig.stop()
    db = rig.treasury._db
    rig.treasury._db = DownStore(db)  # type: ignore[assignment]
    await rig.let_go()
    rig.treasury._db = db
    assert [e.order_id for e in rig.of(OrderFailedEvent)] == [order_id]
    rig.broker.fails = None
    return order_id


LEFT_BEHIND = [_untracked, _unreleased]


async def test_a_buy_cut_before_the_submit_is_freed_at_once(rig: StopRig) -> None:
    """정지가 지난 뒤에 끊겨도 실패의 끝이 예약을 푼다."""
    order_id = await _cut_before_the_submit(rig)
    [failed] = rig.of(OrderFailedEvent)
    assert (failed.order_id, failed.error_code) == (order_id, "")
    assert await rig.left() == []
    await rig.settled({})
    assert await rig.released() == []


@pytest.mark.parametrize("left", LEFT_BEHIND)
@pytest.mark.parametrize("freed_by", ["stop", "shutdown", "delete"])
async def test_a_reservation_left_behind_is_freed_later(
    rig: StopRig, left: Callable[[StopRig], Awaitable[str]], freed_by: str
) -> None:
    """접수됐는데 추적 기록이 없는 매수는 그 주문을 끝낸 뒤의 정지가 푼다(#3945)."""
    order_id = await left(rig)
    assert await rig.left() == []
    await rig.settled({order_id: RESERVED})
    if freed_by == "delete":
        await rig.delete()
        await rig.assert_deleted()
        return
    await rig.start()
    if left is _untracked:
        await rig.stop()
        await rig.settled({order_id: RESERVED})
        await rig.tracker.submissions.end([order_id], "2026-12-29T01:00:00")
        await rig.start()
    if freed_by == "stop":
        await rig.stop()
    else:
        await stop_all_waiting(rig.manager, rig.clock)
    await rig.settled({})
    assert await rig.released() == [
        (pytest.approx(RESERVED), "1건 예약 해제, 0건 유지(열린 주문)")
    ]


async def test_a_stop_during_the_submit_is_not_a_turn_to_free(rig: StopRig) -> None:
    """제출의 처리가 끝나기 앞에 지나간 정지는 풀 차례로 치지 않는다(#3945).

    그 뒤 추적 기록을 만들지 못한 매수는 끝낸 뒤의 만료의 회수에도 남고, 다시 실행한
    뒤의 정지가 푼다."""
    order_id = await _untracked(rig)
    await rig.tracker.submissions.end([order_id], "2026-12-29T01:00:00")
    await rig.treasury._release_expired_reservations()
    await rig.settled({order_id: RESERVED})
    await rig.start()
    await rig.stop()
    await rig.settled({})


@pytest.mark.parametrize("freed_by", ["stop", "shutdown", "delete"])
async def test_freeing_does_not_ask_the_broker_about_an_untracked_order(
    rig: StopRig, freed_by: str
) -> None:
    """삭제는 묻지 않고 푼다. 그 금액이 다시 쓸 수 있는 돈으로 보인다."""
    order_id = await _untracked(rig)
    await rig.settled({order_id: RESERVED})
    if freed_by == "delete":
        await rig.delete()
        assert rig.treasury.unallocated == pytest.approx(BALANCE - SPENT)
    else:
        await rig.start()
        if freed_by == "stop":
            await rig.stop()
        else:
            await stop_all_waiting(rig.manager, rig.clock)
        assert rig.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
        assert rig.treasury.get_available(BOT) == pytest.approx(FREE - RESERVED)
    assert len(rig.broker.placed) == 1
    assert rig.broker.cancelled == []


@pytest.mark.parametrize("left", LEFT_BEHIND)
async def test_an_expiry_a_resting_stop_and_a_new_boot_do_not_free_it(
    rig: StopRig, left: Callable[[StopRig], Awaitable[str]]
) -> None:
    order_id = await left(rig)
    await rig.treasury._release_expired_reservations()
    await rig.settled({order_id: RESERVED})
    await rig.stop()
    await rig.settled({order_id: RESERVED})
    await TradeRecorder(rig.db, PositionHistory(rig.db)).initialize()
    again = Treasury(rig.db, EventBus(), account_id=ACCT, order_tracker=rig.tracker)
    await again.initialize()
    assert again.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
    assert again.get_available(BOT) == pytest.approx(FREE - RESERVED)


@pytest.mark.parametrize("place", ["connecting", "response"])
async def test_a_buy_of_the_run_ended_by_the_stop_is_freed(
    rig: StopRig, place: str
) -> None:
    """봇의 실행이 낸 매수는 정지가 끊는다. 증권사에 나갔으면 예약이 남는다(#3945)."""
    await rig.create(StepBuy)
    await rig.treasury.allocate(BOT, BUDGET)
    hold = rig.hold_at(place)
    await rig.start()
    await until(lambda: hold.seen, seconds=WAIT)
    assert len(rig.treasury.get_reservations(BOT)) == 1
    await rig.stop()
    assert len(rig.of(OrderFailedEvent)) == 1
    assert rig.reclaimed == [BOT]
    held = RESERVED if place == "response" else 0.0
    assert sum(rig.treasury.get_reservations(BOT).values()) == pytest.approx(held)
    assert rig.treasury.get_available(BOT) == pytest.approx(BUDGET - held)


@pytest.mark.parametrize("answer", ["accepted", "refused"])
async def test_a_submit_that_ends_after_the_shutdown_is_restored_by_the_boot(
    tmp_path: Path, answer: str
) -> None:
    """서버의 종료가 DB를 닫은 뒤에 끝난 제출의 예약은 다음 기동에 남아 있다."""
    path = tmp_path / "ledger.db"
    first = await Stack(path, LIVE).open(fund=True)
    after: Stack | None = None
    placing = Hold()
    placing.close()
    place = first.broker.place_order

    async def slow(**kw: Any) -> str:
        await placing.pass_by()
        if answer == "refused":
            raise RuntimeError("거절")
        return await place(**kw)

    first.broker.place_order = slow  # type: ignore[method-assign]
    order = OrderRequestEvent(
        bot_id=BOT,
        account_id=ACCOUNT,
        strategy_id="s1",
        symbol=SYMBOL,
        side="buy",
        quantity=1.0,
        order_type="limit",
        price=VIRTUAL_PRICE,
        reason="test",
        exchange="KRX",
    )
    try:
        await first.manage()
        buying = asyncio.ensure_future(first.bus.publish(order))
        try:
            await until(lambda: placing.seen, seconds=WAIT)
            await within(_shutdown(first.services()))
            assert not buying.done()
            assert first.db._writer is None
        finally:
            placing.open()
            await within(buying)
        after = await Stack(path, LIVE).open()
        kept = after.treasury.get_reservations(BOT)
        assert list(kept.values()) == pytest.approx([VIRTUAL_COST])
        assert after.treasury.get_available(BOT) == pytest.approx(
            ALLOCATED - VIRTUAL_COST
        )
        assert await after.tracker.get_open_orders(ACCOUNT) == []
        manager = await after.manage()
        await within(manager.stop_bot(BOT))
        assert after.treasury.get_reservations(BOT) == kept
        await after.tracker.submissions.end([*kept], "2026-12-29T01:00:00")
        await after.treasury._release_expired_reservations()
        assert after.treasury.get_reservations(BOT) == kept
        after.tracker.submissions.clear([*kept])
        await after.treasury._release_expired_reservations()
        assert after.treasury.get_reservations(BOT) == {}
        assert after.treasury.get_available(BOT) == pytest.approx(ALLOCATED)
    finally:
        for stack in (after, first):
            if stack is None:
                continue
            try:
                if stack.manager is not None and stack.db._writer is not None:
                    await within(stack.manager.stop_all())
            finally:
                await stack.close()


# ── 길마다: 응답 대기, 실전 ──


async def _by_approval(rig: StopRig) -> None:
    await rig.exec("bot_stop", bot_id=BOT)


async def _by_telegram(rig: StopRig) -> None:
    rig.manager.request_stop(BOT)
    await rig.idle()


async def _by_rule_engine(rig: StopRig) -> None:
    event = BotStopEvent(account_id=ACCT, bot_id=BOT, reason="t")
    await asyncio.wait_for(rig.bus.publish(event), QUICK)


async def _by_exhaustion(rig: StopRig) -> None:
    FailsWhenTold.told.set()
    await rig.idle()


async def _by_shutdown(rig: StopRig) -> None:
    await stop_all_waiting(rig.manager, rig.clock)


STOPS: dict[Reason, Callable[[StopRig], Awaitable[None]]] = {
    Reason.COMMAND: StopRig.stop,
    Reason.APPROVAL: _by_approval,
    Reason.TELEGRAM: _by_telegram,
    Reason.RULE_ENGINE: _by_rule_engine,
    Reason.ACCOUNT_SUSPENDED: StopRig.suspend,
    Reason.RESTART_EXHAUSTED: _by_exhaustion,
    Reason.SHUTDOWN: _by_shutdown,
}


def test_every_reason_that_reclaims_has_a_cell() -> None:
    assert set(STOPS) == set(STOP_PLAN)
    assert all(StopStep.RECLAIM in plan for plan in STOP_PLAN.values())


@pytest.mark.parametrize("reason", list(STOPS))
async def test_every_reason_keeps_the_reservation(rig: StopRig, reason: Reason) -> None:
    """종료의 칸은 외부 시그널의 제출이다(체결의 후속은 상한 뒤에 종료가 끊는다)."""
    exhausts, shuts = reason is Reason.RESTART_EXHAUSTED, reason is Reason.SHUTDOWN
    strategy = FailsWhenTold if exhausts else BuyOnSignal if shuts else BuyOnFill
    await rig.create(strategy, auto_restart=not exhausts)
    await rig.treasury.allocate(BOT, BUDGET)
    await rig.start()
    if shuts:
        await rig.bus.publish(fill())
    order_id = await rig.buying(by=_external() if shuts else None)
    supervisor = rig.sup()
    await STOPS[reason](rig)
    assert supervisor.state.reason is reason
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    assert await rig.left() == [order_id]
    await rig.settled({order_id: RESERVED})


@pytest.mark.parametrize("place", ["approved", "connecting"])
async def test_a_suspension_before_the_submit_ends_in_a_failure_that_frees(
    rig: StopRig, place: str
) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying(place)
    await rig.suspend()
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    assert rig.broker.placed == []
    assert [e.order_id for e in rig.of(OrderFailedEvent)] == [order_id]
    await rig.settled({})


async def test_a_running_delete_stalls_and_keeps_the_reservation(rig: StopRig) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    await rig.refused_delete()
    rig.assert_stalled()
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    await rig.settled({order_id: RESERVED})


async def test_a_stop_in_the_restart_wait_keeps_the_reservation(rig: StopRig) -> None:
    await rig.create(FailingBuy)
    await rig.treasury.allocate(BOT, BUDGET)
    await asyncio.wait_for(rig.manager.start_bot(BOT), QUICK)
    await until(lambda: rig.sup().state.stage is Stage.RESTART_WAIT, seconds=WAIT)
    order_id = await rig.buying()
    await rig.stop()
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    await rig.settled({order_id: RESERVED})


async def test_a_strategy_change_keeps_the_reservation(
    rig: StopRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await rig.running(BuyOnFill)
    _prepared(rig, monkeypatch)
    order_id = await rig.buying()
    await asyncio.wait_for(rig.manager.assign_strategy(BOT, "s-next"), QUICK)
    assert rig.reclaimed == [BOT]
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    await rig.settled({order_id: RESERVED})


# ── 섞임과 겹침 ──


async def test_only_the_closed_order_is_freed(rig: StopRig) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    rig.broker.accepts = False
    await rig.create(Idle, bot_id=OTHER)
    await rig.treasury.allocate(OTHER, BUDGET)
    away = Treasury(rig.db, EventBus(), account_id="acc-2", order_tracker=rig.tracker)
    await away.initialize()
    await away.set_account_balance(BUDGET)
    await away.allocate("bot-away", BUDGET)
    assert await rig.treasury.reserve_for_order(BOT, "open", 2_000.0)
    await rig.seed("open")
    assert await rig.treasury.reserve_for_order(BOT, "closed", 3_000.0)
    assert await rig.treasury.reserve_for_order(OTHER, "other", 4_000.0)
    assert await away.reserve_for_order("bot-away", "away", 5_000.0)
    await rig.stop()
    await rig.settled({order_id: RESERVED, "open": 2_000.0})
    assert await rig.released() == [(3_000.0, "1건 예약 해제, 2건 유지(열린 주문)")]
    assert rig.treasury.get_reservations(OTHER) == {"other": 4_000.0}
    assert rig.treasury.get_available(OTHER) == pytest.approx(BUDGET - 4_000.0)
    assert away.get_reservations("bot-away") == {"away": 5_000.0}
    assert away.get_available("bot-away") == pytest.approx(BUDGET - 5_000.0)


async def test_a_second_event_of_the_same_order_leaves_the_first_kept(
    rig: StopRig,
) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    again = OrderValidatedEvent(
        account_id=ACCT,
        order_id=order_id,
        bot_id=BOT,
        strategy_id="s",
        symbol="005930",
        side="buy",
        quantity=1.0,
        price=1_000.0,
        order_type="limit",
    )
    await asyncio.wait_for(rig.bus.publish(again), QUICK)
    assert len(rig.broker.placed) == 1
    await rig.stop()
    await rig.settled({order_id: RESERVED})
    await rig.let_go()
    await rig.settled({order_id: RESERVED})


async def test_without_a_tracker_the_buy_in_submission_is_kept(rig: StopRig) -> None:
    await rig.running(BuyOnFill)
    order_id = await rig.buying()
    rig.treasury._order_tracker = None
    await rig.stop()
    await rig.settled({order_id: RESERVED})


# ── 가상 ──


@pytest.fixture
async def stack(tmp_path: Path) -> AsyncIterator[Stack]:
    made = await Stack(tmp_path / "ledger.db", VIRTUAL).open(fund=True)
    try:
        await made.manage()
        yield made
    finally:
        try:
            if made.manager is not None:
                await within(made.manager.stop_all())
        finally:
            await made.close()


@pytest.mark.parametrize(
    ("place", "fails"),
    [
        ("apply_direct_fill", False),
        ("apply_direct_fill", True),
        ("publish_direct", False),
    ],
    ids=["recording", "record_fails", "settling"],
)
@pytest.mark.parametrize("how", ["stop", "suspend"])
async def test_a_virtual_buy_in_the_fill_is_kept(
    stack: Stack, how: str, place: str, fails: bool
) -> None:
    assert stack.manager is not None
    hold = Hold()
    hold.close()
    original = getattr(stack.applier, place)

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await hold.pass_by()
        if fails:
            raise RuntimeError("기록 실패")
        return await original(*args, **kwargs)

    setattr(stack.applier, place, slow)
    buying = asyncio.ensure_future(stack.order("buy", VIRTUAL_PRICE))
    try:
        await until(lambda: hold.seen, seconds=WAIT)
        kept = stack.treasury.get_reservations(BOT)
        assert list(kept.values()) == pytest.approx([VIRTUAL_COST])
        if how == "stop":
            await within(stack.manager.stop_bot(BOT))
        else:
            await within(suspend(stack))
        supervisor = stack.manager._supervisors[BOT]
        assert supervisor.state.stage is Stage.IDLE
        assert stack.treasury.get_reservations(BOT) == kept
        assert stack.treasury.get_available(BOT) == pytest.approx(
            ALLOCATED - VIRTUAL_COST
        )
    finally:
        hold.open()
        await within(buying)
    assert stack.treasury.get_reservations(BOT) == {}
    spent = 0.0 if fails else VIRTUAL_COST
    assert stack.treasury.get_available(BOT) == pytest.approx(ALLOCATED - spent)
    assert stack.problems() == []
