"""봇 감독자의 효과를 실제 구성요소에 잇는 실행기.

실행, 종료 콜백, 대기 액션의 버림, 주문의 취소, 예산, 저장, 이벤트, 알림에 잇는다."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, assert_never

from ante.bot.cancel_lanes import in_lanes
from ante.bot.config import BotStatus
from ante.bot.desired_store import StopMark, stamp
from ante.bot.lifecycle import (
    BOT_STATE_CONFLICT,
    HALTING_STEPS,
    STEP_DEADLINE_SECONDS,
    STOP_PLAN,
    CallOnStop,
    CancelOpenOrders,
    CancelRun,
    ClearSnapshot,
    CloseGate,
    CloseSignalChannel,
    DeleteStep,
    Desired,
    DropActions,
    Effect,
    Lifecycle,
    Notify,
    NotifyKind,
    Outcome,
    Publish,
    PublishKind,
    Reason,
    ReclaimReservations,
    RefundBudget,
    ReleaseVirtualExecutor,
    RevokeSignalKey,
    RunEnd,
    RunEnded,
    SaveDeleted,
    SaveDesired,
    ShowStatus,
    Stage,
    StartRun,
    Step,
    StepEffect,
    StopStep,
    Tally,
    Unsubscribe,
)
from ante.broker.order_types import cancels_past_breaker
from ante.core import clock
from ante.core.fill_report import Stage as SubmitStage
from ante.eventbus.events import (
    BotErrorEvent,
    BotRestartExhaustedEvent,
    BotStartedEvent,
    BotStoppedEvent,
    NotificationEvent,
)
from ante.treasury.exceptions import UnreadableFillsError

if TYPE_CHECKING:
    from ante.bot.bot import Bot
    from ante.bot.desired_store import DesiredStore
    from ante.bot.run import BotRun
    from ante.bot.signal_channel_registry import SignalChannelRegistry
    from ante.bot.signal_key import SignalKeyManager
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.strategy.snapshot import StrategySnapshot
    from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
    from ante.treasury.manager import TreasuryManager

logger = logging.getLogger(__name__)

SAVE_DEADLINE_SECONDS = 5.0
"바라는 상태의 저장을 기다리는 기한. 넘긴 쓰기는 끊지 않고 쥔다."
CONFIRM_SECONDS = 15.0
"삭제가 보낸 취소의 확인을 기다리는 상한."
COUNT_SECONDS = 1.0
"기다린 뒤 셈을 읽고 단계의 기한 앞에 돌아올 여유."
DELETE_SAVE_FAILED = "봇 삭제 기록 실패 — 직접 확인 필요"


class Supervised(Protocol):
    """실행기가 보는 감독자: 지금의 상태와 바깥의 사건 넣기."""

    @property
    def state(self) -> Lifecycle:
        """지금의 수명주기 상태."""
        raise NotImplementedError

    def put(self, event: RunEnded) -> object:
        """실행의 끝을 넣는다."""


class VirtualRelease(Protocol):
    """가상 실행기의 봇 해제."""

    def unregister_bot(self, bot_id: str) -> None:
        """그 봇을 가상 실행기에서 뺀다."""


@dataclass(frozen=True, slots=True)
class BotPorts:
    """실행기가 부르는 바깥의 구성요소. 없는 것의 효과는 무동작이다.

    ``cancel_order`` 는 (열린 주문, 진행 중인 취소를 기다릴까, 낡았는가)를 받아 결과
    (``cancelled``, ``failed``, ``skipped``, ``closed``, ``sent``)를 낸다. 낡았으면
    요청을 내기 바로 앞에서 ``skipped`` 로 멈춘다. ``forget`` 은 삭제를 저장한
    뒤 관리자의 목록에서 봇을 뺀다. ``stop_lines`` 는 정지 알림에 붙일 정리의 줄을 낸다.
    ``desired`` 는 바라는 상태의 저장소다. ``pending_submits`` 는 부를 때마다 지금 제출
    중인 그 봇의 주문 ID를 낸다.
    """

    eventbus: EventBus
    db: Database | None = None
    tracker: OrderTracker | None = None
    cancel_order: (
        Callable[[OrderTrackerRecord, bool, Callable[[], bool]], Awaitable[str]] | None
    ) = None
    confirmed: Callable[[list[str], float], Awaitable[list[str]]] | None = None
    treasury: TreasuryManager | None = None
    signal_keys: SignalKeyManager | None = None
    snapshot: StrategySnapshot | None = None
    virtual: VirtualRelease | None = None
    channels: SignalChannelRegistry | None = None
    unsubscribe: Callable[[], None] | None = None
    forget: Callable[[], None] | None = None
    stop_lines: Callable[[Tally], list[str]] | None = None
    desired: DesiredStore | None = None
    pending_submits: Callable[[], Sequence[str]] | None = None


class BotEffects:
    """봇 하나의 효과 실행기(``EffectExecutor``).

    상태를 쓰는 자리는 ``_show`` 하나다. 기한을 넘겨 버린 단계와 실행과 바라는
    상태의 쓰기, 닫힌 채 멈춤의 정리 태스크는 끊지 않고 ``orphans`` 에 두며, 끝나면
    빠진다. ``close`` 가 그것들을 취소하고 상한 안에서만 기다린다. 기다림의 시간은
    주입한 ``sleep`` 으로 잰다.
    """

    def __init__(
        self,
        bot: Bot,
        ports: BotPorts,
        *,
        sleep: Callable[[float], Awaitable[None]],
        mark: StopMark = StopMark(),
    ) -> None:
        self._bot = bot
        self._mark = mark
        self._marked_run = 0
        self._ports = ports
        self._sleep = sleep
        self._sup: Supervised | None = None
        self._run: BotRun | None = None
        self._orphans: set[asyncio.Task[Any]] = set()
        self._unreadable_fills = False

    @property
    def orphans(self) -> frozenset[asyncio.Task[Any]]:
        """끊지 않고 쥐고 있는 끝나지 않은 태스크들."""
        return frozenset(self._orphans)

    @property
    def mark(self) -> StopMark:
        """마지막 실행을 멈춘 정지가 취소하기로 한 주문."""
        return self._mark

    @property
    def unreadable_fills(self) -> bool:
        """마지막 환수가 정산을 기다리는 체결을 읽지 못해 멈췄는가."""
        return self._unreadable_fills

    def attach(self, supervisor: Supervised) -> None:
        """효과를 넘길 감독자를 잇는다(실행의 끝을 넣고 지금의 상태를 읽는다)."""
        self._sup = supervisor

    def _state(self) -> Lifecycle:
        """이은 감독자의 지금의 상태."""
        if self._sup is None:
            raise RuntimeError(f"감독자가 이어지지 않은 실행기: {self._bot.bot_id}")
        return self._sup.state

    async def apply(self, effect: Effect) -> None:
        """단계 밖의 효과 하나(와 실행 끝냄의 효과)를 실행한다."""
        state = self._state()
        match effect:
            case StartRun() | CloseGate() | CancelRun() | CallOnStop():
                self._apply_run(effect, state)
            case DropActions():
                await self._drop_now()
            case ShowStatus():
                self._show(effect.after)
            case SaveDesired():
                await self._save_desired(effect, state)
            case Publish():
                await self._publish(effect.kind, state)
            case Notify():
                await self._notify(effect, state)
            case CloseSignalChannel():
                self._close_channel(effect.reason.value)
            case _:
                raise ValueError(f"단계 밖에서 받지 않는 효과: {effect}")

    def _apply_run(
        self, effect: StartRun | CloseGate | CancelRun | CallOnStop, state: Lifecycle
    ) -> None:
        """실행에 닿는 효과 하나."""
        if isinstance(effect, StartRun):
            self._start(effect.run, state)
            return
        run = self._of(effect.run)
        if run is None:
            return
        match effect:
            case CloseGate():
                run.close_gate()
            case CancelRun():
                run.request_cancel()
            case CallOnStop():
                self._call_on_stop(run)

    def run_step(
        self, step: Step, effects: tuple[StepEffect, ...]
    ) -> Coroutine[Any, Any, tuple[Outcome, Tally]]:
        """넘겨받은 때의 실행으로 단계 하나의 효과들을 차례로 실행할 코루틴."""
        return self._step(step, effects, self._state().run)

    def abandon_step(self, step: Step, task: asyncio.Task[None]) -> None:
        """기한이 지난 단계의 태스크를 끊지 않고 쥔다."""
        logger.warning("봇 정리 단계 버림: %s %s", self._bot.bot_id, step.value)
        self._keep(task)

    def abandon_edit(self, task: asyncio.Task[None]) -> None:
        """감독자가 떠난 편집의 태스크를 끊지 않고 쥔다."""
        logger.warning("봇 편집 버림: %s", self._bot.bot_id)
        self._keep(task)

    async def fail_closed(self) -> str:
        """관문을 닫고 취소를 요청한 뒤 한 번의 정리를 띄우고 곧바로 코드를 낸다."""
        run = self._run
        if run is not None:
            run.close_gate()
            run.request_cancel()
        self._show(BotStatus.ERROR)
        self._keep(asyncio.create_task(self._clean_once(run)))
        return BOT_STATE_CONFLICT

    async def close(self, seconds: float) -> int:
        """쥔 태스크와 지금의 실행을 취소하고 상한 안에서만 기다린다. 남은 수를 낸다."""
        tasks = set(self._orphans)
        if self._run is not None and self._run.task is not None:
            tasks.add(self._run.task)
        tasks = {t for t in tasks if not t.done()}
        for task in tasks:
            task.cancel()
        left = await self._wait(tasks, seconds)
        if left:
            logger.warning(
                "봇 종료 — 상한 %s초 안에 끝나지 않은 태스크 %d개: %s",
                seconds,
                len(left),
                self._bot.bot_id,
            )
        return len(left)

    def _keep(self, task: asyncio.Task[Any]) -> None:
        """끝나지 않은 태스크를 쥐고, 끝나면 빼며 늦은 결과는 로그로만 남긴다."""
        if task.done() or task in self._orphans:
            return
        self._orphans.add(task)
        task.add_done_callback(self._orphan_done)

    def _orphan_done(self, task: asyncio.Task[Any]) -> None:
        """쥔 태스크의 끝: 빼고 늦은 결과를 로그로 남긴다."""
        self._orphans.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning("버린 태스크가 늦게 실패: %s — %r", self._bot.bot_id, error)
        else:
            logger.info("버린 태스크가 늦게 끝남: %s", self._bot.bot_id)

    async def _wait(self, tasks: set[asyncio.Task[Any]], seconds: float) -> set[Any]:
        """태스크들을 주입한 시계로 상한까지만 기다리고 끝나지 않은 것을 낸다."""
        if not tasks:
            return set()
        timer = asyncio.ensure_future(self._sleep(seconds))
        pending = set(tasks)
        try:
            while pending and not timer.done():
                _, rest = await asyncio.wait(
                    {*pending, timer}, return_when=asyncio.FIRST_COMPLETED
                )
                pending = {t for t in pending if not t.done()}
                if timer not in rest:
                    break
        finally:
            timer.cancel()
        return pending

    def _of(self, number: int) -> BotRun | None:
        """그 번호의 실행이 지금의 것이면 그것."""
        run = self._run
        return run if run is not None and run.number == number else None

    def _start(self, number: int, state: Lifecycle) -> None:
        """새 실행을 띄운다. ``on_start`` 의 실패는 실행의 끝이다."""
        if not state.has_error:
            self._bot.error_message = None
        try:
            run = self._bot.begin_run(number)
        except Exception as e:
            logger.exception("봇 실행 시작 실패: %s", self._bot.bot_id)
            self._bot.error_message = str(e)
            self._put(RunEnded(number, RunEnd.EXCEPTION))
            return
        self._run = run
        if run.task is not None:
            run.task.add_done_callback(lambda task: self._ended(run, task))

    def _ended(self, run: BotRun, task: asyncio.Task[None]) -> None:
        """실행의 태스크의 끝을 실행의 끝의 사건으로 넣는다."""
        if task.cancelled():
            kind = RunEnd.CANCELLED
        elif task.exception() is not None:
            kind = RunEnd.EXCEPTION
        else:
            kind = run.end or RunEnd.CANCELLED
        self._put(RunEnded(run.number, kind))

    def _put(self, event: RunEnded) -> None:
        """이은 감독자에 실행의 끝을 넣는다."""
        if self._sup is not None:
            self._sup.put(event)

    def _call_on_stop(self, run: BotRun) -> None:
        """끝나지 않은 실행은 쥐고 그 실행의 종료 콜백을 부른다."""
        if run.task is not None:
            self._keep(run.task)
        self._bot.call_on_stop(run)

    def _show(self, after: BotStatus) -> None:
        """밖에 보이는 상태를 쓴다."""
        self._bot.status = after
        if after is BotStatus.STOPPED:
            self._bot.stopped_at = clock.now(UTC)

    async def _drop_actions(self) -> None:
        """대기 액션(아직 내지 않은 취소와 정정)을 버린다."""
        dropped = self._bot._ctx._drain_actions()
        if dropped:
            logger.warning(
                "봇 정지 — 대기 액션 %d건 버림: %s", len(dropped), self._bot.bot_id
            )

    async def _drop_now(self) -> None:
        """단계 밖의 버림: 예외는 로그로 끝내고 다음 효과로 간다."""
        done = await asyncio.gather(self._drop_actions(), return_exceptions=True)
        if done[0] is not None:
            logger.error("봇 대기 액션 버림 실패: %s — %r", self._bot.bot_id, done[0])

    def _close_channel(self, reason: str) -> None:
        """봇의 시그널 채널을 닫는다(실패는 로그)."""
        channels = self._ports.channels
        if channels is None:
            return
        try:
            channels.close_bot(self._bot.bot_id, reason)
        except Exception:
            logger.exception("시그널 채널 닫기 실패: %s", self._bot.bot_id)

    async def _step(
        self, step: Step, effects: tuple[StepEffect, ...], run: int
    ) -> tuple[Outcome, Tally]:
        """단계의 효과들을 차례로 실행한다(멈춤 단계는 첫 실패까지). (결과, 집계)."""
        tally, failed = Tally(), False
        for effect in effects:
            try:
                tally = tally + await self._step_effect(step, effect, run)
            except Exception:
                logger.exception("봇 정리 효과 실패: %s %s", self._bot.bot_id, effect)
                failed = True
                if step in HALTING_STEPS:
                    break
        if failed:
            return Outcome.FAILED, tally
        return (Outcome.PARTIAL if tally.has_failure else Outcome.OK), tally

    async def _step_effect(self, step: Step, effect: StepEffect, run: int) -> Tally:
        """단계의 효과 하나."""
        match effect:
            case CloseGate() | CancelRun():
                await self.apply(effect)
            case DropActions():
                await self._drop_actions()
            case CancelOpenOrders():
                return await self._cancel_orders(isinstance(step, DeleteStep), run)
            case ReclaimReservations():
                await self._reclaim()
            case SaveDeleted():
                await self._save_deleted()
            case _:
                await self._detach(effect)
        return Tally()

    async def _detach(
        self,
        effect: Unsubscribe
        | ReleaseVirtualExecutor
        | RevokeSignalKey
        | ClearSnapshot
        | RefundBudget,
    ) -> None:
        """삭제의 떼어내기 효과 하나."""
        ports, bot_id = self._ports, self._bot.bot_id
        match effect:
            case Unsubscribe():
                if ports.unsubscribe is not None:
                    ports.unsubscribe()
            case ReleaseVirtualExecutor():
                if ports.virtual is not None:
                    ports.virtual.unregister_bot(bot_id)
            case RevokeSignalKey():
                if ports.signal_keys is not None:
                    await ports.signal_keys.revoke(bot_id)
            case ClearSnapshot():
                if ports.snapshot is not None:
                    ports.snapshot.cleanup(bot_id)
            case RefundBudget():
                await self._refund_or_note()
            case _:
                assert_never(effect)

    async def _cancel_orders(self, wait: bool, run: int) -> Tally:
        """그 봇 열린 주문마다 취소하고 센다. ``wait`` 면 끝에 확인을 한 번 기다린다."""
        began = clock.monotonic()
        tracker, cancel = self._ports.tracker, self._ports.cancel_order
        if tracker is None or cancel is None:
            return Tally()
        try:
            records = await tracker.get_open_orders(self._bot.config.account_id)
        except Exception:
            logger.exception("봇 정지 — 열린 주문 조회 실패: %s", self._bot.bot_id)
            return Tally(lookup_failed=1)

        def stale() -> bool:
            return self._state().run != run

        ends: Counter[str] = Counter()
        sent: list[str] = []

        async def lane(orders: list[OrderTrackerRecord]) -> None:
            for record in orders:
                if stale():
                    logger.info(
                        "봇 정지 — 다음 실행이 시작돼 취소를 멈춤: %s", self._bot.bot_id
                    )
                    break
                try:
                    end = await cancel(record, wait, stale)
                    ends[end] += 1
                    if end == "sent":
                        sent.append(record.order_id)
                except Exception:
                    logger.exception(
                        "봇 정지 — 주문 취소 실패: %s %s",
                        self._bot.bot_id,
                        record.order_id,
                    )
                    ends["failed"] += 1

        mine = [r for r in records if r.bot_id == self._bot.bot_id]
        ordered = sorted(mine, key=lambda r: r.number_unknown)
        await in_lanes(ordered, lambda r: cancels_past_breaker(r.order_type), lane)
        if wait and sent and (confirmed := self._ports.confirmed) is not None:
            spent = clock.monotonic() - began + COUNT_SECONDS
            del ends["sent"]
            ends.update(
                await confirmed(
                    sent, min(CONFIRM_SECONDS, STEP_DEADLINE_SECONDS - spent)
                )
            )
        return Tally(
            cancelled=ends["cancelled"],
            failed=ends["failed"],
            skipped=ends["skipped"],
            awaiting_confirmation=ends["sent"],
        )

    async def _reclaim(self) -> None:
        """그 계좌의 Treasury에서 봇의 닫힌 주문의 예약을 회수한다."""
        manager = self._ports.treasury
        if manager is None:
            return
        try:
            treasury = manager.get(self._bot.config.account_id)
        except KeyError:
            return
        await treasury.reclaim_bot_reservations(self._bot.bot_id)

    async def _refund_or_note(self) -> None:
        """환수하고, 체결을 읽지 못해 멈췄으면 그 까닭을 적어 둔다."""
        self._unreadable_fills = False
        try:
            await self._refund()
        except UnreadableFillsError:
            self._unreadable_fills = True
            raise

    async def _refund(self) -> None:
        """제출 중이거나 열린 주문이 없으면 예산을 환수한다(없으면 모든 Treasury)."""
        unseen = await self._refuse_open_orders()
        manager = self._ports.treasury
        if manager is None:
            return
        bot_id = self._bot.bot_id
        released = 0.0
        try:
            released = await manager.get(self._bot.config.account_id).release_budget(
                bot_id
            )
        except KeyError:
            pass
        if released == 0.0:
            for treasury in manager.list_all():
                released = await treasury.release_budget(bot_id)
                if released > 0:
                    break
        if self._ports.tracker is not None:
            account_id = self._bot.config.account_id
            await self._ports.tracker.close_held(account_id, bot_id, unseen)
        if released > 0:
            logger.info("봇 삭제 시 예산 환수: %s -- %s", bot_id, f"{released:,.0f}")

    async def _refuse_open_orders(self) -> list[str]:
        """제출 중이거나 열린 주문이 남았으면 예외다. 행을 못 본 되살린 주문을 준다."""
        tracker, bot_id = self._ports.tracker, self._bot.bot_id
        reader = self._ports.pending_submits
        if reader is not None and (pending := reader()):
            ids = ", ".join(order_id or "주문 ID 없음" for order_id in pending)
            raise RuntimeError(
                f"제출 중인 주문이 있어 예산을 환수하지 않는다: {bot_id} — {ids}"
            )
        if tracker is None:
            return []
        records = await tracker.get_open_orders(self._bot.config.account_id)
        own = [r for r in records if r.bot_id == bot_id]
        unseen = [i for r in own if tracker.submissions.unseen(i := r.order_id)]
        own = [r for r in own if r.order_id not in unseen]
        closable = tracker.closable(own)
        left = [r.order_id for r in own if r.order_id not in closable]
        if left:
            raise RuntimeError(
                f"열린 주문이 남아 예산을 환수하지 않는다: {bot_id} — {', '.join(left)}"
            )
        return unseen

    async def _save_deleted(self) -> None:
        """삭제를 저장하고 관리자의 목록에서 뺀다."""
        if self._ports.db is not None:
            await self._ports.db.execute(
                "UPDATE bots SET status = ?, updated_at = datetime('now')"
                " WHERE bot_id = ?",
                (BotStatus.DELETED.value, self._bot.bot_id),
            )
        if self._ports.forget is not None:
            self._ports.forget()
        logger.info("봇 삭제 (soft delete): %s", self._bot.bot_id)

    def _mark_stop(self, at: datetime, state: Lifecycle) -> str:
        """저장할 글. 취소할 주문은 봇이 다시 돈 뒤의 첫 정지에서만 새로 적는다."""
        if state.desired is Desired.RUN:
            return stamp(at)
        if self._run is not None:
            self._run.stopped = True
        if state.run == self._marked_run:
            mark = self._mark
            self._mark = replace(mark, at=stamp(at, mark.last, mark.sent))
            return self._mark.at
        self._marked_run = state.run
        if state.shutting_down:
            self._mark = StopMark()
        else:
            mark = self._orders_now()
            self._mark = replace(mark, at=stamp(at, mark.last, mark.sent))
        return self._mark.at

    def unmarked(self, order_id: str) -> bool:
        """이 실행의 정지의 표지가 섰는데 그 주문의 ID가 없는지."""
        mark, stopped = self._mark, self._state().run == self._marked_run
        return stopped and bool(mark.last or mark.sent) and order_id not in mark.sent

    def _orders_now(self) -> StopMark:
        """지금 열렸거나 보냈거나 접수 여부를 모르는 주문의 표지. 못 읽으면 비었다."""
        ports, bot = self._ports, self._bot
        orders: set[str] = set()
        sent: set[str] = set()
        last = ""
        try:
            if ports.tracker is not None:
                last = ports.tracker.last_order_id
                opened = ports.tracker.get_open_orders_for_bot_sync(
                    bot.config.account_id, bot.bot_id
                )
                orders.update(record.order_id for record in opened)
                unknown = ports.tracker.submissions.unanswered(
                    bot.config.account_id, (SubmitStage.UNKNOWN,)
                )
                sent.update(o.order_id for o in unknown if o.bot_id == bot.bot_id)
            if ports.pending_submits is not None:
                sent.update(filter(None, ports.pending_submits()))
        except Exception:
            logger.exception("정지 때의 주문을 읽지 못함: %s", bot.bot_id)
            return StopMark()
        return StopMark("", frozenset(orders | sent), last, frozenset(sent))

    async def _save_desired(self, effect: SaveDesired, state: Lifecycle) -> None:
        """기한 안에서 바라는 상태를 쓴다. 기한을 넘긴 쓰기는 끊지 않고 쥔다."""
        stamped = self._mark_stop(clock.now(UTC), state)
        store = self._ports.desired
        if store is None:
            return
        bot_id = self._bot.bot_id
        ran = not state.never_ran
        write = asyncio.ensure_future(
            store.save(bot_id, effect.desired, effect.reason, ran=ran, at=stamped)
        )
        try:
            late = await self._wait({write}, SAVE_DEADLINE_SECONDS)
        finally:
            if not write.done():
                self._keep(write)
        if late:
            error: object = f"기한 {SAVE_DEADLINE_SECONDS:g}초를 넘김"
        elif (error := write.exception()) is None:
            return
        logger.error(
            "봇 바라는 상태 저장 실패: %s %s — %s", bot_id, effect.desired.value, error
        )
        if effect.desired is Desired.DELETE:
            await self._ports.eventbus.publish(
                NotificationEvent(
                    level="warning",
                    title=DELETE_SAVE_FAILED,
                    message=f"봇 `{bot_id}`",
                    category="bot",
                )
            )

    async def _publish(self, kind: PublishKind, state: Lifecycle) -> None:
        """그 종류의 봇 이벤트를 발행한다."""
        bot_id, account_id = self._bot.bot_id, self._bot.config.account_id
        message = self._bot.error_message or ""
        match kind:
            case PublishKind.STARTED:
                event: Any = BotStartedEvent(bot_id=bot_id, account_id=account_id)
            case PublishKind.STOPPED:
                event = BotStoppedEvent(bot_id=bot_id, account_id=account_id)
            case PublishKind.ERROR:
                event = BotErrorEvent(
                    bot_id=bot_id, account_id=account_id, error_message=message
                )
            case PublishKind.EXHAUSTED:
                event = BotRestartExhaustedEvent(
                    bot_id=bot_id,
                    account_id=account_id,
                    restart_attempts=state.attempts,
                    last_error=message,
                )
            case _:
                assert_never(kind)
        await self._ports.eventbus.publish(event)

    async def _notify(self, effect: Notify, state: Lifecycle) -> None:
        """그 종류의 알림 한 건을 낸다. 텔레그램이 요청한 정지는 알리지 않는다."""
        bot_id = self._bot.bot_id
        message = self._bot.error_message or ""
        match effect.kind:
            case NotifyKind.STARTED:
                level, title, text = "info", "봇 시작", f"봇 `{bot_id}` 실행 시작"
            case NotifyKind.STOPPED:
                if effect.reason is Reason.TELEGRAM:
                    return
                level, title = "info", "봇 중지"
                text = "\n".join(self._stopped_lines(effect.reason, state))
            case NotifyKind.ERROR:
                level, title, text = "error", "봇 에러", f"봇 `{bot_id}`\n{message}"
            case NotifyKind.EXHAUSTED:
                level, title = "error", "봇 재시작 한도 소진"
                text = f"봇 `{bot_id}` · {state.attempts}회 시도\n{message}"
            case NotifyKind.CLEANUP_FAILED:
                level, title = "warning", "봇 정리 미완 — 직접 확인 필요"
                lines = [f"봇 `{bot_id}`", _tally_line(state.tally)]
                lines.extend(steps_failed_lines(state.tally.steps_failed))
                if state.stage is Stage.DELETE_STALLED:
                    lines.append("삭제가 멈춤 — 다시 삭제하세요")
                text = "\n".join(lines)
            case _:
                assert_never(effect.kind)
        await self._ports.eventbus.publish(
            NotificationEvent(level=level, title=title, message=text, category="bot")
        )

    def _stopped_lines(self, reason: Reason | None, state: Lifecycle) -> list[str]:
        """정지 알림의 줄: 열린 주문을 취소한 정지면 정리의 줄을 붙인다."""
        lines = [f"봇 `{self._bot.bot_id}` 중지 완료"]
        plan = STOP_PLAN.get(reason, ()) if reason is not None else ()
        if StopStep.CANCEL_ORDERS in plan and self._ports.stop_lines is not None:
            lines.extend(self._ports.stop_lines(state.tally))
        return lines

    async def _clean_once(self, run: BotRun | None) -> None:
        """닫힌 채 멈춤의 한 번의 정리. 단계마다 실패를 따로 다루고 다음을 돈다."""
        lines = [f"봇 `{self._bot.bot_id}`"]
        failed = False
        if run is not None and run.task is not None:
            if await self._wait({run.task}, STEP_DEADLINE_SECONDS):
                lines.append("실행이 기한 안에 끝나지 않음")
            self._bot.call_on_stop(run)
        _, ok = await self._bounded(self._drop_actions(), "대기 액션 버림")
        failed |= not ok
        if not ok:
            lines.append("대기 액션 버림: 실패")
        orders = self._cancel_orders(False, self._state().run)
        tally, ok = await self._bounded(orders, "주문 취소")
        failed |= not ok
        if tally is not None:
            lines.append(_tally_line(tally))
        else:
            why = "기한 안에 끝나지 않음" if ok else "실패"
            lines.append(f"미체결 주문 취소: {why}")
        lines.append("서버를 다시 띄울 때까지 이 봇의 명령은 거부된다")
        title = "봇 감독자 결함 — 닫힌 채 멈춤"
        if failed:
            title = "봇 감독자 결함 — 정리 실패, 직접 확인 필요"
        await self._ports.eventbus.publish(
            NotificationEvent(
                level="error", title=title, message="\n".join(lines), category="bot"
            )
        )

    async def _bounded[T](
        self, coro: Coroutine[Any, Any, T], what: str
    ) -> tuple[T | None, bool]:
        """기한 안에서 기다린 (결과, 실패 아님). 기한을 넘기면 쥐고 (없음, 참)."""
        task = asyncio.ensure_future(coro)
        if await self._wait({task}, STEP_DEADLINE_SECONDS):
            self._keep(task)
            logger.warning(
                "봇 닫힌 채 멈춤의 %s가 기한을 넘김: %s", what, self._bot.bot_id
            )
            return None, True
        error = task.exception()
        if error is not None:
            logger.error(
                "봇 닫힌 채 멈춤의 %s 실패: %s — %r", what, self._bot.bot_id, error
            )
            return None, False
        return task.result(), True


def steps_failed_lines(steps_failed: int) -> list[str]:
    """예외로 끝난 정리 단계의 줄. 그런 단계가 없으면 빈 목록이다."""
    return [f"정리 단계 실패: {steps_failed}건"] if steps_failed else []


def _tally_line(tally: Tally) -> str:
    """집계의 한 줄. 건너뛴 주문과 확인을 기다리는 주문은 있을 때만 덧붙인다."""
    skipped = f", 건너뜀 {tally.skipped}건" if tally.skipped else ""
    if waiting := tally.awaiting_confirmation:
        skipped += f", 확인을 기다림 {waiting}건"
    return (
        f"미체결 주문 취소: {tally.cancelled}건 "
        f"(실패 {tally.failed}건, "
        f"조회 실패 {tally.lookup_failed}건, 미완 {tally.incomplete}건{skipped})"
    )
