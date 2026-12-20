"""봇 감독자(``ante.bot.supervisor``)의 구조와 사례 (#3572 첫 조각).

(a) 큐는 들어온 순서 (b) 낡은 타이머의 사건은 전이 함수에 닿지 않는다 (c) 막는 수 —
정지·삭제의 의도, 계좌 정지, 종료를 넣는 호출이 돌아오기 전에 올라가고 그 걸음의
효과를 모두 넘긴 뒤에 내려간다 (d) 재진입의 의도는 답을 기다리지 않는다 (e) 단계의
예외는 실패의 끝 (f) 기한이 지난 단계는 실행기의 훅으로 (g) 감독자의 죽음 — 닫힌 채
멈춤 (h) 모든 대기자는 정확히 한 번 답을 받는다.

배선이 없다. 가짜 실행기, 가짜 sleep, ``asyncio`` 의 차례 넘김만 쓴다(실제 시간 없음).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

import ante.bot.supervisor as supervisor_module
from ante.bot.lifecycle import (
    BOT_NOT_FOUND,
    BOT_STATE_CONFLICT,
    SERVICE_UNAVAILABLE,
    AccountResumed,
    AccountSuspended,
    CloseGate,
    DeleteStep,
    Desired,
    Effect,
    Event,
    Intent,
    IntentReason,
    Outcome,
    Policy,
    Publish,
    PublishKind,
    Reason,
    Reply,
    RestartCountReset,
    RestartDue,
    RunEnd,
    RunEnded,
    Saved,
    Shutdown,
    Stage,
    StartRun,
    StepEnded,
    StopStep,
    Tally,
    TimerKind,
    Transition,
    is_deleting,
    restore,
)
from ante.bot.lifecycle import Deadline as DeadlineEvent
from ante.bot.supervisor import EDIT_DEADLINE, BotSupervisor, in_supervisor
from tests.unit._bot_supervisor_fakes import (
    FAIL_CODE,
    FakeExecutor,
    FakeTimers,
    Recorder,
    Rig,
    drain,
    make_rig,
    settle,
    shut,
)

SAVED_STOP = Saved(Desired.STOP, Reason.COMMAND, never_ran=True)
POLICY = Policy(2, True)


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    made = make_rig(SAVED_STOP, POLICY)
    made.sup.start()
    yield made
    await shut(made)


def intent(desired: Desired, rid: str | None = None) -> Intent:
    return Intent(desired, IntentReason.COMMAND, rid)


async def running(rig: Rig, check: bool = True) -> None:
    rig.sup.put(intent(Desired.RUN, "r0"))
    await drain(rig.sup)
    if check:
        assert rig.sup.state.stage is Stage.RUNNING


async def until_queued(rig: Rig) -> None:
    """발화한 타이머의 사건이 큐에 들 때까지 차례를 넘긴다(감독자가 꺼내기 전)."""
    for _ in range(20):
        if rig.sup._queue.qsize():
            return
        await asyncio.sleep(0)
    raise AssertionError("타이머의 사건이 큐에 들지 않았다")


async def stopping_at_expire(rig: Rig) -> None:
    await running(rig)
    rig.sup.put(intent(Desired.STOP))
    await drain(rig.sup)
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    assert rig.sup.state.step is StopStep.EXPIRE_STOPS


async def test_a_queued_restart_due_reaches_step_before_later_intent(
    rig: Rig,
) -> None:
    await running(rig)
    rig.sup.put(RunEnded(1, RunEnd.EXCEPTION))
    await drain(rig.sup)
    assert rig.sup.state.stage is Stage.RESTART_WAIT
    rig.timers.fire(rig.timers.latest(TimerKind.RESTART))
    await until_queued(rig)
    assert rig.sup._queue.qsize() == 1
    rig.sup.put(intent(Desired.STOP))
    assert rig.sup._queue.qsize() == 2
    await drain(rig.sup)
    first, second = rig.recorder.events[-2:]
    assert isinstance(first, RestartDue)
    assert isinstance(second, Intent)


async def test_b_cancelled_timer_never_reaches_step(rig: Rig) -> None:
    await running(rig)
    reset = rig.timers.latest(TimerKind.RESET)
    rig.sup.put(intent(Desired.STOP))
    await drain(rig.sup)
    seen = len(rig.recorder.events)
    rig.timers.fire(reset)
    await drain(rig.sup)
    assert len(rig.recorder.events) == seen


async def test_b_cancelled_and_replaced_timer_tasks_are_cancelled(rig: Rig) -> None:
    await running(rig)
    reset = rig.timers.latest(TimerKind.RESET)
    rig.sup.put(intent(Desired.STOP))
    await drain(rig.sup)
    assert reset in rig.timers.cancelled
    deadline = rig.timers.latest(TimerKind.DEADLINE)
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    assert deadline in rig.timers.cancelled
    assert rig.timers.latest(TimerKind.DEADLINE) not in rig.timers.cancelled


async def test_b_timer_queued_behind_its_cancel_never_reaches_step(rig: Rig) -> None:
    await running(rig)
    reset = rig.timers.latest(TimerKind.RESET)
    rig.sup.put(intent(Desired.STOP))
    rig.timers.fire(reset)
    await drain(rig.sup)
    assert not any(isinstance(e, RestartCountReset) for e in rig.recorder.events)


async def test_b_replaced_deadline_never_reaches_step(rig: Rig) -> None:
    await running(rig)
    rig.sup.put(intent(Desired.STOP))
    await drain(rig.sup)
    old = rig.timers.latest(TimerKind.DEADLINE)
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    new = rig.timers.latest(TimerKind.DEADLINE)
    assert new != old
    seen = len(rig.recorder.events)
    rig.timers.fire(old)
    await drain(rig.sup)
    assert len(rig.recorder.events) == seen
    entry = rig.sup.state.entry
    rig.timers.fire(new)
    await drain(rig.sup)
    assert rig.recorder.events[seen:] == [DeadlineEvent(StopStep.EXPIRE_STOPS, entry)]


@pytest.mark.parametrize(
    "event",
    [
        intent(Desired.STOP, "s"),
        intent(Desired.DELETE, "d"),
        AccountSuspended(),
        Shutdown(),
    ],
    ids=["stop", "delete", "account_suspended", "shutdown"],
)
async def test_c_blocking_is_up_before_the_caller_awaits_until_effects_are_handed(
    rig: Rig, event: Intent | AccountSuspended | Shutdown
) -> None:
    seen: list[bool] = []

    async def hook(effect: Effect) -> None:
        if isinstance(effect, CloseGate):
            seen.append(rig.sup.blocking)

    rig.executor.hook = hook
    await running(rig)
    assert not rig.sup.blocking
    rig.sup.put(event)
    assert rig.sup.blocking
    await drain(rig.sup)
    assert seen == [True]
    assert not rig.sup.blocking
    assert CloseGate(1) in rig.executor.handed


async def test_c_run_intent_does_not_block(rig: Rig) -> None:
    rig.sup.put(intent(Desired.RUN))
    assert not rig.sup.blocking
    await drain(rig.sup)
    assert not rig.sup.blocking


async def test_c_blocking_covers_the_run_opened_by_a_queued_restart(rig: Rig) -> None:
    seen: list[tuple[Effect, bool]] = []

    async def hook(effect: Effect) -> None:
        if isinstance(effect, StartRun | CloseGate):
            seen.append((effect, rig.sup.blocking))

    await running(rig)
    rig.sup.put(RunEnded(1, RunEnd.EXCEPTION))
    await drain(rig.sup)
    rig.executor.hook = hook
    rig.timers.fire(rig.timers.latest(TimerKind.RESTART))
    await until_queued(rig)
    rig.sup.put(intent(Desired.STOP))
    assert rig.sup.blocking
    await drain(rig.sup)
    assert seen == [(StartRun(2), True), (CloseGate(2), True)]
    assert not rig.sup.blocking


async def test_d_reentrant_intent_from_a_publish_does_not_deadlock(rig: Rig) -> None:
    results: list[object] = []

    async def hook(effect: Effect) -> None:
        if effect == Publish(PublishKind.STARTED):
            try:
                results.append(
                    await asyncio.wait_for(
                        rig.sup.ask(Desired.STOP, IntentReason.RULE_ENGINE), 2.0
                    )
                )
            except TimeoutError:
                results.append("timeout")

    rig.executor.hook = hook
    await running(rig, check=False)
    assert results == [None]
    assert rig.sup.state.stage is Stage.STOPPING
    assert rig.recorder.events[-1] == Intent(
        Desired.STOP, IntentReason.RULE_ENGINE, None
    )


async def test_d_outside_ask_waits_for_the_reply(rig: Rig) -> None:
    reply = await asyncio.wait_for(rig.sup.ask(Desired.RUN, IntentReason.COMMAND), 2.0)
    assert reply is not None
    assert reply.ok


async def test_e_step_exception_ends_the_step_as_failed(rig: Rig) -> None:
    await stopping_at_expire(rig)
    entry = rig.sup.state.entry
    (fake,) = rig.executor.pending_steps()
    assert fake.step is StopStep.EXPIRE_STOPS
    fake.result.set_exception(RuntimeError("단계의 가짜 실패"))
    await drain(rig.sup)
    assert (
        StepEnded(StopStep.EXPIRE_STOPS, entry, Outcome.FAILED, Tally())
        in rig.recorder.events
    )


async def test_f_overdue_step_goes_to_the_hook_and_its_late_end_is_ignored(
    rig: Rig,
) -> None:
    await stopping_at_expire(rig)
    entry = rig.sup.state.entry
    (fake,) = rig.executor.pending_steps()
    rig.timers.fire(rig.timers.latest(TimerKind.DEADLINE))
    await drain(rig.sup)
    assert rig.sup.state.step is StopStep.CANCEL_ORDERS
    assert len(rig.executor.abandoned) == 1
    step_, task = rig.executor.abandoned[0]
    assert step_ is StopStep.EXPIRE_STOPS
    assert task is fake.task
    assert not task.done()
    state = rig.sup.state
    handed = len(rig.executor.handed)
    fake.result.set_result((Outcome.OK, Tally(cancelled=1)))
    await drain(rig.sup)
    before, event, result = rig.recorder.calls[-1]
    assert event == StepEnded(StopStep.EXPIRE_STOPS, entry, Outcome.OK, Tally(1))
    assert result == (before, ())
    assert rig.sup.state == state
    assert len(rig.executor.handed) == handed


async def test_g_death_fails_closed_once_and_answers_each_waiter(rig: Rig) -> None:
    rig.executor.code = "EXECUTOR_GIVEN"

    def is_delete(e: Event) -> bool:
        return isinstance(e, Intent) and e.desired is Desired.DELETE

    rig.recorder.raise_on = is_delete
    await running(rig)
    stop = rig.sup.put(intent(Desired.STOP, "s1"))
    await drain(rig.sup)
    assert stop is not None and not stop.done()
    delete = rig.sup.put(intent(Desired.DELETE, "d1"))
    await drain(rig.sup)
    assert rig.executor.fail_closed_calls == 1
    assert delete is not None
    assert stop.result() == Reply("s1", False, None, "EXECUTOR_GIVEN")
    assert delete.result() == Reply("d1", False, None, "EXECUTOR_GIVEN")
    assert rig.sup.blocking
    late = rig.sup.put(intent(Desired.RUN, "r9"))
    assert late is not None
    assert late.result() == Reply("r9", False, None, "EXECUTOR_GIVEN")
    asked = await asyncio.wait_for(rig.sup.ask(Desired.STOP, IntentReason.COMMAND), 2)
    assert asked is not None
    assert (asked.ok, asked.code) == (False, "EXECUTOR_GIVEN")
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    assert rig.executor.fail_closed_calls == 1
    assert rig.sup.blocking


async def test_g_death_without_waiters_still_fails_closed(rig: Rig) -> None:
    rig.recorder.raise_on = lambda e: isinstance(e, RunEnded)
    await running(rig)
    rig.sup.put(RunEnded(1, RunEnd.EXCEPTION))
    await drain(rig.sup)
    assert rig.executor.fail_closed_calls == 1
    assert rig.sup.blocking
    assert rig.executor.code == FAIL_CODE


async def test_g_death_abandons_the_step_in_flight_and_cancels_timers(
    rig: Rig,
) -> None:
    await stopping_at_expire(rig)
    (fake,) = rig.executor.pending_steps()
    deadline = rig.timers.latest(TimerKind.DEADLINE)
    rig.recorder.raise_on = lambda e: isinstance(e, AccountResumed)
    rig.sup.put(AccountResumed())
    await drain(rig.sup)
    assert rig.executor.fail_closed_calls == 1
    assert rig.executor.abandoned == [(StopStep.EXPIRE_STOPS, fake.task)]
    assert deadline in rig.timers.cancelled


async def test_h_every_waiter_is_answered_exactly_once_through_shutdown(
    rig: Rig,
) -> None:
    await running(rig)
    futures = {
        "s1": rig.sup.put(intent(Desired.STOP, "s1")),
        "r1": rig.sup.put(intent(Desired.RUN, "r1")),
    }
    await drain(rig.sup)
    futures["s2"] = rig.sup.put(intent(Desired.STOP, "s2"))
    rig.sup.put(Shutdown())
    await drain(rig.sup)
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    while rig.executor.pending_steps():
        rig.executor.pending_steps()[0].result.set_result((Outcome.OK, Tally()))
        await drain(rig.sup)
    assert rig.sup.state.stage is Stage.IDLE
    replies = [
        f
        for _, _, (_, effects) in rig.recorder.calls
        for f in effects
        if isinstance(f, Reply)
    ]
    for rid, future in futures.items():
        assert future is not None and future.done()
        assert future.result() in replies
        assert [r.request_id for r in replies].count(rid) == 1
    assert not futures["r1"].result().ok  # type: ignore[union-attr]
    assert futures["s1"].result().ok  # type: ignore[union-attr]


async def test_h_close_answers_the_waiters_left_once() -> None:
    made = make_rig(SAVED_STOP, POLICY)
    made.sup.start()
    made.sup.put(intent(Desired.RUN))
    await drain(made.sup)
    stop = made.sup.put(intent(Desired.STOP, "s1"))
    await drain(made.sup)
    assert stop is not None and not stop.done()
    made.timers.honor = True
    await made.sup.close()
    assert stop.done()
    assert made.sup.blocking
    assert not stop.result().ok
    after = made.sup.put(intent(Desired.RUN, "r2"))
    assert after is not None and after.done() and not after.result().ok
    await shut(made)


async def test_boot_hands_the_saved_delete_step_and_close_abandons_it() -> None:
    made = make_rig(Saved(Desired.DELETE, Reason.COMMAND, never_ran=False), POLICY)
    made.sup.start()
    await drain(made.sup)
    (fake,) = made.executor.pending_steps()
    assert fake.step is DeleteStep.EXPIRE_STOPS
    made.timers.honor = True
    await made.sup.close()
    assert made.executor.abandoned == [(DeleteStep.EXPIRE_STOPS, fake.task)]
    await settle(made)


async def test_3683_deleted_hook_runs_once_after_the_reply_is_handed() -> None:
    """삭제됨에 든 걸음의 효과와 답을 모두 넘긴 뒤 끝의 훅을 한 번 부른다(#3683)."""
    executor = FakeExecutor()
    timers = FakeTimers()
    seen: list[tuple[Stage, bool, int]] = []
    replies: dict[str, asyncio.Future[Reply] | None] = {}

    def deleted() -> None:
        first = replies.get("d1")
        seen.append(
            (
                made.sup.state.stage,
                first is not None and first.done(),
                len(executor.handed),
            )
        )

    sup = BotSupervisor(
        "bot-1",
        SAVED_STOP,
        POLICY,
        executor,
        sleep=timers.sleep,
        delay=timers.delay,
        transition=Recorder(),
        deleted=deleted,
    )
    made = Rig(sup, executor, timers, Recorder())
    sup.start()
    try:
        replies["d1"] = sup.put(intent(Desired.DELETE, "d1"))
        await drain(sup)
        while executor.pending_steps():
            assert seen == []
            executor.pending_steps()[0].result.set_result((Outcome.OK, Tally()))
            await drain(sup)
        assert sup.state.stage is Stage.DELETED
        assert seen == [(Stage.DELETED, True, len(executor.handed))]
        again = sup.put(intent(Desired.DELETE, "d2"))
        await drain(sup)
        assert again is not None and again.done()
        assert again.result().code == BOT_NOT_FOUND
        assert len(seen) == 1
    finally:
        await shut(made)


async def test_3683_raising_deleted_hook_fails_closed() -> None:
    """끝의 훅이 던지면 ``fail_closed`` 의 길로 닫힌다(루프가 조용히 죽지 않음)."""
    executor = FakeExecutor()
    timers = FakeTimers()

    def deleted() -> None:
        raise RuntimeError("훅의 가짜 결함")

    sup = BotSupervisor(
        "bot-1",
        SAVED_STOP,
        POLICY,
        executor,
        sleep=timers.sleep,
        delay=timers.delay,
        transition=Recorder(),
        deleted=deleted,
    )
    made = Rig(sup, executor, timers, Recorder())
    sup.start()
    try:
        sup.put(intent(Desired.DELETE, "d1"))
        await drain(sup)
        while executor.pending_steps():
            executor.pending_steps()[0].result.set_result((Outcome.OK, Tally()))
            await drain(sup)
        task = sup._task
        assert task is not None
        await asyncio.wait_for(asyncio.shield(task), 1)
        assert not task.cancelled() and task.exception() is None
        assert executor.fail_closed_calls == 1
        assert sup.blocking
        after = sup.put(intent(Desired.STOP, "s1"))
        assert after is not None and after.done()
        assert after.result().code == FAIL_CODE
    finally:
        await shut(made)


# ── 새 길의 API (#3592): 가라앉기, 편집, 처리한 의도의 수, 답의 자세한 것, 문맥 ──


class DetailedExecutor(FakeExecutor):
    def details(self) -> tuple[Any, ...]:
        return ("stop-1",)


async def test_settled_waits_for_the_blocking_event_and_leaving_stopping(
    rig: Rig,
) -> None:
    await running(rig)
    rig.sup.put(intent(Desired.STOP))
    waiter = asyncio.ensure_future(rig.sup.settled())
    await drain(rig.sup)
    assert rig.sup.state.stage is Stage.STOPPING
    assert not waiter.done()
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    while rig.executor.pending_steps():
        rig.executor.pending_steps()[0].result.set_result((Outcome.OK, Tally()))
        await drain(rig.sup)
    assert rig.sup.state.stage is Stage.IDLE
    assert waiter.done()
    await asyncio.wait_for(rig.sup.settled(), 1)


async def test_settled_is_released_by_close() -> None:
    made = make_rig(SAVED_STOP, POLICY)
    made.sup.start()
    await running(made)
    made.sup.put(intent(Desired.STOP))
    await drain(made.sup)
    waiter = asyncio.ensure_future(made.sup.settled())
    await drain(made.sup)
    assert not waiter.done()
    await shut(made)
    assert waiter.done()


async def test_edit_runs_only_at_rest_inside_the_step(rig: Rig) -> None:
    seen: list[Stage] = []

    async def fn() -> None:
        seen.append(rig.sup.state.stage)

    assert await asyncio.wait_for(rig.sup.edit(fn), 1) is None
    assert seen == [Stage.IDLE]
    await running(rig)
    assert await asyncio.wait_for(rig.sup.edit(fn), 1) == BOT_STATE_CONFLICT
    assert seen == [Stage.IDLE]


async def test_edit_error_goes_to_the_caller_and_the_supervisor_lives(
    rig: Rig,
) -> None:
    async def fn() -> None:
        raise ValueError("편집의 가짜 실패")

    with pytest.raises(ValueError):
        await asyncio.wait_for(rig.sup.edit(fn), 1)
    await running(rig)
    assert rig.executor.fail_closed_calls == 0


async def test_edit_after_close_gets_the_closed_code() -> None:
    made = make_rig(SAVED_STOP, POLICY)
    made.sup.start()
    await shut(made)

    async def fn() -> None:
        raise AssertionError("닫힌 감독자가 편집을 돌렸다")

    assert await made.sup.edit(fn) == SERVICE_UNAVAILABLE


async def test_handled_counts_intents_only(rig: Rig) -> None:
    assert rig.sup.handled == 0
    await running(rig)
    assert rig.sup.handled == 1
    rig.sup.put(RunEnded(1, RunEnd.EXCEPTION))
    await drain(rig.sup)
    assert rig.sup.handled == 1
    rig.sup.put(intent(Desired.STOP))
    rig.sup.put(intent(Desired.STOP))
    await drain(rig.sup)
    assert rig.sup.handled == 3


async def test_expected_run_after_a_queued_stop_is_superseded(rig: Rig) -> None:
    """기대값을 단 실행의 의도는 꺼낼 때 넘긴 의도의 수가 다르면 넘어가지 않는다."""
    mark = rig.sup.handled
    rig.sup.put(intent(Desired.STOP))
    run = rig.sup.put(intent(Desired.RUN, "r1"), expect=mark)
    assert run is not None
    reply = await asyncio.wait_for(run, 5)
    await drain(rig.sup)
    assert reply == Reply("r1", True, None, supervisor_module.SUPERSEDED)
    assert rig.sup.handled == mark + 1
    assert [type(e) for e in rig.recorder.events] == [Intent]
    assert rig.sup.state.stage is Stage.IDLE
    assert not rig.sup.blocking


async def test_expected_run_with_the_count_it_expects_reaches_step(rig: Rig) -> None:
    mark = rig.sup.handled
    reply = await asyncio.wait_for(
        rig.sup.ask(Desired.RUN, IntentReason.COMMAND, expect=mark), 5
    )
    assert reply is not None and reply.ok and reply.code is None
    assert rig.sup.handled == mark + 1
    assert rig.sup.state.stage is Stage.RUNNING


async def test_reply_with_a_tally_carries_the_executor_details() -> None:
    made = make_rig(SAVED_STOP, POLICY, DetailedExecutor())
    made.sup.start()
    run = made.sup.put(intent(Desired.RUN, "r1"))
    await drain(made.sup)
    assert run is not None and run.result().details == ()
    stop = made.sup.put(intent(Desired.STOP, "s1"))
    await drain(made.sup)
    made.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(made.sup)
    while made.executor.pending_steps():
        made.executor.pending_steps()[0].result.set_result((Outcome.OK, Tally()))
        await drain(made.sup)
    assert stop is not None
    assert stop.result() == Reply("s1", True, Tally(), None, ("stop-1",))
    await shut(made)


async def test_in_supervisor_is_true_in_any_bot_context(rig: Rig) -> None:
    assert not in_supervisor()
    seen: list[bool] = []

    async def hook(effect: Effect) -> None:
        if isinstance(effect, StartRun):
            seen.append(in_supervisor())

    rig.executor.hook = hook
    await running(rig)
    assert seen == [True]


async def test_ask_from_bot_a_context_to_bot_b_does_not_wait() -> None:
    a = make_rig(SAVED_STOP, POLICY)
    b = make_rig(SAVED_STOP, POLICY)
    a.sup.start()
    b.sup.start()
    await running(b)
    asked: list[asyncio.Task[Reply | None]] = []

    async def hook(effect: Effect) -> None:
        if isinstance(effect, StartRun):
            asked.append(
                asyncio.create_task(b.sup.ask(Desired.STOP, IntentReason.RULE_ENGINE))
            )

    a.executor.hook = hook
    await running(a)
    await drain(b.sup)
    (task,) = asked
    done = task.done()
    task.cancel()
    await shut(a)
    await shut(b)
    assert done and task.result() is None
    assert b.recorder.events[-1] == Intent(Desired.STOP, IntentReason.RULE_ENGINE, None)


# ── 리뷰 1회차: 편집의 답의 보호, 닫힘의 답, 재시작 대기의 편집 ──


async def test_edit_refused_after_the_caller_left_keeps_the_supervisor_alive(
    rig: Rig,
) -> None:
    gate = asyncio.Event()

    async def hook(effect: Effect) -> None:
        if isinstance(effect, CloseGate):
            await gate.wait()

    async def fn() -> None:
        raise AssertionError("수정할 수 없는 상태에서 편집이 돌았다")

    await running(rig)
    rig.executor.hook = hook
    rig.sup.put(intent(Desired.STOP))
    await drain_turns()
    caller = asyncio.ensure_future(rig.sup.edit(fn))
    await drain_turns()
    caller.cancel()
    await drain_turns()
    gate.set()
    await drain(rig.sup)
    assert rig.sup._task is not None and not rig.sup._task.done()
    later = rig.sup.put(intent(Desired.RUN, "r9"))
    rig.sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain(rig.sup)
    while rig.executor.pending_steps():
        rig.executor.pending_steps()[0].result.set_result((Outcome.OK, Tally()))
        await drain(rig.sup)
    assert later is not None and later.done() and later.result().ok


async def test_close_answers_edit_callers_in_progress_and_queued() -> None:
    made = make_rig(SAVED_STOP, POLICY)
    made.sup.start()
    gate = asyncio.Event()

    async def slow() -> None:
        await gate.wait()

    async def fn() -> None:
        raise AssertionError("닫힌 뒤에 편집이 돌았다")

    first = asyncio.ensure_future(made.sup.edit(slow))
    await drain_turns()
    second = asyncio.ensure_future(made.sup.edit(fn))
    await drain_turns()
    await shut(made)
    await drain_turns()
    assert first.done() and first.result() == SERVICE_UNAVAILABLE
    assert second.done() and second.result() == SERVICE_UNAVAILABLE
    [handed] = made.executor.edits
    assert not handed.done()
    gate.set()
    await drain_turns()
    assert handed.done()


async def test_edit_is_refused_in_restart_wait(rig: Rig) -> None:
    """결정: 재시작 대기(표시 ERROR)에서는 설정 수정을 거부한다(옛 길은 허용)."""

    async def fn() -> None:
        raise AssertionError("재시작 대기에서 편집이 돌았다")

    await running(rig)
    rig.sup.put(RunEnded(1, RunEnd.EXCEPTION))
    await drain(rig.sup)
    assert rig.sup.state.stage is Stage.RESTART_WAIT
    assert await asyncio.wait_for(rig.sup.edit(fn), 1) == BOT_STATE_CONFLICT


async def drain_turns() -> None:
    for _ in range(30):
        await asyncio.sleep(0)


@pytest.mark.parametrize("desired", list(Desired))
@pytest.mark.parametrize("stage", list(Stage))
def test_is_deleting_is_the_deleting_stages_and_deleted(
    stage: Stage, desired: Desired
) -> None:
    state = replace(restore(SAVED_STOP)[0], stage=stage, desired=desired)
    deleting = stage in (Stage.DELETING, Stage.DELETE_STALLED, Stage.DELETED) or (
        stage is Stage.STOPPING and desired is Desired.DELETE
    )
    assert is_deleting(state) is deleting


# ── #3653: 편집의 기한, 닫기의 차례와 코드 ──


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_edit_past_the_deadline_is_handed_over_and_the_next_edit_conflicts(
    rig: Rig,
) -> None:
    gate = asyncio.Event()
    ran: list[str] = []

    async def stuck() -> None:
        ran.append("stuck")
        await gate.wait()

    async def fn() -> None:
        ran.append("fn")

    editing = asyncio.ensure_future(rig.sup.edit(stuck))
    await drain_turns()
    assert rig.timers.edit_deadlines() == 1
    rig.timers.fire_edit()
    assert await asyncio.wait_for(editing, 1) == EDIT_DEADLINE
    [late] = rig.executor.edits
    assert await asyncio.wait_for(rig.sup.edit(fn), 1) == BOT_STATE_CONFLICT
    await running(rig)
    gate.set()
    await drain_turns()
    assert late.done() and ran == ["stuck"]
    assert rig.sup.state.stage is Stage.RUNNING
    rig.sup.put(intent(Desired.STOP, "s1"))
    await drain(rig.sup)
    assert rig.timers.edit_deadlines() == 0


async def test_edit_within_the_deadline_cancels_its_timer(rig: Rig) -> None:
    async def fn() -> None:
        return None

    assert await asyncio.wait_for(rig.sup.edit(fn), 1) is None
    await drain_turns()
    assert rig.timers.edit_deadlines() == 0
    assert rig.executor.edits == []


async def test_close_with_a_code_answers_the_queued_intent_with_it() -> None:
    made = make_rig(SAVED_STOP, POLICY)
    made.sup.start()
    await running(made)
    gate = asyncio.Event()

    async def hook(effect: Effect) -> None:
        if isinstance(effect, CloseGate):
            await gate.wait()

    made.executor.hook = hook
    made.sup.put(intent(Desired.STOP))
    await drain_turns()
    queued = made.sup.put(intent(Desired.RUN, "r9"))
    made.timers.honor = True
    await made.sup.close(BOT_NOT_FOUND)
    assert queued is not None and queued.result() == Reply(
        "r9", False, None, BOT_NOT_FOUND
    )
    await settle(made)


class Extra:
    """실행의 끝의 효과 앞뒤에 알림의 효과를 하나씩 더하는 전이 함수."""

    def __init__(self) -> None:
        self.recorder = Recorder()

    def __call__(self, state: Any, event: Event, policy: Policy) -> Transition:
        after, effects = self.recorder(state, event, policy)
        if isinstance(event, RunEnded):
            first, last = Publish(PublishKind.STARTED), Publish(PublishKind.STOPPED)
            return after, (first, *effects, last)
        return after, effects


async def test_close_cancels_a_step_handed_after_a_swallowed_cancel() -> None:
    """감독자의 효과가 취소를 삼킨 사이 띄운 단계는 닫기가 넘기고 직접 취소한다."""
    executor = FakeExecutor()
    timers = FakeTimers(honor=True)
    sup = BotSupervisor(
        "bot-1",
        SAVED_STOP,
        POLICY,
        executor,
        sleep=timers.sleep,
        delay=timers.delay,
        transition=Extra(),
    )
    made = Rig(sup, executor, timers, Recorder())
    sup.start()
    await running(made, check=False)
    gate = asyncio.Event()
    entered: list[PublishKind] = []

    async def hook(effect: Effect) -> None:
        if not isinstance(effect, Publish):
            return
        entered.append(effect.kind)
        if effect.kind is PublishKind.STARTED:
            try:
                await gate.wait()
            except asyncio.CancelledError:
                await gate.wait()
        elif effect.kind is PublishKind.STOPPED:
            raise asyncio.CancelledError

    executor.hook = hook
    sup.put(intent(Desired.STOP))
    await drain_turns()
    sup.put(RunEnded(1, RunEnd.CANCELLED))
    await drain_turns()
    assert entered == [PublishKind.STARTED]
    closing = asyncio.ensure_future(sup.close())
    await drain_turns()
    assert not closing.done()
    gate.set()
    await asyncio.wait_for(closing, 1)
    [(step_, task)] = executor.abandoned
    assert step_ is StopStep.EXPIRE_STOPS
    await drain_turns()
    assert task.cancelled()
    for timer in sup._timers.values():
        timer.cancel()
    await drain_turns()
