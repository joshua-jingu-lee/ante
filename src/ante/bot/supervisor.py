"""봇 하나의 수명주기 감독자 — 사건의 큐, 효과의 실행기, 타이머, 대기자.

봇마다 태스크 하나가 사건을 들어온 순서로 전이 함수에 넘기고 효과를 실행기에 넘긴다."""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol, assert_never, cast

from ante.bot.lifecycle import (
    BOT_STATE_CONFLICT,
    SERVICE_UNAVAILABLE,
    STEP_DEADLINE_SECONDS,
    STEP_EFFECTS,
    AccountResumed,
    AccountSuspended,
    CancelTimer,
    Deadline,
    Desired,
    Effect,
    Event,
    Intent,
    IntentReason,
    Lifecycle,
    Outcome,
    Policy,
    Reply,
    RestartCountReset,
    RestartDue,
    RunEnded,
    Saved,
    SetTimer,
    Shutdown,
    Stage,
    Step,
    StepEffect,
    StepEnded,
    StopStep,
    Tally,
    TimerKind,
    Transition,
    can_edit,
    restore,
    step,
)

logger = logging.getLogger(__name__)

type Outside = Intent | RunEnded | AccountSuspended | AccountResumed | Shutdown
type Transit = Callable[[Lifecycle, Event, Policy], Transition]

if TYPE_CHECKING:
    from ante.gateway.stop_order import StopOrder

_ACTIVE: ContextVar[BotSupervisor | None] = ContextVar("bot_supervisor", default=None)
_BUSY = (Stage.STOPPING, Stage.DELETING)

EDIT_DEADLINE = "edit_deadline"
"편집이 기한을 넘겨 버려졌다는 감독자의 답(오류 코드가 아닌 내부 표지)."

SUPERSEDED = "superseded"
"기대값과 넘긴 의도의 수가 달라 의도를 넘기지 않았다는 감독자의 답(내부 표지)."


def in_supervisor() -> bool:
    """어느 봇이든 감독자의 문맥(그 태스크와 거기서 띄운 태스크) 안이다."""
    return _ACTIVE.get() is not None


