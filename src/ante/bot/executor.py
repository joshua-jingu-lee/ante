"""봇 감독자의 효과를 실제 구성요소에 잇는 실행기.

실행, 종료 콜백, 스탑 주문, 주문의 취소, 예산, 저장, 이벤트, 알림에 잇는다."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from datetime import UTC
from typing import TYPE_CHECKING, Any, Protocol, assert_never

from ante.bot.config import BotStatus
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
    Effect,
    ExpireStops,
    LeaveOrdersToAccount,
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
from ante.core import clock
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
    from ante.gateway.stop_order import StopOrder, StopOrderManager
    from ante.strategy.snapshot import StrategySnapshot
    from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
    from ante.treasury.manager import TreasuryManager

logger = logging.getLogger(__name__)

_BUSY = (Stage.STOPPING, Stage.DELETING)
SAVE_DEADLINE_SECONDS = 5.0
"바라는 상태의 저장을 기다리는 기한. 넘긴 쓰기는 끊지 않고 쥔다."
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
    (``cancelled``, ``failed``, ``skipped``, ``closed``)를 낸다. 낡았으면 요청을 내기
    바로 앞에서 ``skipped`` 로 멈춘다. ``forget`` 은 삭제를
    저장한 뒤 관리자의 목록에서 봇을 뺀다. ``leave_orders`` 는 (계좌, 만료한 스탑
    주문)을 계좌의 정리에 넘긴다. ``stop_lines`` 는 정지 알림에 붙일 정리의 줄을 낸다.
    ``desired`` 는 바라는 상태의 저장소다. ``pending_submits`` 는 부를 때마다 지금 제출
    중인 그 봇의 주문 ID를 낸다.
    """

    eventbus: EventBus
    db: Database | None = None
    stop_orders: StopOrderManager | None = None
    tracker: OrderTracker | None = None
    cancel_order: (
        Callable[[OrderTrackerRecord, bool, Callable[[], bool]], Awaitable[str]] | None
    ) = None
    treasury: TreasuryManager | None = None
    signal_keys: SignalKeyManager | None = None
    snapshot: StrategySnapshot | None = None
    virtual: VirtualRelease | None = None
    channels: SignalChannelRegistry | None = None
    unsubscribe: Callable[[], None] | None = None
    forget: Callable[[], None] | None = None
    leave_orders: Callable[[str, list[StopOrder]], None] | None = None
    stop_lines: Callable[[Tally, tuple[StopOrder, ...]], list[str]] | None = None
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
    ) -> None:
        self._bot = bot
        self._ports = ports
        self._sleep = sleep
        self._sup: Supervised | None = None
        self._run: BotRun | None = None
        self._orphans: set[asyncio.Task[Any]] = set()
        self._stops: list[StopOrder] = []
        self._left: list[StopOrder] = []
        self._busy = False
        self._unreadable_fills = False

    @property
    def orphans(self) -> frozenset[asyncio.Task[Any]]:
        """끊지 않고 쥐고 있는 끝나지 않은 태스크들."""
        return frozenset(self._orphans)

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

    def _observe(self) -> Lifecycle:
        """정리에 새로 들어가면 모은 스탑 주문을 비운다."""
        state = self._state()
        busy = state.stage in _BUSY
        if busy and not self._busy:
            self._stops = []
        self._busy = busy
        return state

    def details(self) -> tuple[StopOrder, ...]:
        """지금의 정리가 만료한 스탑 주문들."""
        return tuple(self._stops)

    async def apply(self, effect: Effect) -> None:
        """단계 밖의 효과 하나(와 실행 끝냄의 효과)를 실행한다."""
        state = self._observe()
        match effect:
            case StartRun() | CloseGate() | CancelRun() | CallOnStop():
                self._apply_run(effect, state)
            case ExpireStops():
                await self._expire_now(effect.reason)
            case LeaveOrdersToAccount():
                self._leave()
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
        state = self._observe()
        return self._step(step, effects, state.run)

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

    async def _expire(self, reason: Reason) -> list[StopOrder]:
        """대기 액션을 버리고 봇의 스탑 주문을 만료시킨다."""
        dropped = self._bot._ctx._drain_actions()
        if dropped:
            logger.warning(
                "봇 정지 — 대기 액션 %d건 버림: %s", len(dropped), self._bot.bot_id
            )
        manager = self._ports.stop_orders
        if manager is None:
            return []
        why = (
            "account_suspended" if reason is Reason.ACCOUNT_SUSPENDED else "bot_stopped"
        )
        return await manager.expire_for_bot(self._bot.bot_id, why)

    async def _expire_now(self, reason: Reason) -> None:
        """단계 밖의 스탑 만료: 기한 안에서 기다리고 넘으면 쥐고 떠난다."""
        task = asyncio.ensure_future(self._expire(reason))
        if await self._wait({task}, STEP_DEADLINE_SECONDS):
            self._keep(task)
            logger.warning("봇 스탑 주문 만료가 기한을 넘김: %s", self._bot.bot_id)
            return
        if task.exception() is not None:
            logger.error(
                "봇 스탑 주문 만료 실패: %s — %r", self._bot.bot_id, task.exception()
            )
            return
        self._left.extend(task.result())

    def _leave(self) -> None:
        """만료한 스탑 주문을 계좌의 정리에 넘긴다."""
        left, self._left = self._left, []
        if self._ports.leave_orders is not None:
            self._ports.leave_orders(self._bot.config.account_id, left)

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
            case ExpireStops():
                stops = self._stops
                expired = await self._expire(effect.reason)
                self._expire_in_step(stops, expired, effect.reason)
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

    def _expire_in_step(
        self, stops: list[StopOrder], expired: list[StopOrder], reason: Reason
    ) -> None:
        """만료한 스탑을 그 단계의 정리의 목록에, 계좌 정지면 계좌의 정리에도 모은다."""
        stops.extend(expired)
        leave = self._ports.leave_orders
        if expired and reason is Reason.ACCOUNT_SUSPENDED and leave is not None:
            if asyncio.current_task() in self._orphans:
                logger.warning(
                    "버린 단계의 늦은 스탑 만료 %d건 — 계좌에 넘기지 않는다: %s",
                    len(expired),
                    self._bot.bot_id,
                )
                return
            leave(self._bot.config.account_id, list(expired))

    async def _cancel_orders(self, wait: bool, run: int) -> Tally:
        """그 봇 열린 주문마다 취소를 요청하고 센다. 다음 실행이 시작됐으면 멈춘다."""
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

        tally = Tally()
        for record in [r for r in records if r.bot_id == self._bot.bot_id]:
            if stale():
                logger.info(
                    "봇 정지 — 다음 실행이 시작돼 취소를 멈춤: %s", self._bot.bot_id
                )
                break
            try:
                outcome = await cancel(record, wait, stale)
            except Exception:
                logger.exception(
                    "봇 정지 — 주문 취소 실패: %s %s", self._bot.bot_id, record.order_id
                )
                outcome = "failed"
            if outcome == "cancelled":
                tally = tally + Tally(cancelled=1)
            elif outcome == "failed":
                tally = tally + Tally(failed=1)
            elif outcome == "skipped":
                tally = tally + Tally(skipped=1)
        return tally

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
        await self._refuse_open_orders()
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
        if released > 0:
            logger.info("봇 삭제 시 예산 환수: %s -- %s", bot_id, f"{released:,.0f}")

    async def _refuse_open_orders(self) -> None:
        """제출 중인 주문, 추적기의 열린 주문의 차례로 읽어 남았으면 예외를 낸다."""
        tracker, bot_id = self._ports.tracker, self._bot.bot_id
        reader = self._ports.pending_submits
        if reader is not None and (pending := reader()):
            ids = ", ".join(order_id or "주문 ID 없음" for order_id in pending)
            raise RuntimeError(
                f"제출 중인 주문이 있어 예산을 환수하지 않는다: {bot_id} — {ids}"
            )
        if tracker is None:
            return
        records = await tracker.get_open_orders(self._bot.config.account_id)
        left = [r.order_id for r in records if r.bot_id == bot_id]
        if left:
            raise RuntimeError(
                f"열린 주문이 남아 예산을 환수하지 않는다: {bot_id} — {', '.join(left)}"
            )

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

    async def _save_desired(self, effect: SaveDesired, state: Lifecycle) -> None:
        """기한 안에서 바라는 상태를 쓴다. 기한을 넘긴 쓰기는 끊지 않고 쥔다."""
        store = self._ports.desired
        if store is None:
            return
        bot_id = self._bot.bot_id
        ran = not state.never_ran
        write = asyncio.ensure_future(
            store.save(bot_id, effect.desired, effect.reason, ran=ran)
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
            lines.extend(self._ports.stop_lines(state.tally, self.details()))
        return lines

    async def _clean_once(self, run: BotRun | None) -> None:
        """닫힌 채 멈춤의 한 번의 정리. 단계마다 실패를 따로 다루고 다음을 돈다."""
        lines = [f"봇 `{self._bot.bot_id}`"]
        failed = False
        if run is not None and run.task is not None:
            if await self._wait({run.task}, STEP_DEADLINE_SECONDS):
                lines.append("실행이 기한 안에 끝나지 않음")
            self._bot.call_on_stop(run)
        expired, ok = await self._bounded(self._expire(Reason.COMMAND), "스탑 만료")
        failed |= not ok
        lines.append(f"스탑 주문 만료: {_count(expired, ok)}")
        orders = self._cancel_orders(False, self._state().run)
        tally, ok = await self._bounded(orders, "주문 취소")
        failed |= not ok
        if tally is not None:
            lines.append(_tally_line(tally))
        else:
            lines.append(f"미체결 주문 취소: {_count(None, ok)}")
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


def _count(expired: list[StopOrder] | None, ok: bool) -> str:
    """정리의 한 줄의 값: 실패, 기한 넘김, 건수."""
    if not ok:
        return "실패"
    return "기한 안에 끝나지 않음" if expired is None else f"{len(expired)}건"


def steps_failed_lines(steps_failed: int) -> list[str]:
    """예외로 끝난 정리 단계의 줄. 그런 단계가 없으면 빈 목록이다."""
    return [f"정리 단계 실패: {steps_failed}건"] if steps_failed else []


def _tally_line(tally: Tally) -> str:
    """집계의 한 줄. 건너뛴 주문이 있을 때만 그 수를 덧붙인다."""
    skipped = f", 건너뜀 {tally.skipped}건" if tally.skipped else ""
    return (
        f"미체결 주문 취소: {tally.cancelled}건 "
        f"(실패 {tally.failed}건, "
        f"조회 실패 {tally.lookup_failed}건, 미완 {tally.incomplete}건{skipped})"
    )
