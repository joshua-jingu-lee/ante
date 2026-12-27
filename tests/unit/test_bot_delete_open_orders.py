"""삭제는 추적기에 열린 것으로 기록된 그 봇의 주문이 남아 있으면 예산을 환수하지 않는다.

행 A에서 I는 이슈 #3744의 「바뀌는 동작의 표」의 행이다. 새 길의 관리자, 실제 SQLite와
추적기와 Treasury 위에서 본다. 증권사는 취소를 받아 적는 가짜 구독자이고 시간은
관리자에 주입한 가짜 시계뿐이다. 붙든 자리는 틀의 닫기가 실패 때도 놓는다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.bot import BotStatus
from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import (
    DELETE_PLAN,
    STEP_DEADLINE_SECONDS,
    DeleteStep,
    Stage,
    Step,
    StopStep,
)
from ante.bot.manager import StopCleanup
from ante.core import Database
from ante.eventbus.events import AccountSuspendedEvent, OrderCancelEvent
from ante.strategy import StrategyContext
from ante.treasury import Treasury
from tests.unit._async_test_utils import until
from tests.unit._bot_supervisor_fakes import hold_drop, restore_drop
from tests.unit.test_bot_delete_refund_stall import BALANCE, BUDGET, CLEANUP, StallRig
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    COOLDOWN,
    OTHER,
    STOPPED_TITLE,
    Calls,
    Failing,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Swallow,
    turn,
)

ORDER = "ord-1"
QUICK = 5.0
WAIT = 10.0
SWEEP_TITLE = "계좌 정지 — 주문 정리 결과"
AGAIN = "다시 삭제하세요"
STALLED_LINE = "삭제가 멈춤 — 다시 삭제하세요"


class OrderRig(StallRig):
    """멈춘 삭제의 틀에 증권사의 답과 환수의 기록과 붙든 자리의 놓기를 더한다."""

    def __init__(self, db: Database, tmp_path: Path) -> None:
        super().__init__(db, tmp_path)
        self.accepts = True
        self.flying: dict[str, int] = {}
        self.most = 0
        self.refunds: list[list[str]] = []
        self.steps: list[Step] = []
        self.releases: list[Callable[[], None]] = []
        self.asked: list[asyncio.Future[Any]] = []
        self.open_orders = self.tracker.get_open_orders

    async def setup(self, **kwargs: Any) -> None:
        await super().setup(**kwargs)
        self.watch(self.treasury)

    def watch(self, treasury: Treasury) -> None:
        """환수가 불린 그 자리에서 추적기에 열린 그 봇의 주문을 적는다."""
        release = treasury.release_budget

        async def seen(bot_id: str) -> float:
            self.refunds.append(await self.left(bot_id))
            return await release(bot_id)

        treasury.release_budget = seen  # type: ignore[method-assign]

    async def left(self, bot_id: str = BOT) -> list[str]:
        records = await self.open_orders(ACCT)
        return [r.order_id for r in records if r.bot_id == bot_id]

    async def _cancel(self, event: OrderCancelEvent) -> None:
        order_id = event.order_id
        self.cancel_seen.append(order_id)
        self.flying[order_id] = self.flying.get(order_id, 0) + 1
        self.most = max(self.most, self.flying[order_id])
        try:
            if self.cancel_gate is not None:
                await self.cancel_gate.wait()
            if self.accepts:
                await self.tracker.mark_terminal(order_id, "cancelled")
        finally:
            self.flying[order_id] -= 1

    async def funded(self, *orders: str) -> None:
        await self.create()
        await self.treasury.allocate(BOT, BUDGET)
        for order_id in orders:
            await self.seed(order_id)
        self.watch_steps()

    def watch_steps(self) -> None:
        executor = self.manager._executors[BOT]
        run_step = executor.run_step

        def stepped(step: Step, effects: tuple[Any, ...]) -> Any:
            self.steps.append(step)
            return run_step(step, effects)

        executor.run_step = stepped  # type: ignore[method-assign]

    def ask_delete(self) -> asyncio.Future[Any]:
        made = asyncio.ensure_future(self.manager.delete_bot(BOT))
        self.asked.append(made)
        return made

    async def delete(self) -> Any:
        return await asyncio.wait_for(self.ask_delete(), QUICK)

    async def refused_delete(self) -> None:
        with pytest.raises(BotStateConflict, match=AGAIN):
            await self.delete()

    async def mark(self, status: str, order_id: str = ORDER) -> None:
        await self.db.execute(
            "UPDATE order_tracker SET status = ? WHERE order_id = ?",
            (status, order_id),
        )

    async def shown(self) -> str:
        row = await self.db.fetch_one("SELECT status FROM bots WHERE bot_id=?", (BOT,))
        assert row is not None
        return str(row["status"])

    async def assert_stalled(self) -> None:
        """환수도 저장도 없이 멈췄고 예산과 봇이 남았다."""
        assert self.refunds == []
        assert self.sup().state.stage is Stage.DELETE_STALLED
        assert self.manager.get_bot(BOT) is not None
        assert await self.shown() != BotStatus.DELETED.value
        budget = self.treasury.get_budget(BOT)
        assert budget is not None and budget.allocated == pytest.approx(BUDGET)
        assert self.treasury.unallocated == pytest.approx(BALANCE - BUDGET)

    async def assert_deleted(self) -> None:
        """환수까지 끝났고 환수가 불린 자리마다 열린 주문이 없었다."""
        assert self.manager.get_bot(BOT) is None
        assert await self.shown() == BotStatus.DELETED.value
        assert self.treasury.get_budget(BOT) is None
        assert self.treasury.unallocated == pytest.approx(BALANCE)
        assert self.refunds != [] and all(left == [] for left in self.refunds)

    async def abandoned(self) -> list[asyncio.Task[Any]]:
        return list(self.manager._executors[BOT].orphans)

    async def sweep(self) -> str:
        """계좌 정지의 정리를 끝까지 돌리고 그 알림의 본문을 낸다."""
        event = AccountSuspendedEvent(account_id=ACCT, reason="t", suspended_by="t")
        await asyncio.wait_for(self.bus.publish(event), QUICK)
        await until(
            lambda: (
                self.notes(SWEEP_TITLE) != []
                and self.manager._suspension_cleanups == {}
            ),
            seconds=WAIT,
        )
        return self.notes(SWEEP_TITLE)[-1].message

    async def close(self) -> None:
        self.accepts = False
        for release in self.releases:
            release()
        try:
            await super().close()
        finally:
            for asked in self.asked:
                asked.cancel()
            await asyncio.gather(*self.asked, return_exceptions=True)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[OrderRig]:
    database = Database(str(tmp_path / "orders.db"))
    await database.connect()
    made = OrderRig(database, tmp_path)
    try:
        await made.setup()
        made.wire()
        yield made
    finally:
        await made.close()


def _hold_recheck(rig: OrderRig) -> asyncio.Event:
    """취소 앞의 첫 재확인 조회를 붙든다. 놓는 사건을 낸다."""
    gate, original = asyncio.Event(), rig.tracker.get
    held: list[str] = []

    async def slow(order_id: str) -> Any:
        if not held:
            held.append(order_id)
            await gate.wait()
        return await original(order_id)

    rig.tracker.get = slow  # type: ignore[method-assign]
    rig.releases.append(gate.set)
    return gate


async def _cancel_step_overruns(rig: OrderRig) -> asyncio.Future[Any]:
    """삭제를 띄우고 취소 단계가 붙들린 채 그 기한을 넘긴다."""
    deleting = rig.ask_delete()
    await until(
        lambda: (
            rig.sup().state.step is DeleteStep.CANCEL_ORDERS
            and ORDER in rig.manager._cancelling_order_ids
            and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
        ),
        seconds=WAIT,
    )
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    return deleting


async def _finish(tasks: list[asyncio.Task[Any]]) -> None:
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), WAIT)


# ── A, G: 열린 주문이 남은 삭제 ──


@pytest.mark.parametrize("status", ["open", "partially_filled"])
async def test_a_a_refused_cancel_keeps_the_budget_and_stalls(
    rig: OrderRig, status: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="ante.bot.executor")
    await rig.funded(ORDER)
    await rig.mark(status)
    rig.accepts = False
    await rig.refused_delete()
    await rig.assert_stalled()
    assert await rig.left() == [ORDER]
    (note,) = rig.notes(CLEANUP)
    assert note.message.splitlines() == [
        f"봇 `{BOT}`",
        "미체결 주문 취소: 0건 (실패 1건, 조회 실패 0건, 미완 0건)",
        "정리 단계 실패: 1건",
        STALLED_LINE,
    ]
    causes = [str(r.exc_info[1]) for r in caplog.records if r.exc_info]
    assert any(ORDER in cause for cause in causes)


async def test_a_a_skipped_order_keeps_the_budget_and_stalls(rig: OrderRig) -> None:
    await rig.funded(ORDER)
    other = asyncio.Event()
    other.set()
    rig.manager._cancelling_order_ids[ORDER] = other
    await rig.refused_delete()
    await rig.assert_stalled()
    assert rig.cancel_seen == []
    assert "건너뜀 1건" in rig.notes(CLEANUP)[0].message
    del rig.manager._cancelling_order_ids[ORDER]
    await rig.delete()
    await rig.assert_deleted()


async def test_a_a_filled_order_not_applied_yet_stalls_until_it_is_applied(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    await rig.refused_delete()
    await rig.assert_stalled()
    await rig.mark("filled")
    await rig.delete()
    await rig.assert_deleted()
    assert rig.cancel_seen == [ORDER]


@pytest.mark.parametrize("missing", ["budget", "treasury"])
async def test_a_a_bot_without_a_budget_stalls_too(rig: OrderRig, missing: str) -> None:
    if missing == "treasury":
        rig.manager._treasury_manager = None
    await rig.create()
    await rig.seed(ORDER)
    rig.accepts = False
    await rig.refused_delete()
    assert rig.sup().state.stage is Stage.DELETE_STALLED
    assert await rig.shown() != BotStatus.DELETED.value
    assert rig.refunds == []
    rig.accepts = True
    await rig.delete()
    assert rig.manager.get_bot(BOT) is None
    assert await rig.left() == []


async def test_a_ipc_and_approval_answer_the_state_conflict(rig: OrderRig) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    reply = await rig.send("bot.remove", bot_id=BOT)
    assert rig.code(reply) == "BOT_STATE_CONFLICT"
    assert AGAIN in reply["error"]["message"]
    with pytest.raises(BotStateConflict, match=AGAIN):
        await rig.exec("bot_delete", bot_id=BOT)
    await rig.assert_stalled()
    rig.accepts = True
    again = await rig.send("bot.remove", bot_id=BOT)
    assert again["status"] == "ok"
    await rig.assert_deleted()


async def test_the_open_order_of_another_bot_does_not_stall(rig: OrderRig) -> None:
    await rig.funded()
    await rig.create(bot_id=OTHER)
    await rig.seed("ord-other", OTHER)
    await rig.delete()
    await rig.assert_deleted()
    assert await rig.left(OTHER) == ["ord-other"]
    assert rig.notes(CLEANUP) == []


@pytest.mark.parametrize("first", ["own", "other"])
async def test_its_own_order_among_those_of_another_bot_stalls(
    rig: OrderRig, first: str
) -> None:
    await rig.funded(ORDER)
    await rig.create(bot_id=OTHER)
    await rig.seed("ord-other", OTHER)
    rows = [ORDER, "ord-other"] if first == "own" else ["ord-other", ORDER]
    for at, order_id in enumerate(rows):
        await rig.db.execute(
            "UPDATE order_tracker SET submitted_at = ? WHERE order_id = ?",
            (f"2026-01-01T00:00:0{at}+00:00", order_id),
        )
    assert [r.order_id for r in await rig.open_orders(ACCT)] == rows
    rig.accepts = False
    await rig.refused_delete()
    await rig.assert_stalled()
    assert rig.cancel_seen == [ORDER]
    assert await rig.left() == [ORDER] and await rig.left(OTHER) == ["ord-other"]
    rig.accepts = True
    await rig.delete()
    await rig.assert_deleted()
    assert await rig.left(OTHER) == ["ord-other"]


async def test_a_bot_without_tracked_orders_is_deleted_as_before(
    rig: OrderRig,
) -> None:
    await rig.funded()
    cleanup = await rig.delete()
    await rig.assert_deleted()
    assert (cleanup.cancelled, cleanup.failed) == (0, 0)
    assert rig.notes(CLEANUP) == []


# ── B: 환수 앞의 조회 실패 ──


async def test_b_a_failed_lookup_before_the_refund_stalls(rig: OrderRig) -> None:
    await rig.funded()
    calls: list[str] = []

    async def second_fails(account_id: str) -> Any:
        calls.append(account_id)
        if len(calls) == 2:
            raise RuntimeError("조회 실패")
        return await rig.open_orders(account_id)

    rig.tracker.get_open_orders = second_fails  # type: ignore[method-assign]
    await rig.refused_delete()
    await rig.assert_stalled()
    assert calls == [ACCT, ACCT]
    await rig.delete()
    await rig.assert_deleted()


# ── C: 실패한 취소의 주문이 환수 앞에는 닫혔다 ──


async def test_c_an_order_closed_before_the_refund_does_not_stall(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    original, reads = rig.tracker.get, []

    async def closes_after(order_id: str) -> Any:
        record = await original(order_id)
        reads.append(order_id)
        if len(reads) == 2:
            await rig.mark("filled")
        return record

    rig.tracker.get = closes_after  # type: ignore[method-assign]
    cleanup = await rig.delete()
    await rig.assert_deleted()
    assert (cleanup.cancelled, cleanup.failed) == (0, 1)
    (note,) = rig.notes(CLEANUP)
    assert STALLED_LINE not in note.message


# ── D, E: 다시 삭제 ──


async def test_d_delete_again_runs_the_whole_plan(rig: OrderRig) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    await rig.refused_delete()
    assert rig.steps == list(DELETE_PLAN)
    rig.accepts = True
    cleanup = await rig.delete()
    assert rig.steps == [*DELETE_PLAN, *DELETE_PLAN]
    assert rig.cancel_seen == [ORDER, ORDER]
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    await rig.assert_deleted()


async def test_d_delete_again_starts_from_the_drop(rig: OrderRig) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    await rig.refused_delete()
    bot = rig.manager._bots[BOT]
    bot._ctx.cancel_order("ord-held", "대기 액션")
    rig.accepts = True
    cleanup = await rig.delete()
    assert (cleanup.cancelled, cleanup.failed) == (1, 0)
    assert bot._ctx._pending_actions == []
    await rig.assert_deleted()


async def test_e_a_refused_cancel_again_stalls_again_and_does_not_repeat(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    await rig.refused_delete()
    await rig.refused_delete()
    await rig.assert_stalled()
    assert len(rig.stalled_notes()) == 2
    assert rig.cancel_seen == [ORDER, ORDER]
    await asyncio.wait_for(rig.sup().join(), QUICK)
    await turn()
    assert rig.clock.sleepers == []
    assert rig.cancel_seen == [ORDER, ORDER]
    assert rig.steps == [*DELETE_PLAN, *DELETE_PLAN]


@pytest.mark.deadline_fact("step", "취소 단계가 기한을 넘기는 삭제와 다시 삭제다")
async def test_e_delete_again_answers_within_the_step_deadlines(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    rig.cancel_gate = asyncio.Event()
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(await _cancel_step_overruns(rig), QUICK)
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(await _cancel_step_overruns(rig), QUICK)
    await rig.assert_stalled()
    assert rig.cancel_seen == [ORDER]
    assert rig.steps == [*DELETE_PLAN, *DELETE_PLAN]
    assert rig.clock.live(STEP_DEADLINE_SECONDS) == 0


# ── 불변식: 기한을 넘긴 취소 단계 ──


@pytest.mark.deadline_fact("step", "취소 단계가 기한을 넘기는 삭제다")
@pytest.mark.parametrize("sweep", ["before", "after", "none"])
async def test_an_unfinished_cancel_keeps_the_budget_until_the_order_closes(
    rig: OrderRig, sweep: str
) -> None:
    """4행: 계좌 정지의 알림은 그때 남아 있던 주문을 남긴 것으로 적는다."""
    await rig.funded(ORDER)
    gate = _hold_recheck(rig)
    said: list[str] = []
    deleting = rig.ask_delete()
    await until(
        lambda: (
            ORDER in rig.manager._cancelling_order_ids
            and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
        ),
        seconds=WAIT,
    )
    if sweep == "before":
        said.append(await rig.sweep())
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(deleting, QUICK)
    await rig.assert_stalled()
    assert rig.cancel_seen == [] and await rig.left() == [ORDER]
    assert "미완 1건" in rig.notes(CLEANUP)[0].message
    if sweep == "after":
        said.append(await rig.sweep())
    assert all("취소하지 않고 남긴 열린 주문: 1건" in text for text in said)
    late = await rig.abandoned()
    assert len(late) == 1
    gate.set()
    await _finish(late)
    assert await rig.left() == [] and rig.cancel_seen == [ORDER]
    await rig.assert_stalled()
    await rig.delete()
    await rig.assert_deleted()
    assert rig.cancel_seen == [ORDER]


@pytest.mark.deadline_fact("step", "취소 단계가 기한을 넘기는 삭제다")
async def test_a_cancel_that_fails_in_the_end_keeps_the_budget(rig: OrderRig) -> None:
    await rig.funded(ORDER)
    rig.cancel_gate = asyncio.Event()
    rig.accepts = False
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(await _cancel_step_overruns(rig), QUICK)
    late = await rig.abandoned()
    rig.cancel_gate.set()
    await _finish(late)
    assert await rig.left() == [ORDER]
    await rig.assert_stalled()
    rig.accepts = True
    await rig.delete()
    await rig.assert_deleted()
    assert rig.cancel_seen == [ORDER, ORDER]


@pytest.mark.deadline_fact("step", "취소 단계가 기한을 넘기는 삭제와 다시 삭제다")
async def test_the_same_order_never_has_two_cancels_at_once(rig: OrderRig) -> None:
    await rig.funded(ORDER)
    rig.cancel_gate = asyncio.Event()
    rig.accepts = False
    for _ in range(3):
        with pytest.raises(BotStateConflict, match=AGAIN):
            await asyncio.wait_for(await _cancel_step_overruns(rig), QUICK)
    late = await rig.abandoned()
    assert len(late) == 3 and rig.cancel_seen == [ORDER]
    rig.cancel_gate.set()
    await _finish(late)
    assert rig.cancel_seen == [ORDER, ORDER]
    assert rig.most == 1
    await rig.assert_stalled()


@pytest.mark.deadline_fact("step", "취소 단계가 기한을 넘기는 삭제다")
async def test_f_a_stalled_delete_keeps_the_budget_over_a_restart(
    rig: OrderRig,
) -> None:
    """F: 다음 기동은 삭제를 처음 단계부터 잇고, 주문이 남으면 다시 멈춘다."""
    await rig.funded(ORDER)
    _hold_recheck(rig)
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(await _cancel_step_overruns(rig), QUICK)
    late = await rig.abandoned()
    await rig.shut()
    await _finish(late)
    assert rig.cancel_seen == [] and await rig.left() == [ORDER]
    rig.accepts = False
    await _boot(rig)
    await until(lambda: rig.sup().state.stage is Stage.DELETE_STALLED, seconds=WAIT)
    await rig.assert_stalled()
    assert rig.cancel_seen == [ORDER]
    assert len(rig.stalled_notes()) == 2
    await rig.shut()
    rig.accepts = True
    await _boot(rig)
    await until(lambda: rig.manager.get_bot(BOT) is None, seconds=WAIT)
    await rig.assert_deleted()
    assert rig.cancel_seen == [ORDER, ORDER]


async def _boot(rig: OrderRig) -> None:
    """같은 DB 위에 새 Treasury와 새 관리자를 세워 봇을 복원한다."""
    treasury = Treasury(
        db=rig.db, eventbus=rig.bus, account_id=ACCT, order_tracker=rig.tracker
    )
    await treasury.initialize()
    rig.treasury = treasury
    rig.treasuries._treasuries[ACCT] = treasury
    rig.watch(treasury)

    def context(config: Any) -> StrategyContext:
        return StrategyContext(
            bot_id=config.bot_id,
            data_provider=FakeDataProvider(),
            portfolio=FakePortfolioView(),
            order_view=FakeOrderView(),
        )

    rig.manager = rig.make(context_factory=SimpleNamespace(create=context))
    await rig.manager.initialize()
    assert await rig.manager.restore_bots() == 1
    rig.wire()


# ── 환수가 도는 그 밖의 길 ──


async def test_path_a_delete_that_joins_a_stop_keeps_the_budget(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    await rig.start()
    rig.accepts = False
    rig.cancel_gate = asyncio.Event()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    rig.asked.append(stopping)
    await until(lambda: rig.cancel_seen == [ORDER], seconds=WAIT)
    deleting = rig.ask_delete()
    await until(lambda: len(rig.sup().state.waiters) == 2, seconds=WAIT)
    assert rig.sup().state.stage is Stage.STOPPING
    rig.cancel_gate.set()
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(deleting, QUICK)
    assert (await asyncio.wait_for(stopping, QUICK)).failed == 1
    await rig.assert_stalled()
    assert await rig.left() == [ORDER]
    rig.accepts = True
    await rig.delete()
    await rig.assert_deleted()


async def test_path_a_delete_while_waiting_to_restart_keeps_the_budget(
    rig: OrderRig,
) -> None:
    await rig.create(Failing)
    await rig.treasury.allocate(BOT, BUDGET)
    await rig.seed(ORDER)
    await asyncio.wait_for(rig.manager.start_bot(BOT), QUICK)
    await until(lambda: rig.clock.live(COOLDOWN) == 1, seconds=WAIT)
    assert rig.sup().state.stage is Stage.RESTART_WAIT
    rig.accepts = False
    await rig.refused_delete()
    await rig.assert_stalled()
    assert await rig.left() == [ORDER]
    rig.accepts = True
    await rig.delete()
    await rig.assert_deleted()


async def test_path_a_boot_delete_with_a_broken_config_keeps_the_budget(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    await rig.refused_delete()
    await rig.shut()
    await rig.db.execute("UPDATE bots SET config_json = 'not json'")
    await _boot(rig)
    await until(lambda: rig.sup().state.stage is Stage.DELETE_STALLED, seconds=WAIT)
    await rig.assert_stalled()
    assert rig.cancel_seen == [ORDER, ORDER] and await rig.left() == [ORDER]
    rig.accepts = True
    await rig.delete()
    await rig.assert_deleted()


@pytest.mark.deadline_fact("step", "삭제의 저장 단계가 기한을 넘기는 칸이다")
async def test_path_a_late_end_of_the_save_step_keeps_the_budget(
    rig: OrderRig,
) -> None:
    await rig.funded(ORDER)
    rig.accepts = False
    gate = asyncio.Event()
    rig.releases.append(gate.set)
    calls: list[str] = []

    async def second_waits(account_id: str) -> Any:
        calls.append(account_id)
        if len(calls) == 2:
            await gate.wait()
        return await rig.open_orders(account_id)

    rig.tracker.get_open_orders = second_waits  # type: ignore[method-assign]
    deleting = rig.ask_delete()
    await until(
        lambda: len(calls) == 2 and rig.clock.live(STEP_DEADLINE_SECONDS) == 1,
        seconds=WAIT,
    )
    assert rig.sup().state.step is DeleteStep.SAVE
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    with pytest.raises(BotStateConflict, match=AGAIN):
        await asyncio.wait_for(deleting, QUICK)
    late = await rig.abandoned()
    assert len(late) == 1
    gate.set()
    await _finish(late)
    await rig.assert_stalled()
    assert await rig.left() == [ORDER]
    rig.accepts = True
    await rig.delete()
    await rig.assert_deleted()


# ── H, I: 버려진 액션 버림의 늦은 결과 ──


def _hold_drops(rig: OrderRig) -> list[asyncio.Event]:
    """버림을 부를 때마다 관문 하나에 묶고, 열리면 예외로 끝낸다. 부른 차례로 낸다."""
    gates: list[asyncio.Event] = []
    executor = rig.manager._executors[BOT]

    async def fails_late() -> None:
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()
        if gate is gates[0]:
            raise RuntimeError("늦은 버림의 가짜 결함")

    def restore() -> None:
        restore_drop(executor)
        for gate in gates:
            gate.set()

    hold_drop(executor, fails_late)
    rig.releases.append(restore)
    return gates


def _stopped_note(cancelled: int) -> str:
    return f"봇 `{BOT}` 중지 완료\n미체결 주문 취소: {cancelled}건 (실패 0건)"


async def _stop_with_drop_overrun(
    rig: OrderRig, gates: list[asyncio.Event]
) -> asyncio.Future[Any]:
    """정지를 띄우고 액션 버림의 단계가 붙들린 채 그 기한을 넘긴다."""
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    rig.asked.append(stopping)
    await until(
        lambda: len(gates) == 1 and rig.clock.live(STEP_DEADLINE_SECONDS) == 1,
        seconds=WAIT,
    )
    assert rig.sup().state.step is StopStep.DROP_ACTIONS
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    return stopping


@pytest.mark.deadline_fact("step", "정지의 액션 버림 단계가 기한을 넘기는 칸이다")
async def test_h_a_late_step_is_not_in_the_next_stop(rig: OrderRig) -> None:
    await rig.create()
    await rig.start()
    gates = _hold_drops(rig)
    first = await asyncio.wait_for(await _stop_with_drop_overrun(rig, gates), QUICK)
    assert first == StopCleanup(incomplete=1)
    await rig.start()
    second = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    rig.asked.append(second)
    await until(lambda: len(gates) == 2, seconds=WAIT)
    late = await rig.abandoned()
    gates[0].set()
    await _finish(late)
    assert rig.sup().state.step is StopStep.DROP_ACTIONS
    gates[1].set()
    done = await asyncio.wait_for(second, QUICK)
    assert done == StopCleanup()
    assert rig.notes(STOPPED_TITLE)[-1].message == _stopped_note(0)


@pytest.mark.deadline_fact("step", "정지의 액션 버림 단계가 기한을 넘기는 칸이다")
async def test_i_a_late_step_adds_nothing_to_its_own_stop(rig: OrderRig) -> None:
    await rig.create()
    await rig.start()
    await rig.seed(ORDER)
    rig.cancel_gate = asyncio.Event()
    gates = _hold_drops(rig)
    stopping = await _stop_with_drop_overrun(rig, gates)
    await until(lambda: rig.cancel_seen == [ORDER], seconds=WAIT)
    late = await rig.abandoned()
    gates[0].set()
    await _finish(late)
    assert not stopping.done()
    rig.cancel_gate.set()
    done = await asyncio.wait_for(stopping, QUICK)
    assert done == StopCleanup(cancelled=1, incomplete=1)
    assert rig.notes(STOPPED_TITLE)[-1].message == _stopped_note(1)
