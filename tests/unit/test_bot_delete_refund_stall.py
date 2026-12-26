"""삭제의 예산 환수가 실패하면 삭제가 멈추고, 다시 삭제가 환수와 저장을 잇는다.

새 길의 관리자, IPC, 결재의 입구와 실행기의 단계 하나를 본다. 환수의 실패는 실제
Treasury의 예산 행 삭제가 저장소 오류로 끝나는 가짜로 만든다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.bot.lifecycle as lifecycle
from ante.account.models import TradingMode
from ante.approval.handlers import build_validators
from ante.bot import BotStatus
from ante.bot.exceptions import BotStateConflict
from ante.bot.executor import BotEffects, BotPorts
from ante.bot.lifecycle import (
    STEP_DEADLINE_SECONDS,
    STEP_EFFECTS,
    CancelRun,
    CloseGate,
    DeleteStep,
    ExpireStops,
    Outcome,
    Reason,
    Stage,
    Step,
    StepEffect,
    Tally,
)
from ante.core import Database
from ante.eventbus import EventBus
from ante.main import _wire_bot_status_checkers
from ante.strategy import StrategyContext
from ante.trade.fill_outbox import FillOutbox
from ante.treasury import Treasury
from tests.unit.test_bot_entries_supervised import EntryRig
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    Calls,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Idle,
    Swallow,
    until,
)
from tests.unit.test_treasury_budget_serial import (
    HeldTransaction,
    StoreDownError,
    parked_on_lock,
)

BALANCE = 10_000_000.0
BUDGET = 1_000_000.0
CLEANUP = "봇 정리 미완 — 직접 확인 필요"
STALLED_LINE = "삭제가 멈춤 — 다시 삭제하세요"


class RefundDown:
    """예산 행 삭제를 남은 횟수만큼 저장소 오류로 끝낸다(Treasury가 환수를 되돌린다)."""

    def __init__(self, db: Database, times: int = 1) -> None:
        self.db = db
        self.left = times
        self.original = db.execute
        db.execute = self._execute  # type: ignore[method-assign]

    async def _execute(self, sql: str, params: Any = ()) -> Any:
        if self.left and sql.lstrip().startswith("DELETE FROM bot_budgets"):
            self.left -= 1
            raise StoreDownError("저장소 오류")
        return await self.original(sql, params)

    def restore(self) -> None:
        self.left = 0
        if "execute" in vars(self.db):
            del self.db.execute


class StallRig(EntryRig):
    """입구의 틀에 운영의 상태 확인 콜백과 결재의 Treasury와 포지션 조회를 잇는다."""

    def wire(self) -> None:
        super().wire()
        _wire_bot_status_checkers(self.treasuries, self.manager)
        self.approval = SimpleNamespace(
            bot_manager=self.manager,
            treasury_manager=self.treasuries,
            position_history=SimpleNamespace(get_positions_sync=lambda *a, **k: []),
        )

    def stalled_notes(self) -> list[str]:
        return [n.message for n in self.notes(CLEANUP) if STALLED_LINE in n.message]


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[StallRig]:
    database = Database(str(tmp_path / "stall.db"))
    await database.connect()
    made = StallRig(database, tmp_path)
    try:
        await made.setup()
        made.wire()
        yield made
    finally:
        await made.close()


async def _funded(rig: StallRig) -> None:
    await rig.create()
    await rig.treasury.allocate(BOT, BUDGET)


async def _row(db: Database, bot_id: str = BOT) -> float | None:
    row = await db.fetch_one(
        "SELECT allocated FROM bot_budgets WHERE bot_id = ? AND account_id = ?",
        (bot_id, ACCT),
    )
    return None if row is None else float(row["allocated"])


async def _status(db: Database, bot_id: str = BOT) -> str:
    row = await db.fetch_one("SELECT status FROM bots WHERE bot_id = ?", (bot_id,))
    assert row is not None
    return str(row["status"])


async def _stalled_delete(rig: StallRig, times: int = 1) -> None:
    """환수가 실패하는 삭제를 한 번 낸다(답은 본다 — 그 결과는 칸마다 단언한다)."""
    down = RefundDown(rig.db, times)
    try:
        await asyncio.gather(
            asyncio.wait_for(rig.manager.delete_bot(BOT), 5), return_exceptions=True
        )
    finally:
        down.restore()


async def _cancel(task: asyncio.Future[Any] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ── 관리자 ──


async def test_a_delete_whose_refund_fails_answers_conflict_and_keeps_the_budget(
    rig: StallRig,
) -> None:
    await _funded(rig)
    down = RefundDown(rig.db)
    try:
        with pytest.raises(BotStateConflict, match="다시 삭제하세요"):
            await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    finally:
        down.restore()
    assert rig.manager.get_bot(BOT) is not None
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    budget = rig.treasury.get_budget(BOT)
    assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    assert await _row(rig.db) == pytest.approx(BUDGET)
    assert rig.treasury.unallocated == pytest.approx(BALANCE - BUDGET)


async def test_f_failed_refund_does_not_run_the_save(rig: StallRig) -> None:
    await _funded(rig)
    await _stalled_delete(rig)
    assert await _status(rig.db) != BotStatus.DELETED.value
    assert rig.manager.get_bot(BOT) is not None


async def test_b_delete_again_refunds_and_finishes(rig: StallRig) -> None:
    await _funded(rig)
    await _stalled_delete(rig)
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert rig.manager.get_bot(BOT) is None
    assert await _status(rig.db) == BotStatus.DELETED.value
    assert rig.treasury.get_budget(BOT) is None
    assert await _row(rig.db) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_c_refund_failing_again_gives_the_same_answer_and_notice(
    rig: StallRig,
) -> None:
    await _funded(rig)
    await _stalled_delete(rig)
    assert len(rig.stalled_notes()) == 1
    down = RefundDown(rig.db)
    try:
        with pytest.raises(BotStateConflict, match="다시 삭제하세요"):
            await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    finally:
        down.restore()
    assert len(rig.stalled_notes()) == 2
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    assert await _row(rig.db) == pytest.approx(BUDGET)
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert rig.treasury.unallocated == pytest.approx(BALANCE)
    assert len(rig.stalled_notes()) == 2


async def test_stalled_notice_tells_to_delete_again(rig: StallRig) -> None:
    await _funded(rig)
    await _stalled_delete(rig)
    (message,) = rig.stalled_notes()
    assert f"봇 `{BOT}`" in message


async def test_d_restart_after_a_stall_restores_a_funded_bot_and_delete_refunds(
    rig: StallRig,
) -> None:
    await _funded(rig)
    await _stalled_delete(rig)
    await rig.shut()
    treasury = Treasury(
        db=rig.db, eventbus=rig.bus, account_id=ACCT, order_tracker=rig.tracker
    )
    await treasury.initialize()
    rig.treasury = treasury
    rig.treasuries._treasuries[ACCT] = treasury

    def context(config: Any) -> StrategyContext:
        return StrategyContext(
            bot_id=config.bot_id,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        )

    async def prepare(bot_id: str, **_: Any) -> type[Idle]:
        return Idle

    rig.manager = rig.make(context_factory=SimpleNamespace(create=context))
    rig.manager._prepare_strategy = prepare  # type: ignore[method-assign]
    await rig.manager.initialize()
    assert await rig.manager.restore_bots() == 1
    rig.wire()
    bot = rig.manager.get_bot(BOT)
    assert bot is not None and bot.status == BotStatus.CREATED
    budget = treasury.get_budget(BOT)
    assert budget is not None and budget.allocated == pytest.approx(BUDGET)
    assert treasury.unallocated == pytest.approx(BALANCE - BUDGET)
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert rig.manager.get_bot(BOT) is None
    assert treasury.get_budget(BOT) is None
    assert treasury.unallocated == pytest.approx(BALANCE)


async def test_e_other_detach_failure_still_finishes_the_delete(
    rig: StallRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _funded(rig)

    def unsubscribe_down(bot: Any) -> None:
        raise RuntimeError("구독 해제 실패")

    monkeypatch.setattr(rig.manager, "_unregister_bot_events", unsubscribe_down)
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert rig.manager.get_bot(BOT) is None
    assert await _status(rig.db) == BotStatus.DELETED.value
    assert rig.treasury.unallocated == pytest.approx(BALANCE)
    assert len(rig.notes(CLEANUP)) == 1
    assert rig.stalled_notes() == []


async def test_j_record_failing_after_the_refund_stalls_and_the_retry_refunds_zero(
    rig: StallRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _funded(rig)
    original = rig.treasury._log_transaction
    failures: list[str] = []

    async def log_down(bot_id: str, tx_type: Any, *args: Any, **kwargs: Any) -> Any:
        if tx_type == "release" and not failures:
            failures.append(bot_id)
            raise StoreDownError("기록 실패")
        return await original(bot_id, tx_type, *args, **kwargs)

    monkeypatch.setattr(rig.treasury, "_log_transaction", log_down)
    with pytest.raises(BotStateConflict):
        await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert failures == [BOT]
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    assert rig.treasury.get_budget(BOT) is None
    assert await _row(rig.db) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)
    assert await asyncio.wait_for(rig.treasury.release_budget(BOT), 5) == 0.0
    await asyncio.wait_for(rig.manager.delete_bot(BOT), 5)
    assert rig.manager.get_bot(BOT) is None
    assert await _status(rig.db) == BotStatus.DELETED.value
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


@pytest.mark.deadline_fact(
    "step", "멈춘 삭제의 단계가 기한을 넘겨 버려지는 것을 시험한다"
)
async def test_retry_while_the_abandoned_refund_runs_credits_the_budget_once(
    rig: StallRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _funded(rig)
    original = rig.treasury.release_budget
    callers: list[asyncio.Task[Any]] = []

    async def seen_release(bot_id: str) -> float:
        task = asyncio.current_task()
        assert task is not None
        callers.append(task)
        return await original(bot_id)

    monkeypatch.setattr(rig.treasury, "release_budget", seen_release)
    held = HeldTransaction(rig.db)
    deleting: asyncio.Future[Any] | None = None
    retry: asyncio.Future[Any] | None = None
    try:
        deleting = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await until(
            lambda: held.entered.is_set() and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
        )
        assert rig.sup().state.step is DeleteStep.SAVE
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        with pytest.raises(BotStateConflict):
            await asyncio.wait_for(deleting, 5)
        assert len(rig.manager._executors[BOT].orphans) == 1
        retry = asyncio.ensure_future(rig.manager.delete_bot(BOT))
        await until(lambda: len(callers) == 2 and parked_on_lock(callers[1]))
        assert not callers[0].done()
        held.gate.set()
        await asyncio.wait_for(retry, 5)
        await until(lambda: rig.manager._executors.get(BOT) is None)
    finally:
        held.restore()
        await _cancel(deleting)
        await _cancel(retry)
    assert rig.manager.get_bot(BOT) is None
    assert rig.treasury.get_budget(BOT) is None
    assert await _row(rig.db) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


# ── IPC와 결재 ──


async def test_h_ipc_remove_answers_state_conflict_and_again_removes(
    rig: StallRig,
) -> None:
    await _funded(rig)
    down = RefundDown(rig.db)
    try:
        reply = await rig.send("bot.remove", bot_id=BOT)
    finally:
        down.restore()
    assert rig.code(reply) == "BOT_STATE_CONFLICT"
    assert "다시 삭제하세요" in reply["error"]["message"]
    assert await _row(rig.db) == pytest.approx(BUDGET)
    again = await rig.send("bot.remove", bot_id=BOT)
    assert again["status"] == "ok"
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


async def test_h_ipc_remove_says_that_a_fill_could_not_be_read(
    rig: StallRig, caplog: pytest.LogCaptureFixture
) -> None:
    """읽지 못하는 체결이 막은 삭제의 답에만 까닭이 붙고, 코드와 답의 모양은 같다.

    그 행의 주문과 키와 금액은 서버 로그에만 있고 답에는 없다.
    """
    await _funded(rig)
    rig.treasury._gate_trading_mode = TradingMode.LIVE
    outbox = rig.tracker._outbox = FillOutbox(rig.db)
    await outbox.initialize()
    await rig.seed("ord-1")
    await rig.tracker.mark_terminal("ord-1", "cancelled")
    await outbox.enqueue(
        fill_dedup_key="ord-1:1.0",
        payload={"account_id": ACCT, "quantity": 7.0, "price": 12_345.0},
    )
    cause = "정산을 기다리는 체결의 기록을 읽지 못해 삭제하지 못했습니다"
    unread = await rig.send("bot.remove", bot_id=BOT)
    assert rig.code(unread) == "BOT_STATE_CONFLICT"
    assert cause in unread["error"]["message"]
    assert "서버 로그의 오류를 확인하세요" in unread["error"]["message"]
    [logged] = [r for r in caplog.records if "봇 정리 효과 실패" in r.getMessage()]
    assert logged.exc_info is not None and "ord-1:1.0" in str(logged.exc_info[1])
    answered = json.dumps(unread, ensure_ascii=False)
    assert [
        s for s in ("ord-1", "12345", "12,345", "86415", "86,415") if s in answered
    ] == []
    assert await _row(rig.db) == pytest.approx(BUDGET)
    await outbox.mark_key_published("ord-1:1.0")
    down = RefundDown(rig.db)
    try:
        other = await rig.send("bot.remove", bot_id=BOT)
    finally:
        down.restore()
    assert cause not in other["error"]["message"]
    assert unread["error"].keys() == other["error"].keys()
    assert unread["error"]["code"] == other["error"]["code"]
    assert (await rig.send("bot.remove", bot_id=BOT))["status"] == "ok"


async def test_k_approval_delete_of_a_stalled_bot_validates_and_finishes(
    rig: StallRig,
) -> None:
    await _funded(rig)
    await rig.start()
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    down = RefundDown(rig.db)
    try:
        with pytest.raises(BotStateConflict):
            await rig.exec("bot_delete", bot_id=BOT)
    finally:
        down.restore()
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    checks = build_validators(rig.approval)["bot_delete"]({"bot_id": BOT})
    assert [c.grade for c in checks] == ["pass"]
    await rig.exec("bot_delete", bot_id=BOT)
    assert rig.manager.get_bot(BOT) is None
    assert rig.treasury.get_budget(BOT) is None
    assert rig.treasury.unallocated == pytest.approx(BALANCE)


# ── 실행기의 단계 하나 ──


def _effect(kind: type[StepEffect]) -> StepEffect:
    if kind in (CloseGate, CancelRun):
        return kind(1)  # type: ignore[call-arg]
    if kind is ExpireStops:
        return ExpireStops(Reason.COMMAND)
    return kind()


@pytest.mark.parametrize(
    "step_", list(STEP_EFFECTS), ids=lambda s: f"{type(s).__name__}.{s.name}"
)
async def test_first_failing_effect_stops_the_rest_only_in_a_halting_step(
    step_: Step,
) -> None:
    effects = tuple(_effect(kind) for kind in STEP_EFFECTS[step_])
    executor = BotEffects(
        SimpleNamespace(bot_id=BOT),  # type: ignore[arg-type]
        BotPorts(eventbus=EventBus()),
        sleep=asyncio.sleep,
    )
    called: list[StepEffect] = []

    async def first_fails(step: Step, effect: StepEffect, run: int) -> Tally:
        called.append(effect)
        if len(called) == 1:
            raise RuntimeError("효과 실패")
        return Tally()

    executor._step_effect = first_fails  # type: ignore[method-assign]
    outcome, _ = await executor._step(step_, effects, 1)
    assert outcome is Outcome.FAILED
    if step_ in lifecycle.HALTING_STEPS:
        assert called == [effects[0]]
    else:
        assert called == list(effects)
