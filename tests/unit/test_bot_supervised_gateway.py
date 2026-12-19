"""새 길의 취소가 실제 관문과 증권사의 결과를 거친다 (#3665).

옛 길의 테스트로만 잡히던 손실 통제의 칸(9, 10 셋째, 11, 14, 16, 18)을 새 길
(``BotManager(supervised=True)``)에서 본다. 관문, 추적기의 구독, Treasury는 실제이고
증권사만 가짜다(결과를 고르고, 관문의 ``asyncio.Event`` 로 붙잡는다).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.errors import (
    AccountSuspendAllFailedError,
    AccountSuspendNotPersistedError,
)
from ante.account.service import AccountService
from ante.bot import BotStatus
from ante.bot.lifecycle import (
    SHUTDOWN_TOTAL_DEADLINE_SECONDS,
    STEP_DEADLINE_SECONDS,
    DeleteStep,
    Stage,
)
from ante.core import Database
from ante.eventbus.events import (
    BotErrorEvent,
    BotStepCompletedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderModifyEvent,
    StopOrderExpiredEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.main import _subscribe_order_tracker
from ante.strategy import Signal
from ante.treasury import Treasury
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    CLEANUP_TITLE,
    OTHER,
    STOPPED_TITLE,
    Calls,
    Idle,
    Overflow,
    Swallow,
    seed_in,
    until,
)
from tests.unit.test_bot_supervised_account import (
    ACCT2,
    FAILURE_TITLE,
    SKIPPED_LINE,
    SWEEP_TITLE,
    AccountRig,
    _account,
    _publish,
    _suspended,
    make_bot,
    spy_rounds,
)

INTERVAL = 777
RESERVED = 100_000.0
OVERFLOW_DROP_LOG = f"Signal 수 초과 — 정정 액션 1건 버림: {BOT}"
OUTCOME_LOOKUP_LOG = "봇 정지 — 취소 결과 조회 실패: ord-1"
BROKER_ERROR = RuntimeError("증권사의 가짜 오류")


class FakeBroker:
    """취소 결과를 고르는 가짜 증권사. 답하기 전에 관문을 기다리고 몇 번 양보한다."""

    def __init__(self) -> None:
        self.results: dict[str, Any] = {}
        self.calls: list[str] = []
        self.completed: list[str] = []
        self.modified: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def cancel_order(self, broker_order_id: str) -> bool:
        self.calls.append(broker_order_id)
        await self.gate.wait()
        for _ in range(3):
            await asyncio.sleep(0)
        self.completed.append(broker_order_id)
        result = self.results.get(broker_order_id, True)
        if isinstance(result, Exception):
            raise result
        return bool(result)

    async def modify_order(self, broker_order_id: str, **kwargs: Any) -> bool:
        self.modified.append(broker_order_id)
        return True


class GatewayRig(AccountRig):
    """새 길의 틀에 실제 관문과 추적기의 종결 구독을 붙인다(운영의 우선순위 그대로).

    취소 이벤트는 관문(50)이 먼저, 기록(0)이 뒤에 받는다. 취소됨 이벤트는 추적기(5)가
    Treasury(80)의 뒤에 받는다. 기록은 추적기를 고치지 않는다.
    """

    def __init__(self, db: Database, tmp_path: Path) -> None:
        super().__init__(db, tmp_path)
        self.broker = FakeBroker()

    async def setup(self, supervised: bool | None = True, **kwargs: Any) -> None:
        await super().setup(supervised, **kwargs)
        _subscribe_order_tracker(self.bus, self.tracker)
        self.gateway = APIGateway(
            account_service=SimpleNamespace(get_broker=self._broker),  # type: ignore[arg-type]
            eventbus=self.bus,
            rate_config=RateLimitConfig(max_requests=1000, window_seconds=60),
            order_tracker=self.tracker,
        )
        self.gateway.start()
        for kind in (OrderCancelledEvent, OrderCancelFailedEvent, OrderModifyEvent):
            self.bus.subscribe(kind, self._record)

    async def _broker(self, account_id: str) -> FakeBroker:
        return self.broker

    async def _cancel(self, event: OrderCancelEvent) -> None:
        self.cancel_seen.append(event.order_id)

    async def status(self, order_id: str) -> str:
        record = await self.tracker.get(order_id)
        assert record is not None
        return record.status

    def sweeps(self, account_id: str = ACCT) -> list[NotificationEvent]:
        head = f"계좌 `{account_id}`"
        return [n for n in self.notes(SWEEP_TITLE) if n.message.startswith(head)]

    async def shut(self) -> None:
        """붙든 것을 놓고 종료의 상한 밖의 잠만 깨우며 stop_all 을 받는다(예외도).

        종료의 상한을 깨우면 stop_all 이 봇의 닫기를 기다리지 않고 버리는 길로 끝난다.
        """
        for strategy in Swallow.made:
            strategy.release.set()
        if self.cancel_gate is not None:
            self.cancel_gate.set()
        for gate in [
            *self.gated.gates,
            *(g for v in self.gated.by.values() for g in v),
        ]:
            gate.set()
        closing = asyncio.ensure_future(self.manager.stop_all())

        async def drive() -> None:
            while not closing.done():
                for seconds, future in list(self.clock.sleepers):
                    if seconds != SHUTDOWN_TOTAL_DEADLINE_SECONDS and not future.done():
                        future.set_result(None)
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(drive(), 5)
        finally:
            if not closing.done():
                closing.cancel()
                await asyncio.gather(closing, return_exceptions=True)
        closing.result()

    async def close(self) -> None:
        self.broker.gate.set()
        try:
            await self.shut()
        finally:
            await self.stops.stop()
            self.gateway.stop()
            await asyncio.wait_for(self.db.close(), 5.0)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def grig(tmp_path: Path) -> AsyncIterator[GatewayRig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = GatewayRig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


@pytest.fixture
async def agrig(tmp_path: Path) -> AsyncIterator[GatewayRig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = GatewayRig(db, tmp_path)
    try:
        accounts = AccountService(db, made.bus)
        await accounts.initialize()
        for account_id in (ACCT, ACCT2):
            await accounts.create(_account(account_id))
        made.accounts = accounts
        await made.setup(account_service=accounts)
        second = Treasury(
            db=db, eventbus=made.bus, account_id=ACCT2, order_tracker=made.tracker
        )
        await second.initialize()
        await second.set_account_balance(10_000_000.0)
        made.treasuries._treasuries[ACCT2] = second
        yield made
    finally:
        await made.close()


async def _reserve(rig: GatewayRig, order_id: str = "ord-1") -> None:
    await rig.treasury.allocate(BOT, 1_000_000.0)
    assert await rig.treasury.reserve_for_order(BOT, order_id, RESERVED)


async def _idle_bot(rig: GatewayRig, state: str) -> None:
    await rig.create()
    if state == "stopped":
        await rig.start()
        await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert rig.sup().state.stage is Stage.IDLE


# ── 칸 9: 한도의 초과로 끝난 실행의 정지가 관문을 거쳐 증권사에 닿는다 ──

RESULTS = {"ok": True, "refused": False, "raised": BROKER_ERROR}


@pytest.mark.parametrize("result", ["ok", "refused", "raised"])
async def test_exhausted_stop_cancels_through_the_gateway(
    grig: GatewayRig, result: str
) -> None:
    """칸 9: 자동 재시작을 끈 한도의 초과는 한도 소진처럼 취소 뒤 멈춘다(#3572)."""
    bot = await grig.create(Overflow, max_signals_per_step=1, auto_restart=False)
    bot._max_consecutive_failures = 1
    await grig.seed("ord-1")
    await _reserve(grig)
    await grig.register_stop()
    grig.broker.results["bk-ord-1"] = RESULTS[result]
    await asyncio.wait_for(grig.manager.start_bot(BOT), 5)
    await until(lambda: grig.notes(STOPPED_TITLE) != [])
    await until(lambda: grig.sup().state.stage is Stage.IDLE)
    assert bot.status is BotStatus.STOPPED
    assert grig.broker.calls == ["bk-ord-1"]
    assert grig.broker.completed == ["bk-ord-1"]
    assert [e.reason for e in grig.of(StopOrderExpiredEvent)] == ["bot_stopped"]
    [note] = grig.notes(STOPPED_TITLE)
    lines = note.message.split("\n")
    ok = result == "ok"
    assert await grig.status("ord-1") == ("cancelled" if ok else "open")
    line = f"미체결 주문 취소: {int(ok)}건 (실패 {int(not ok)}건)"
    assert line in lines
    assert len(grig.notes(CLEANUP_TITLE)) == (0 if ok else 1)
    reservations = {} if ok else {"ord-1": RESERVED}
    assert grig.treasury.get_reservations(BOT) == reservations
    assert grig.manager._cancelling_order_ids == {}


# ── 칸 10 셋째: 삭제가 계좌 정리의 진행 중인 취소를 기다린다 ──


def _spy_wait(event: asyncio.Event) -> list[str]:
    """진행 중 표지의 사건을 기다리기 시작한 태스크의 이름을 적는다."""
    waiting: list[str] = []
    real = event.wait

    async def wait() -> Any:
        task = asyncio.current_task()
        waiting.append(task.get_name() if task is not None else "")
        return await real()

    event.wait = wait  # type: ignore[method-assign]
    return waiting


@pytest.mark.parametrize("result", [True, False])
@pytest.mark.parametrize("state", ["created", "stopped"])
async def test_delete_waits_for_the_in_flight_sweep_cancel(
    grig: GatewayRig, state: str, result: bool
) -> None:
    """칸 10 셋째: 삭제의 취소는 정리가 쥔 같은 주문의 취소가 끝나기를 기다린다."""
    await _idle_bot(grig, state)
    await grig.treasury.allocate(BOT, 1_000_000.0)
    await grig.seed("ord-1")
    grig.broker.results["bk-ord-1"] = result
    grig.broker.gate.clear()
    try:
        await _publish(grig, _suspended())
        await until(lambda: grig.broker.calls == ["bk-ord-1"])
        waiting = _spy_wait(grig.manager._cancelling_order_ids["ord-1"])
        deleting = asyncio.ensure_future(grig.manager.delete_bot(BOT))
        await until(lambda: deleting.done() or waiting != [])
        assert not deleting.done()
        assert grig.sup().state.step is DeleteStep.CANCEL_ORDERS
        assert grig.clock.live(STEP_DEADLINE_SECONDS) == 1
        assert grig.treasury.get_budget(BOT) is not None
        assert await grig.status("ord-1") == "open"
        assert BOT in grig.manager._bots
    finally:
        grig.broker.gate.set()
    await asyncio.wait_for(deleting, 5)
    await until(lambda: grig.sweeps() != [])
    cancels = grig.of(OrderCancelEvent)
    if result:
        assert [(e.order_id, e.reason) for e in cancels] == [
            ("ord-1", "account_suspended")
        ]
    else:
        assert [(e.order_id, e.reason) for e in cancels] == [
            ("ord-1", "account_suspended"),
            ("ord-1", "bot_stopped"),
        ]
    assert await grig.status("ord-1") == ("cancelled" if result else "open")
    assert grig.treasury.get_budget(BOT) is None
    assert BOT not in grig.manager._bots
    assert grig.manager._cancelling_order_ids == {}


# ── 칸 11: 발행 실패와 결과 조회 실패가 진행 중 표지를 푼다 ──


async def test_publish_failure_releases_the_in_flight_mark(
    grig: GatewayRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """칸 11: 취소의 발행이 던지면 정리는 critical 알림으로 끝나고 표지가 풀린다."""
    await grig.create()
    await grig.seed("ord-1")
    publish = grig.bus.publish
    failures = [RuntimeError("발행의 가짜 결함")]

    async def failing(event: Any) -> Any:
        if isinstance(event, OrderCancelEvent) and failures:
            raise failures.pop()
        return await publish(event)

    monkeypatch.setattr(grig.bus, "publish", failing)
    await _publish(grig, _suspended())
    await until(lambda: grig.notes(FAILURE_TITLE) != [])
    assert grig.manager._cancelling_order_ids == {}
    assert grig.broker.calls == []
    assert await grig.status("ord-1") == "open"
    await _publish(grig, _suspended())
    await until(lambda: grig.sweeps() != [])
    assert grig.broker.completed == ["bk-ord-1"]
    assert await grig.status("ord-1") == "cancelled"
    assert len(grig.notes(FAILURE_TITLE)) == 1
    assert grig.manager._cancelling_order_ids == {}


async def test_outcome_lookup_failure_counts_failed_and_releases_the_mark(
    grig: GatewayRig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """칸 11: 증권사의 답 뒤 결과 조회가 던지면 실패 1건으로 세고 표지가 풀린다."""
    caplog.set_level(logging.ERROR, logger="ante.bot.manager")
    await grig.create()
    await grig.seed("ord-1")
    grig.broker.results["bk-ord-1"] = False
    get = grig.tracker.get
    thrown: list[str] = []

    async def failing(order_id: str) -> Any:
        if grig.broker.completed and not thrown:
            thrown.append(order_id)
            raise RuntimeError("조회의 가짜 결함")
        return await get(order_id)

    monkeypatch.setattr(grig.tracker, "get", failing)
    await _publish(grig, _suspended())
    await until(lambda: grig.sweeps() != [] or grig.notes(FAILURE_TITLE) != [])
    assert thrown == ["ord-1"]
    assert OUTCOME_LOOKUP_LOG in caplog.messages
    [sweep] = grig.sweeps()
    assert "미체결 주문 취소: 0건 (실패 1건)" in sweep.message.split("\n")
    assert grig.notes(FAILURE_TITLE) == []
    assert grig.manager._cancelling_order_ids == {}
    grig.broker.results["bk-ord-1"] = True
    await _publish(grig, _suspended())
    await until(lambda: len(grig.sweeps()) == 2)
    assert grig.broker.completed == ["bk-ord-1", "bk-ord-1"]
    assert [e.order_id for e in grig.of(OrderCancelEvent)] == ["ord-1", "ord-1"]
    assert await grig.status("ord-1") == "cancelled"


# ── #3680: 계좌 정리의 건너뜀과 다시 돎의 재시도 ──


async def test_sweep_skips_the_order_a_delete_is_cancelling(grig: GatewayRig) -> None:
    """계좌 정리는 삭제가 증권사에서 취소 중인 주문에 취소를 다시 내지 않고 적는다."""
    await _idle_bot(grig, "stopped")
    await grig.seed("ord-1")
    grig.broker.gate.clear()
    deleting = asyncio.ensure_future(grig.manager.delete_bot(BOT))
    try:
        await until(lambda: grig.broker.calls == ["bk-ord-1"])
        await _publish(grig, _suspended())
        await until(lambda: grig.sweeps() != [] or len(grig.broker.calls) > 1)
        [sweep] = grig.sweeps()
        assert SKIPPED_LINE in sweep.message.split("\n")
        assert sweep.level == "warning"
        assert await grig.status("ord-1") == "open"
    finally:
        grig.broker.gate.set()
        await asyncio.wait({deleting}, timeout=5)
    assert deleting.done(), "관문을 연 뒤 5초 안에 삭제가 끝나지 않았다"
    cleanup = deleting.result()
    await until(lambda: grig.manager._suspension_cleanups == {})
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.skipped) == (1, 0, 0)
    assert grig.broker.calls == ["bk-ord-1"]
    assert [(e.order_id, e.reason) for e in grig.of(OrderCancelEvent)] == [
        ("ord-1", "bot_stopped")
    ]
    assert await grig.status("ord-1") == "cancelled"
    assert grig.manager._cancelling_order_ids == {}


async def test_rerun_retries_the_cancel_that_failed_in_the_first_round(
    grig: GatewayRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """정리 중에 온 정지가 예약한 다시 돎은 같은 태스크에서 실패한 취소를 다시 낸다."""
    rounds = spy_rounds(grig.manager)
    await grig.create()
    await grig.seed("ord-1")
    cancel = grig.broker.cancel_order

    async def refuse_first(broker_order_id: str) -> bool:
        grig.broker.results[broker_order_id] = grig.broker.calls != []
        return await cancel(broker_order_id)

    monkeypatch.setattr(grig.broker, "cancel_order", refuse_first)
    grig.broker.gate.clear()
    try:
        await _publish(grig, _suspended())
        await until(lambda: grig.broker.calls == ["bk-ord-1"])
        await _publish(grig, _suspended())
        await _publish(grig, _suspended())
        await until(
            lambda: (
                grig.manager._settling == set()
                and ACCT in grig.manager._suspension_rerun
            )
        )
        assert len(rounds) == 1
    finally:
        grig.broker.gate.set()
    await until(lambda: grig.manager._suspension_cleanups == {})
    assert len(rounds) == 2 and rounds[0] is rounds[1]
    assert grig.broker.completed == ["bk-ord-1", "bk-ord-1"]
    assert [(e.order_id, e.reason) for e in grig.of(OrderCancelEvent)] == [
        ("ord-1", "account_suspended"),
        ("ord-1", "account_suspended"),
    ]
    first, second = grig.sweeps()
    assert "미체결 주문 취소: 0건 (실패 1건)" in first.message.split("\n")
    assert "미체결 주문 취소: 1건 (실패 0건)" in second.message.split("\n")
    assert await grig.status("ord-1") == "cancelled"
    assert grig.manager._suspension_rerun == {}


async def test_rerun_after_a_failed_round_still_sweeps_and_cancels(
    grig: GatewayRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """예외로 끝난 회차 중에 예약된 다시 돎도 실제로 정리해 주문을 취소한다."""
    rounds = spy_rounds(grig.manager)
    await grig.create()
    await grig.seed("ord-1")
    hold = asyncio.Event()
    entered: list[str] = []
    sweep = grig.manager._sweep_account

    async def first_breaks(account_id: str, expired: tuple[Any, ...]) -> Any:
        entered.append(account_id)
        if len(entered) == 1:
            await hold.wait()
            raise RuntimeError("정리의 가짜 결함")
        return await sweep(account_id, expired)

    monkeypatch.setattr(grig.manager, "_sweep_account", first_breaks)
    try:
        await _publish(grig, _suspended())
        await until(lambda: entered != [])
        await _publish(grig, _suspended())
        await until(
            lambda: (
                grig.manager._settling == set()
                and ACCT in grig.manager._suspension_rerun
            )
        )
    finally:
        hold.set()
    await until(lambda: grig.manager._suspension_cleanups == {})
    assert len(rounds) == 2 and rounds[0] is rounds[1]
    assert len(grig.notes(FAILURE_TITLE)) == 1
    assert grig.broker.completed == ["bk-ord-1"]
    assert await grig.status("ord-1") == "cancelled"
    [result] = grig.sweeps()
    assert "미체결 주문 취소: 1건 (실패 0건)" in result.message.split("\n")
    assert grig.manager._suspension_rerun == {}


# ── 칸 14: 취소된 정리 태스크도 등록부를 비운다 ──


async def test_cancelled_sweep_leaves_no_registry_entry(grig: GatewayRig) -> None:
    """칸 14: 증권사를 기다리던 정리가 취소돼도 등록부, 재실행, 표지가 빈다."""
    await grig.create()
    await grig.seed("ord-1")
    grig.broker.gate.clear()
    try:
        await _publish(grig, _suspended())
        await until(lambda: grig.broker.calls == ["bk-ord-1"])
        await _publish(grig, _suspended())
        await until(
            lambda: (
                grig.manager._settling == set()
                and ACCT in grig.manager._suspension_rerun
            )
        )
        [first] = grig.manager._suspension_cleanups.values()
        first.cancel()
        await until(first.done)
        assert first.cancelled()
        assert grig.manager._suspension_cleanups == {}
        assert grig.manager._suspension_rerun == {}
        assert grig.manager._cancelling_order_ids == {}
        assert await grig.status("ord-1") == "open"
    finally:
        grig.broker.gate.set()
    await _publish(grig, _suspended())
    await until(lambda: grig.manager._suspension_cleanups != {})
    [second] = grig.manager._suspension_cleanups.values()
    assert second is not first
    await until(lambda: grig.sweeps() != [])
    assert grig.broker.completed == ["bk-ord-1"]
    assert await grig.status("ord-1") == "cancelled"


# ── 칸 16: 기록되지 않은 계좌 정지를 다시 보내면 정리가 다시 돈다 ──


def _fail_status_write(
    rig: GatewayRig, monkeypatch: pytest.MonkeyPatch, account_id: str
) -> None:
    """그 계좌의 상태 쓰기만 던진다(봇의 상태 쓰기는 그대로)."""
    execute = rig.db.execute

    async def failing(sql: str, params: Any = ()) -> Any:
        if "SET status" in " ".join(sql.split()) and params[-1] == account_id:
            raise RuntimeError("디스크의 가짜 오류")
        return await execute(sql, params)

    monkeypatch.setattr(rig.db, "execute", failing)


async def _halt(rig: GatewayRig, how: str) -> None:
    if how == "suspend":
        await rig.accounts.suspend(ACCT, "킬 스위치", "admin")
    else:
        await rig.accounts.suspend_all("킬 스위치", "admin")


@pytest.mark.parametrize("how", ["suspend", "suspend_all"])
async def test_resent_unpersisted_suspension_sweeps_again(
    agrig: GatewayRig, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """칸 16: 쉬는 봇의 계좌 정리는 다시 보낸 정지에서도 돈다(에러 봇은 재시작 대기)."""
    await agrig.create()
    await make_bot(agrig, Idle, OTHER, ACCT2)
    await agrig.seed("ord-1")
    await seed_in(agrig, "ord-2", OTHER, ACCT2)
    agrig.broker.results["bk-ord-1"] = False
    error = (
        AccountSuspendNotPersistedError
        if how == "suspend"
        else AccountSuspendAllFailedError
    )
    with monkeypatch.context() as m:
        _fail_status_write(agrig, m, ACCT)
        with pytest.raises(error):
            await _halt(agrig, how)
        await until(lambda: agrig.sweeps() != [])
        if how == "suspend_all":
            await until(lambda: agrig.sweeps(ACCT2) != [])
    first = sorted(agrig.broker.completed)
    if how == "suspend":
        assert first == ["bk-ord-1"]
        assert await agrig.status("ord-2") == "open"
    else:
        assert first == ["bk-ord-1", "bk-ord-2"]
        assert await agrig.status("ord-2") == "cancelled"
    assert await agrig.status("ord-1") == "open"
    agrig.broker.results["bk-ord-1"] = True
    await _halt(agrig, how)
    manager = agrig.manager
    await until(
        lambda: (
            len(agrig.sweeps()) == 2
            or (manager._settling == set() and manager._suspension_cleanups == {})
        )
    )
    assert len(agrig.sweeps()) == 2
    assert agrig.broker.completed.count("bk-ord-1") == 2
    assert await agrig.status("ord-1") == "cancelled"
    reasons = {e.reason for e in agrig.of(OrderCancelEvent)}
    assert reasons == {"account_suspended"}
    assert not agrig.accounts.has_unpersisted_suspensions()


# ── 칸 18: 시그널 초과 스텝의 취소는 증권사에 닿고 정정은 버려진다 ──


class Scripted(Idle):
    """첫 스텝은 취소, 정정과 시그널 둘(초과), 둘째는 취소와 정정만. 그 뒤는 쉰다."""

    async def on_step(self, context):
        Calls.steps += 1
        if Calls.steps == 1:
            self.ctx.cancel_order("ord-1", reason="cancel ord-1")
            self.ctx.modify_order("ord-2", price=1000.0, reason="modify ord-2")
            return [Signal(symbol="005930", side="buy", quantity=1.0)] * 2
        if Calls.steps == 2:
            self.ctx.cancel_order("ord-3", reason="cancel ord-3")
            self.ctx.modify_order("ord-4", price=1000.0, reason="modify ord-4")
            return []
        return await super().on_step(context)


class IntervalGate:
    """봇의 간격 대기만 사건으로 붙잡는다(다른 기다림은 그대로 넘긴다)."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls = 0
        self.wake = asyncio.Event()
        self.sleeping = False

    async def sleep(self, delay: float, *args: Any) -> Any:
        if delay != INTERVAL:
            return await self.real(delay, *args)
        self.calls += 1
        self.sleeping = True
        try:
            await self.wake.wait()
        finally:
            self.sleeping = False
            self.wake.clear()


async def test_overflow_step_sends_cancels_to_the_broker_and_drops_modifies(
    grig: GatewayRig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """칸 18: 한도 전의 초과는 스텝 이벤트만(#3572 표의 「시그널 초과(한도 전)」)."""
    caplog.set_level(logging.WARNING, logger="ante.bot.bot")
    gate = IntervalGate(asyncio.sleep)
    monkeypatch.setattr("ante.bot.bot.asyncio.sleep", gate.sleep)
    at_step: list[tuple[str, list[str], int]] = []

    async def seen(event: BotStepCompletedEvent) -> None:
        modifies = len(grig.of(OrderModifyEvent))
        at_step.append((event.result, list(grig.broker.completed), modifies))

    grig.bus.subscribe(BotStepCompletedEvent, seen)
    for n in range(1, 5):
        await grig.seed(f"ord-{n}")
    bot = await grig.create(Scripted, max_signals_per_step=1, interval_seconds=INTERVAL)
    try:
        await grig.start()
        await until(lambda: gate.calls == 1 and gate.sleeping)
        assert at_step == [("signal_overflow", ["bk-ord-1"], 0)]
        assert grig.broker.modified == []
        assert grig.of(BotErrorEvent) == []
        assert grig.sup().state.stage is Stage.RUNNING
        assert bot._ctx._pending_actions == []
        assert caplog.messages.count(OVERFLOW_DROP_LOG) == 1
        assert await grig.status("ord-1") == "cancelled"
        assert bot._run.consecutive_failures == 1
        gate.wake.set()
        await until(lambda: gate.calls == 2 and gate.sleeping)
    finally:
        gate.wake.set()
    assert at_step[1:] == [("success", ["bk-ord-1", "bk-ord-3"], 1)]
    assert grig.broker.calls == ["bk-ord-1", "bk-ord-3"]
    assert grig.broker.modified == ["bk-ord-4"]
    assert await grig.status("ord-3") == "cancelled"
    assert bot._run.consecutive_failures == 0
    assert grig.of(BotErrorEvent) == []
    assert caplog.messages.count(OVERFLOW_DROP_LOG) == 1