class EffectExecutor(Protocol):
    """감독자가 효과를 넘기는 실행기.

    ``apply`` 는 단계 밖의 효과 하나를, ``run_step`` 은 단계 하나의 효과들을 받아
    (결과, 집계)를 낸다. 기한이 지난 단계의 태스크는 ``abandon_step`` 이, 기한이
    지났거나 닫힐 때 끝나지 않은 편집의 태스크는 ``abandon_edit`` 이 받는다.
    ``fail_closed`` 는 감독자가 죽을 때 한 번 불리고 대기자에게 줄 오류 코드를 낸다.
    """

    async def apply(self, effect: Effect) -> None:
        """단계 밖의 효과 하나를 실행한다.

        ``CancelRun`` 은 취소를 요청만 하고 실행의 끝을 기다리지 않는다.
        실행의 끝은 ``RunEnded`` 의 사건으로 알린다.
        """

    async def run_step(
        self, step: Step, effects: tuple[StepEffect, ...]
    ) -> tuple[Outcome, Tally]:
        """단계 하나의 효과들을 실행하고 (결과, 집계)를 낸다."""
        raise NotImplementedError

    def abandon_step(self, step: Step, task: asyncio.Task[None]) -> None:
        """기한이 지나 모델이 떠난 단계의 태스크를 받는다."""

    def abandon_edit(self, task: asyncio.Task[None]) -> None:
        """기한이 지났거나 닫혀 감독자가 떠난 편집의 태스크를 받는다."""

    async def fail_closed(self) -> str:
        """관문을 닫고 실행을 멈춘 뒤 대기자에게 줄 오류 코드를 낸다."""
        raise NotImplementedError

    def details(self) -> tuple[StopOrder, ...]:
        """집계가 있는 답에 실을 지금의 정리의 자세한 것."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class _Item:
    """큐의 한 칸: 사건, 타이머의 종류와 토큰, 막는 수를 올렸는가, 넘긴 수의 기대값."""

    event: Event
    timer: TimerKind | None = None
    token: int = 0
    blocks: bool = False
    expect: int | None = None


@dataclass(frozen=True, slots=True)
class _Edit:
    """큐의 편집 칸: 쉼에서만 걸음 안에서 돌릴 함수와 그 답."""

    fn: Callable[[], Awaitable[None]]
    future: asyncio.Future[str | None]


async def _call(fn: Callable[[], Awaitable[None]]) -> None:
    """편집의 함수를 태스크로 돌릴 코루틴."""
    await fn()


def _blocks(event: Outside) -> bool:
    """관문을 닫는 효과를 낼 수 있는 바깥의 사건."""
    if isinstance(event, Intent):
        return event.desired is not Desired.RUN
    return isinstance(event, AccountSuspended | Shutdown)


def _timer_event(effect: SetTimer) -> Event:
    """타이머가 발화할 때 넣을 사건."""
    match effect.kind:
        case TimerKind.RESET:
            return RestartCountReset()
        case TimerKind.RESTART:
            return RestartDue()
        case TimerKind.DEADLINE:
            if effect.step is None or effect.entry is None:
                raise ValueError(f"단계가 없는 기한: {effect}")
            return Deadline(effect.step, effect.entry)
        case _:
            assert_never(effect.kind)


def _groups(effects: tuple[Effect, ...]) -> dict[int, tuple[Step, int, int]]:
    """기한의 바로 앞 ``STEP_EFFECTS`` 길이의 묶음: 시작에서 (단계, 번호, 끝)."""
    found: dict[int, tuple[Step, int, int]] = {}
    for at, effect in enumerate(effects):
        if not isinstance(effect, SetTimer) or effect.kind is not TimerKind.DEADLINE:
            continue
        if effect.step is None or effect.entry is None:
            raise ValueError(f"단계가 없는 기한: {effect}")
        kinds = STEP_EFFECTS[effect.step]
        start = at - len(kinds)
        if start < 0 or tuple(type(f) for f in effects[start:at]) != kinds:
            raise ValueError(f"기한의 앞에 단계의 효과가 없다: {effect}")
        found[start] = (effect.step, effect.entry, at)
    return found


class BotSupervisor:
    """봇 하나의 수명주기를 쓰는 유일한 주체.

    사건은 큐 하나로 받고 태스크 하나가 전이 함수에 넘긴다. 정지·삭제의 의도와
    계좌 정지와 종료를 넣는 호출은 돌아오기 전에 막는 수를 올리고, 그 걸음의 효과를
    모두 넘긴 뒤에 내린다. 타이머는 종류마다 토큰을 두어 낡은 발화를 거른다. 전이
    함수가 던지면 실행기의 ``fail_closed`` 를 한 번 부르고 닫힌 채 멈춘다. ``deleted``
    는 삭제됨에 든 걸음의 효과와 답을 모두 넘긴 뒤 한 번 불린다.
    """

    def __init__(
        self,
        bot_id: str,
        saved: Saved,
        policy: Policy,
        executor: EffectExecutor,
        *,
        sleep: Callable[[float], Awaitable[None]],
        delay: Callable[[SetTimer], float],
        transition: Transit = step,
        deleted: Callable[[], None] | None = None,
    ) -> None:
        self.bot_id = bot_id
        self._policy = policy
        self._executor = executor
        self._sleep = sleep
        self._delay = delay
        self._transition = transition
        self._deleted = deleted
        self._state, self._boot = restore(saved)
        self._queue: asyncio.Queue[_Item | _Edit] = asyncio.Queue()
        self._tokens = dict.fromkeys(TimerKind, 0)
        self._timers: dict[TimerKind, asyncio.Task[None]] = {}
        self._step: tuple[Step, int, asyncio.Task[None]] | None = None
        self._waiting: dict[str, asyncio.Future[Reply]] = {}
        self._ids = itertools.count(1)
        self._blocking = 0
        self._closed = False
        self._code: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._handled = 0
        self._editing: _Edit | None = None
        self._edit_task: asyncio.Task[None] | None = None
        self._late_edit: asyncio.Task[None] | None = None
        self._was_busy = False
        self._settling: list[asyncio.Future[None]] = []

    @property
    def state(self) -> Lifecycle:
        """지금의 수명주기 상태."""
        return self._state

    @property
    def blocking(self) -> bool:
        """처리되지 않은 막는 사건이 있거나 감독자가 닫혔다(죽음이나 ``close``)."""
        return self._blocking > 0 or self._closed

    @property
    def handled(self) -> int:
        """전이 함수에 넘긴 의도의 수."""
        return self._handled

    def _quiet(self) -> bool:
        """막는 사건이 남지 않았고 정지 중이 아니거나, 감독자가 닫혔다."""
        if self._closed:
            return True
        return self._blocking == 0 and self._state.stage is not Stage.STOPPING

    async def settled(self) -> None:
        """막는 사건이 다 처리되고 정지 중을 떠날 때(또는 닫힐 때)까지 기다린다."""
        if self._quiet():
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._settling.append(future)
        await future

    def _wake(self) -> None:
        """가라앉았으면 기다리는 쪽을 푼다."""
        if not self._quiet():
            return
        settling, self._settling = self._settling, []
        for future in settling:
            if not future.done():
                future.set_result(None)

    async def edit(self, fn: Callable[[], Awaitable[None]]) -> str | None:
        """쉼에서만 ``fn`` 을 감독자의 걸음 안에서 돌린다. 못 돌리면 오류 코드를 낸다.

        ``fn`` 의 예외는 호출자에게 간다. 감독자의 문맥 안에서는 기다리지 않고
        ``BOT_STATE_CONFLICT`` 를 낸다. ``fn`` 이 단계의 기한 안에 끝나지 않으면 끊지
        않고 실행기에 넘긴 뒤 ``EDIT_DEADLINE`` 을 내고, 그것이 도는 동안의 다음 편집은
        ``BOT_STATE_CONFLICT`` 를 받는다.
        """
        if self._code is not None:
            return self._code
        if in_supervisor():
            return BOT_STATE_CONFLICT
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(_Edit(fn, future))
        return await future

    def start(self) -> None:
        """감독자의 태스크를 띄운다. 기동의 효과를 먼저 넘긴다."""
        if self._task is None:
            self._task = asyncio.create_task(
                self._run(), name=f"bot-supervisor-{self.bot_id}"
            )

    def put(
        self, event: Outside, *, expect: int | None = None
    ) -> asyncio.Future[Reply] | None:
        """바깥의 사건을 넣는다. 식별자가 있는 의도면 답의 future를 돌려준다.

        ``expect`` 가 있으면 감독자가 그 칸을 꺼낼 때 넘긴 의도의 수가 그 값과 다를 때
        전이 함수에 넘기지 않고 ``SUPERSEDED`` (ok가 참)로 답한다.
        """
        future: asyncio.Future[Reply] | None = None
        if isinstance(event, Intent) and event.request_id is not None:
            rid = event.request_id
            if rid in self._waiting:
                raise ValueError(f"답을 기다리는 요청의 식별자다: {rid}")
            future = asyncio.get_running_loop().create_future()
            if self._code is not None:
                future.set_result(Reply(rid, False, None, self._code))
                return future
            self._waiting[rid] = future
        elif self._code is not None:
            return None
        blocks = _blocks(event)
        if blocks:
            self._blocking += 1
        self._queue.put_nowait(_Item(event, blocks=blocks, expect=expect))
        return future

    async def ask(
        self, desired: Desired, reason: IntentReason, *, expect: int | None = None
    ) -> Reply | None:
        """의도를 넣고 답을 기다린다. 어느 감독자의 문맥 안에서든 기다리지 않는다."""
        if in_supervisor():
            self.put(Intent(desired, reason, None), expect=expect)
            return None
        rid = f"ask-{next(self._ids)}"
        future = self.put(Intent(desired, reason, rid), expect=expect)
        return None if future is None else await future

    async def join(self) -> None:
        """큐에 든 사건이 모두 처리되기를 기다린다."""
        await self._queue.join()

    async def close(self, code: str = SERVICE_UNAVAILABLE) -> None:
        """태스크와 타이머를 멈추고 남은 대기자에게 그 코드로 한 번씩 답한다.

        끝나지 않은 단계와 편집은 첫 기다림 전에 실행기에 넘긴다. 태스크가 끝난 뒤
        새로 남은 것은 넘기고 직접 취소한다.
        """
        self._closed = True
        if self._code is None:
            self._code = code
        tasks = [t for t in (self._task, *self._timers.values()) if t is not None]
        for task in tasks:
            task.cancel()
        self._abandon(closing=True)
        self._leave_edit()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._abandon(closing=True, cancel=True)
        self._leave_edit(cancel=True)
        self._settle()
        self._wake()

    async def _run(self) -> None:
        """기동의 효과를 넘긴 뒤 큐의 사건을 하나씩 처리한다."""
        _ACTIVE.set(self)
        try:
            await self._dispatch(self._boot)
        except Exception:
            logger.exception("봇 감독자의 기동 실패: %s", self.bot_id)
            await self._die()
            return
        while True:
            item = await self._queue.get()
            try:
                alive = await self._handle(item)
            finally:
                self._queue.task_done()
            if not alive:
                return

    async def _handle(self, item: _Item | _Edit) -> bool:
        """사건 하나를 처리한다. 감독자가 죽었으면 거짓."""
        if isinstance(item, _Edit):
            await self._edit(item)
            return True
        if item.timer is not None and self._tokens[item.timer] != item.token:
            return True
        if item.expect is not None and item.expect != self._handled:
            self._supersede(item)
            return True
        self._was_busy = self._state.stage in _BUSY
        gone = self._state.stage is Stage.DELETED
        try:
            self._state, effects = self._transition(
                self._state, item.event, self._policy
            )
            self._abandon()
            await self._dispatch(effects)
            if not gone and self._state.stage is Stage.DELETED and self._deleted:
                self._deleted()
        except Exception:
            logger.exception("봇 감독자의 결함: %s %s", self.bot_id, item.event)
            await self._die()
            return False
        if isinstance(item.event, Intent):
            self._handled += 1
        self._done(item)
        return True

    def _supersede(self, item: _Item) -> None:
        """기대값이 어긋난 칸을 넘기지 않고 그 요청에 ``SUPERSEDED`` 로 답한다."""
        event = item.event
        if isinstance(event, Intent) and event.request_id is not None:
            self._answer(Reply(event.request_id, True, None, SUPERSEDED))
        self._done(item)

    def _done(self, item: _Item) -> None:
        """처리를 마친 칸의 꼬리: 막는 수를 내리고 가라앉았으면 깨운다."""
        if item.blocks:
            self._blocking -= 1
        self._wake()

    async def _edit(self, item: _Edit) -> None:
        """쉼이면 편집의 함수를 기한 안에서 돌리고, 아니면 충돌로 답한다."""
        if item.future.done():
            return
        late = self._late_edit is not None and not self._late_edit.done()
        if late or not can_edit(self._state):
            item.future.set_result(BOT_STATE_CONFLICT)
            return
        self._editing = item
        task = asyncio.create_task(_call(item.fn))
        self._edit_task = task
        timer = asyncio.ensure_future(self._sleep(STEP_DEADLINE_SECONDS))
        try:
            await asyncio.wait({task, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
        self._editing = None
        if not task.done():
            logger.warning("봇 편집이 기한을 넘김: %s", self.bot_id)
            self._leave_edit()
            if not item.future.done():
                item.future.set_result(EDIT_DEADLINE)
            return
        self._edit_task = None
        self._answer_edit(item, task)

    def _answer_edit(self, item: _Edit, task: asyncio.Task[None]) -> None:
        """끝난 편집의 태스크의 결과로 호출자에게 답한다."""
        if item.future.done():
            return
        if task.cancelled():
            item.future.cancel()
            return
        error = task.exception()
        if error is None:
            item.future.set_result(None)
            return
        logger.warning("봇 편집 실패: %s", self.bot_id, exc_info=error)
        item.future.set_exception(error)

    def _leave_edit(self, cancel: bool = False) -> None:
        """돌고 있는 편집의 태스크를 실행기의 훅에 넘긴다(``cancel`` 이면 취소도)."""
        task, self._edit_task = self._edit_task, None
        if task is None or task.done():
            return
        self._late_edit = task
        self._executor.abandon_edit(task)
        if cancel:
            task.cancel()

    async def _dispatch(self, effects: tuple[Effect, ...]) -> None:
        """효과를 순서대로 넘긴다. 단계의 묶음은 한 번에 넘긴다."""
        groups = _groups(effects)
        at = 0
        while at < len(effects):
            if at in groups:
                step_, entry, end = groups[at]
                await self._hand_step(
                    step_, entry, cast(tuple[StepEffect, ...], effects[at:end])
                )
                at = end
                continue
            await self._effect(effects[at])
            at += 1

    async def _effect(self, effect: Effect) -> None:
        """단계 밖의 효과 하나. 타이머와 답은 감독자가 다룬다."""
        match effect:
            case SetTimer():
                self._set_timer(effect)
            case CancelTimer():
                self._tokens[effect.kind] += 1
                self._cancel_timer(effect.kind)
            case Reply():
                self._answer(effect)
            case _:
                await self._apply(effect)

    async def _apply(self, effect: Effect) -> None:
        """실행기에 효과 하나를 넘긴다. 예외는 로그로 남긴다."""
        try:
            await self._executor.apply(effect)
        except Exception:
            logger.exception("봇 효과 실패: %s %s", self.bot_id, effect)

    async def _hand_step(
        self, step_: Step, entry: int, effects: tuple[StepEffect, ...]
    ) -> None:
        """단계 하나를 넘긴다. 실행 끝냄은 그 자리에서, 나머지는 자식 태스크로."""
        if step_ is StopStep.END_RUN:
            for effect in effects:
                await self._apply(effect)
            return
        pending: Coroutine[Any, Any, tuple[Outcome, Tally]] | None = None
        try:
            pending = self._executor.run_step(step_, effects)
        except Exception:
            logger.exception("봇 단계 실패: %s %s", self.bot_id, step_)
        task = asyncio.create_task(self._run_step(step_, entry, pending))
        if pending is not None:
            coro = pending
            task.add_done_callback(lambda _: coro.close())
        self._step = (step_, entry, task)

    async def _run_step(
        self,
        step_: Step,
        entry: int,
        pending: Coroutine[Any, Any, tuple[Outcome, Tally]] | None,
    ) -> None:
        """단계를 기다리고 그 끝을 큐에 넣는다. 예외는 실패의 끝이다."""
        outcome, tally = Outcome.FAILED, Tally()
        if pending is not None:
            try:
                outcome, tally = await pending
            except Exception:
                logger.exception("봇 단계 실패: %s %s", self.bot_id, step_)
        self._enqueue(_Item(StepEnded(step_, entry, outcome, tally)))

    def _abandon(self, closing: bool = False, cancel: bool = False) -> None:
        """모델이 떠났거나 닫는 단계의 끝나지 않은 태스크를 실행기의 훅에 넘긴다."""
        if self._step is None:
            return
        step_, entry, task = self._step
        state = self._state
        current = state.step is step_ and state.entry == entry
        if not closing and state.stage in _BUSY and current:
            return
        self._step = None
        if task.done():
            return
        try:
            self._executor.abandon_step(step_, task)
        except Exception:
            logger.exception("봇 단계 버림 실패: %s %s", self.bot_id, step_)
        if cancel:
            task.cancel()

    def _set_timer(self, effect: SetTimer) -> None:
        """그 종류의 토큰을 바꾸고 주입된 sleep 뒤에 사건을 넣는 태스크를 띄운다."""
        event = _timer_event(effect)
        self._tokens[effect.kind] += 1
        item = _Item(event, effect.kind, self._tokens[effect.kind])
        self._cancel_timer(effect.kind)
        task = asyncio.create_task(self._fire(self._delay(effect), item))
        self._timers[effect.kind] = task

    def _cancel_timer(self, kind: TimerKind) -> None:
        """그 종류의 낡은 타이머의 태스크를 취소한다(토큰의 거름은 그대로 남는다)."""
        task = self._timers.pop(kind, None)
        if task is not None:
            task.cancel()

    async def _fire(self, seconds: float, item: _Item) -> None:
        """기다린 뒤 타이머의 사건을 넣는다."""
        await self._sleep(seconds)
        self._enqueue(item)

    def _enqueue(self, item: _Item) -> None:
        """닫히지 않았으면 안의 사건을 넣는다."""
        if self._code is None:
            self._queue.put_nowait(item)

    def _answer(self, reply: Reply) -> None:
        """요청의 future를 푼다. 정리를 닫는 답에는 실행기의 자세한 것을 싣는다."""
        future = self._waiting.pop(reply.request_id, None)
        if future is not None and not future.done():
            if reply.tally is not None and self._was_busy:
                reply = replace(reply, details=self._executor.details())
            future.set_result(reply)

    async def _die(self) -> None:
        """실행기의 ``fail_closed`` 를 한 번 부르고 대기자에게 그 코드로 답한다."""
        self._closed = True
        try:
            self._code = await self._executor.fail_closed()
        except Exception:
            logger.exception("봇 감독자의 닫기 실패: %s", self.bot_id)
            self._code = BOT_STATE_CONFLICT
        for kind in TimerKind:
            self._cancel_timer(kind)
        self._abandon(closing=True)
        self._leave_edit()
        self._settle()
        self._wake()

    def _settle(self) -> None:
        """남은 대기자에게 닫힌 코드로 답하고 큐를 비운다."""
        code = self._code
        editing, self._editing = self._editing, None
        if editing is not None and not editing.future.done():
            editing.future.set_result(code)
        for rid, future in self._waiting.items():
            if not future.done():
                future.set_result(Reply(rid, False, None, code))
        self._waiting.clear()
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if isinstance(item, _Edit) and not item.future.done():
                item.future.set_result(code)
            self._queue.task_done()
