"""Bot — 전략을 실행하는 개별 봇."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime
from functools import partial
from itertools import groupby
from typing import TYPE_CHECKING, Any, TypeVar

from ante.bot.cancel_lanes import in_lanes
from ante.bot.config import BotConfig, BotStatus
from ante.bot.exceptions import BotError, BotStateConflict
from ante.bot.hook_line import HookLine, HookWork
from ante.bot.lifecycle import ALIVE_SHOWN, Reason, RunEnd
from ante.bot.outbound import Answer, Kind, Phase, admit, phase_of
from ante.bot.run import BotRun
from ante.broker.order_types import cancels_past_breaker
from ante.core import clock
from ante.eventbus.events import BotStepCompletedEvent, OrderFilledEvent
from ante.eventbus.fill_dedup_guard import FillDedupGuard

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus
    from ante.strategy.base import Signal, Strategy
    from ante.strategy.context import StrategyContext

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_Hook = Callable[..., Awaitable[None]]
_ACTION_KINDS = {"cancel": Kind.CANCEL, "modify": Kind.MODIFY}
_DRAWN_KINDS = {"cancel": Kind.DRAWN_CANCEL, "modify": Kind.DRAWN_MODIFY}


class Bot:
    """전략을 실행하는 개별 봇.

    각 봇은 독립 asyncio.Task로 실행되며,
    주기적으로 on_step()을 호출하여 Signal을 수집하고
    OrderRequestEvent로 변환하여 EventBus에 발행한다.
    """

    def __init__(
        self,
        config: BotConfig,
        strategy_cls: type[Strategy],
        ctx: StrategyContext,
        eventbus: EventBus,
        exchange: str = "",
        trading_mode: str = "",
        currency: str = "",
        signal_lock: asyncio.Lock | None = None,
        blocked: Callable[[], bool] | None = None,
        stop_reason: Callable[[], Reason | None] | None = None,
        deleting: Callable[[], bool] | None = None,
        status: BotStatus = BotStatus.CREATED,
    ) -> None:
        self.config = config
        self.bot_id = config.bot_id
        self.exchange = exchange
        self.trading_mode = trading_mode
        self.currency = currency
        self._strategy_cls = strategy_cls
        self._bound_strategy_id = config.strategy_id
        self._ctx = ctx
        self._eventbus = eventbus
        self._signal_lock = signal_lock or asyncio.Lock()
        self._blocked = blocked
        self._stop_reason = stop_reason
        self._deleting = deleting

        self.status = status
        self.strategy: Strategy | None = None
        self.started_at: datetime | None = None
        self.stopped_at: datetime | None = None
        self.error_message: str | None = None
        self._max_consecutive_failures: int = 3
        self._fill_dedup_guard = FillDedupGuard()
        self._run = BotRun(0)
        self._strategy_stopped: bool = False
        self._own_tasks: set[asyncio.Task[Any] | None] = set()
        self._fill_line = HookLine(self.bot_id, "on_fill", eventbus.publish)
        self._update_line = HookLine(self.bot_id, "on_order_update", eventbus.publish)

    @property
    def deleting(self) -> bool:
        """삭제의 의도가 받아들여진 봇인가. 삭제가 끝난 뒤에도 참이다."""
        return self._deleting is not None and self._deleting()

    def begin_run(self, number: int) -> BotRun:
        """전략을 새로 만들어 ``on_start`` 를 부르고 감독되는 루프의 실행을 띄운다.

        상태를 쓰지 않고 이벤트를 내지 않는다. 검사와 버리기와 생성자와
        ``on_start`` 가운데 무엇이 실패하면 쥐고 있던 실행이 열려 있을 때 그
        실행에 끝을 적고 예외를 올린다(쥔 실행은 바꾸지 않는다). ``on_start`` 가
        실패하면 그 인스턴스에 ``on_stop`` 을 곧바로 부른다.
        """
        held = self._run
        started = False
        try:
            if self._bound_strategy_id != self.config.strategy_id:
                raise BotError(
                    f"봇에 묶인 전략과 설정의 전략이 다릅니다: {self.bot_id} "
                    f"(묶인 전략: {self._bound_strategy_id}, "
                    f"설정: {self.config.strategy_id})"
                )
            self._discard_strategy()
            self.strategy = self._strategy_cls(ctx=self._ctx)
            self._strategy_stopped = False
            try:
                self.strategy.on_start()
            except Exception:
                self._stop_and_drop(
                    self.strategy,
                    "on_stop 실패 — 시작에 실패한 인스턴스를 버린다: %s",
                    dropped="시작 실패 인스턴스 — on_stop 대기 액션 %d건 버림: %s",
                )
                raise
            started = True
        finally:
            if not started and not held.orders_closed:
                held.end = RunEnd.EXCEPTION
        run = self._run = BotRun(number)
        self.started_at = clock.now(UTC)
        run.begin(self._owned(self._supervised_loop, run), name=f"bot_{self.bot_id}")
        self._update_line.renew()
        return run

    def cut_hooks(self, kept: Collection[str] | None = None) -> set[asyncio.Task[None]]:
        """훅의 줄을 닫고 도는 일을 끊는다(``HookLine.cut``). 끝나지 않은 것을 낸다."""
        return self._fill_line.cut(kept) | self._update_line.cut(kept)

    async def _owned(self, work: Callable[..., Awaitable[_T]], *args: Any) -> _T:
        """지금의 태스크를 제 태스크로 적고 돌린다. 거기서 낸 이벤트의 훅은 제자리다."""
        task = asyncio.current_task()
        fresh = task not in self._own_tasks
        self._own_tasks.add(task)
        try:
            return await work(*args)
        finally:
            if fresh:
                self._own_tasks.discard(task)

    async def _call_hook(
        self, line: HookLine, hook: _Hook, told: Any, order: str
    ) -> None:
        """제 태스크가 낸 것이면 훅을 그 자리에서 부르고, 남이 낸 것이면 줄에 넣는다."""
        if asyncio.current_task() not in self._own_tasks:
            line.put(order, partial(self._in_line, hook, told))
        elif self.strategy is not None:
            await hook(told)

    async def _in_line(self, hook: _Hook, told: object, work: HookWork) -> None:
        """줄의 일: 차례가 왔을 때의 인스턴스로 훅을 부른다. 없으면 버린다."""
        if self.strategy is None:
            args = (work.hook, self.bot_id, work.order_id)
            logger.warning("전략 없음 — %s 버림: %s (%s)", *args)
            self._fill_dedup_guard.unsee(getattr(told, "fill_dedup_key", ""))
            return
        work.begun = True
        await self._owned(hook, told, work)

    def call_on_stop(self, run: BotRun) -> None:
        """지금의 실행이면 전략의 ``on_stop`` 을 실행마다 한 번 부른다(예외는 로그)."""
        if self._run is not run or self.strategy is None or self._strategy_stopped:
            return
        self._stop_and_drop(self.strategy, "on_stop 실패 — 정지는 마친다: %s")

    def rebind_strategy(self, strategy_id: str, strategy_cls: type[Strategy]) -> None:
        """전략 클래스와 묶인 전략 ID를 함께 바꾸고 전략 인스턴스를 비운다."""
        if self.status in ALIVE_SHOWN:
            raise BotStateConflict(
                f"실행 중인 봇의 전략은 바꿀 수 없습니다: {self.bot_id} "
                f"(현재: {self.status.value})"
            )
        self._strategy_cls = strategy_cls
        self._bound_strategy_id = strategy_id
        self._discard_strategy()
        self.strategy = None

    def _discard_strategy(self) -> None:
        """버리는 전략의 ``on_stop`` 을 한 번 부르고 그것이 더한 대기 액션은 버린다."""
        if self.strategy is None or self._strategy_stopped:
            return
        self._stop_and_drop(
            self.strategy, "on_stop 실패 — 옛 전략 인스턴스를 버린다: %s"
        )

    def _stop_and_drop(
        self,
        strategy: Strategy,
        failed: str,
        dropped: str = "옛 전략 인스턴스 버림 — on_stop 대기 액션 %d건 버림: %s",
    ) -> None:
        """``on_stop`` 을 부르고 그것이 더한 대기 액션만 버린다."""
        self._strategy_stopped = True
        kept = self._ctx._drain_actions()
        try:
            strategy.on_stop()
        except Exception:
            logger.exception(failed, self.bot_id)
        finally:
            added = self._ctx._drain_actions()
            if added and admit(Kind.ON_STOP, self._phase(self._run)) is Answer.DROP:
                logger.warning(dropped, len(added), self.bot_id)
                added = []
            self._ctx._pending_actions.extend([*kept, *added])

    def _phase(self, run: BotRun | None) -> Phase:
        """그 실행(콜백이 시작될 때의 것)에서 본 봇의 때."""
        return phase_of(
            blocked=self._blocked is not None and self._blocked(),
            deleting=self.deleting,
            closed=run is None or self._run is not run or run.orders_closed,
        )

    def _keeps(self, action: str, run: object) -> bool:
        """콜백의 범위가 넣는 액션을 대기 액션으로 두는가."""
        held = run if isinstance(run, BotRun) else None
        return admit(_ACTION_KINDS[action], self._phase(held)) is Answer.KEEP

    async def _in_scope(self, name: str, call: Awaitable[_T]) -> _T:
        """체결과 주문 갱신의 콜백을 그 범위 안에서 기다리고 버린 액션을 경고한다."""
        token = self._ctx._open_scope(self._run, self._keeps)
        try:
            return await call
        finally:
            gone = self._ctx._close_scope(token)
            if gone:
                logger.warning(
                    "주문 닫힘 — %s 대기 액션 %d건 버림: %s (%s)",
                    name,
                    len(gone),
                    self.bot_id,
                    ", ".join(map(str, gone)),
                )

    def _supervised_open(self, run: BotRun) -> bool:
        """감독되는 실행이 지금의 것이고 그 관문이 열려 있고 막힘이 없다."""
        if self._run is not run or run.orders_closed:
            return False
        return self._blocked is None or not self._blocked()

    async def _step_event(
        self,
        run: BotRun,
        result: str,
        message: str,
        signal_count: int,
        duration_ms: int,
    ) -> bool:
        """실행이 열려 있으면 스텝 결과의 이벤트를 내고, 낸 뒤에도 열려 있으면 참."""
        if not self._supervised_open(run):
            return False
        await self._publish_step(result, message, signal_count, duration_ms)
        return self._supervised_open(run)

    async def _publish_step(
        self, result: str, message: str, signal_count: int, duration_ms: int
    ) -> None:
        """스텝 결과의 이벤트를 확인 없이 낸다."""
        await self._eventbus.publish(
            BotStepCompletedEvent(
                bot_id=self.bot_id,
                account_id=self.config.account_id,
                result=result,
                message=message,
                signal_count=signal_count,
                duration_ms=duration_ms,
            )
        )

    def _supervised_limit(self, run: BotRun, kind: RunEnd, message: str) -> bool:
        """연속 실패가 한도에 닿았으면 실행의 끝을 적고 참."""
        if run.consecutive_failures < self._max_consecutive_failures:
            return False
        run.end = kind
        self.error_message = message
        return True

    async def _supervised_loop(self, run: BotRun) -> None:
        """감독되는 실행의 루프. 상태를 쓰지 않고 끝은 실행의 태스크로 알린다."""
        started: list[float] = []
        try:
            while self._supervised_open(run):
                if not await self._supervised_step(run, started):
                    return
                await asyncio.sleep(self.config.interval_seconds)
        except asyncio.CancelledError:
            if self._supervised_open(run):
                run.end = RunEnd.CANCELLED
            raise
        except Exception as e:
            if not self._supervised_open(run):
                logger.warning(
                    "루프 예외 무시: 봇 %s 세대 %d (주문 닫힘 또는 옛 세대) — %s",
                    self.bot_id,
                    run.number,
                    e,
                    exc_info=True,
                )
                raise
            run.end = RunEnd.EXCEPTION
            self.error_message = str(e)
            logger.exception("봇 오류: %s", self.bot_id)
            took = int((clock.monotonic() - started[-1]) * 1000) if started else 0
            await self._publish_step("error", str(e), 0, took)
            raise

    async def _supervised_step(self, run: BotRun, started: list[float]) -> bool:
        """감독되는 실행의 한 스텝. 실행을 이어 가면 참."""
        started.clear()
        context = {
            "timestamp": clock.now(UTC),
            "portfolio": self._ctx.get_positions(),
            "balance": self._ctx.get_balance(),
        }
        async with self._signal_lock:
            if not self._supervised_open(run):
                return False
            started.append(clock.monotonic())
            try:
                signals = await asyncio.wait_for(
                    self.strategy.on_step(context),  # type: ignore[union-attr]
                    timeout=self.config.step_timeout_seconds,
                )
            except TimeoutError:
                if not self._supervised_open(run):
                    return False
                return await self._supervised_timeout(run, started[-1])
            took = int((clock.monotonic() - started[-1]) * 1000)
            return await self._supervised_signals(run, signals, took)

    async def _supervised_timeout(self, run: BotRun, step_start: float) -> bool:
        """스텝 시간 초과 하나를 센다. 실행을 이어 가면 참."""
        limit = self._max_consecutive_failures
        failures = run.consecutive_failures + 1
        count = f"({failures}/{limit})"
        logger.warning("on_step 타임아웃: %s (%d/%d)", self.bot_id, failures, limit)
        took = int((clock.monotonic() - step_start) * 1000)
        if not await self._step_event(
            run, "timeout", f"on_step timeout {count}", 0, took
        ):
            return False
        run.consecutive_failures = failures
        if failures >= limit:
            logger.error("연속 타임아웃 한도 초과 — 봇 ERROR 전이: %s", self.bot_id)
        return not self._supervised_limit(
            run, RunEnd.TIMEOUT_LIMIT, f"연속 타임아웃 한도 초과 {count}"
        )

    async def _supervised_signals(
        self, run: BotRun, signals: list[Signal], took: int
    ) -> bool:
        """한 스텝의 시그널을 낸다. 실행을 이어 가면 참."""
        overflow = len(signals) > self.config.max_signals_per_step
        if not self._supervised_open(run):
            return False
        if overflow:
            message = (
                "Signal count exceeded: "
                f"{len(signals)} > {self.config.max_signals_per_step}"
            )
            logger.warning(
                "Signal 수 초과: %s (%d > %d, 연속 %d/%d)",
                self.bot_id,
                len(signals),
                self.config.max_signals_per_step,
                run.consecutive_failures + 1,
                self._max_consecutive_failures,
            )
            pending = self._ctx._drain_actions()
            dropped = sum(a.action == "modify" for a in pending)
            if dropped:
                logger.warning(
                    "Signal 수 초과 — 정정 액션 %d건 버림: %s", dropped, self.bot_id
                )
            cancels = [a for a in pending if a.action == "cancel"]
            await self._publish_actions(cancels, run=run)
            if not await self._step_event(
                run, "signal_overflow", message, len(signals), took
            ):
                return False
            run.consecutive_failures += 1
            return not self._supervised_limit(run, RunEnd.SIGNAL_LIMIT, message)
        run.consecutive_failures = 0
        await self._publish_signals(signals, run=run)
        if not self._supervised_open(run):
            return False
        await self._publish_actions(self._ctx._drain_actions(), run=run)
        return await self._step_event(
            run, "success", f"signals={len(signals)}", len(signals), took
        )

    async def on_order_filled(self, event: object) -> None:
        """체결 통보(`OrderFilledEvent`, 자기 bot_id만)를 전략에 전달.

        outbox at-least-once 재전달 시 같은 fill 의 전략 follow-up 이
        이중 발행되지 않도록 bounded dedup 한다. 비빈키 ``fill_dedup_key`` 가
        이미 처리됐으면 follow-up 을 skip(early-return). 빈키(outbox 없는
        구성의 직접발행 = 재전달 없는 단발 경로)는 가드 비대상으로 항상 처리한다.
        ``fill_dedup_key`` 를 ``strategy.on_fill`` dict 로 전달해 전략이 자체
        dedup 할 수 있게 한다(보장은 사용자 코드 책임 = known-limitation).
        """
        if not isinstance(event, OrderFilledEvent) or event.bot_id != self.bot_id:
            return
        if event.fill_dedup_key and self._fill_dedup_guard.seen_or_add(
            event.fill_dedup_key
        ):
            return

        await self._call_hook(self._fill_line, self._fill, event, event.order_id)

    async def _fill(
        self, event: OrderFilledEvent, work: HookWork | None = None
    ) -> None:
        """체결을 전략에 전하고 후속 주문을 낸다."""
        run = self._run
        follow_up = await self._in_scope(
            "on_fill",
            self.strategy.on_fill(  # type: ignore[union-attr]
                {
                    "order_id": event.order_id,
                    "symbol": event.symbol,
                    "side": event.side,
                    "quantity": event.quantity,
                    "price": event.price,
                    "timestamp": event.timestamp,
                    "fill_dedup_key": event.fill_dedup_key,
                }
            ),
        )
        await self._publish_signals(
            follow_up or [], run=run, kind=Kind.FOLLOW_UP, work=work
        )

    async def on_order_update(self, event: object) -> None:
        """주문 상태 변경 통보를 전략에 전달."""
        from ante.eventbus.events import (
            OrderCancelFailedEvent,
            OrderCancelledEvent,
            OrderFailedEvent,
            OrderModifyExecutedEvent,
            OrderModifyRejectedEvent,
            OrderRejectedEvent,
            OrderSubmittedEvent,
        )

        if getattr(event, "bot_id", None) != self.bot_id:
            return

        update: dict[str, Any] = {}
        if isinstance(event, OrderSubmittedEvent):
            update = {
                "order_id": event.order_id,
                "status": "submitted",
                "symbol": event.symbol,
                "side": event.side,
            }
        elif isinstance(event, OrderRejectedEvent):
            update = {
                "order_id": event.order_id,
                "status": "rejected",
                "symbol": event.symbol,
                "side": event.side,
                "reason": event.reason,
            }
        elif isinstance(event, OrderCancelledEvent):
            update = {
                "order_id": event.order_id,
                "status": "cancelled",
                "symbol": event.symbol,
                "side": event.side,
                "reason": event.reason,
            }
        elif isinstance(event, OrderFailedEvent):
            update = {
                "order_id": event.order_id,
                "status": "failed",
                "symbol": event.symbol,
                "side": event.side,
                "reason": event.error_message,
            }
        elif isinstance(event, OrderCancelFailedEvent) and not event.retry:
            update = {
                "order_id": event.order_id,
                "status": "cancel_failed",
                "symbol": event.symbol,
                "side": event.side,
                "reason": event.error_message,
            }
        elif isinstance(event, OrderModifyExecutedEvent):
            update = {
                "order_id": event.order_id,
                "status": "modified",
                "symbol": event.symbol,
                "side": event.side,
                "quantity": event.quantity,
                "reason": event.reason,
            }
        elif isinstance(event, OrderModifyRejectedEvent):
            update = {
                "order_id": event.order_id,
                "status": "modify_rejected",
                "symbol": event.symbol,
                "side": event.side,
                "reason": event.reason,
            }

        if update:
            order_id = update["order_id"]
            await self._call_hook(self._update_line, self._update, update, order_id)

    async def _update(self, update: dict[str, Any], _: HookWork | None = None) -> None:
        """주문의 갱신을 전략에 전한다."""
        await self._in_scope(
            "on_order_update",
            self.strategy.on_order_update(update),  # type: ignore[union-attr]
        )

    async def on_external_signal(self, event: object) -> None:
        """외부 시그널 수신 → 전략의 on_data()로 전달.

        accepts_external_signals=False인 전략은 시그널을 무시한다.

        **non-reentrancy 감사(asyncio.Lock 은 non-reentrant)**: lock 보유 중
        ``_publish_signals`` 가 publish 하는 ``OrderRequestEvent`` 의 핸들러가
        동일 bot ``ExternalSignalEvent`` 를 재발행하지 않는다(재발행하면
        deadlock). ``ExternalSignalEvent`` 는 ``SignalChannel._handle_signal``
        에서만 publish 된다(grep invariant).
        """
        from ante.eventbus.events import ExternalSignalEvent

        if not isinstance(event, ExternalSignalEvent):
            return
        run = self._run
        if not self.strategy or event.bot_id != self.bot_id:
            return

        if not self.strategy.meta.accepts_external_signals:
            logger.warning(
                "외부 시그널 거부: 봇 %s 전략 %s — accepts_external_signals=False"
                " signal_id=%s",
                self.bot_id,
                self.strategy.meta.name,
                event.signal_id,
            )
            return

        if self.status != BotStatus.RUNNING:
            logger.warning(
                "외부 시그널 거부: 봇 %s 상태 %s (RUNNING 아님) signal_id=%s",
                self.bot_id,
                self.status.value,
                event.signal_id,
            )
            return

        async with self._signal_lock:
            if self.status != BotStatus.RUNNING:
                logger.warning(
                    "외부 시그널 거부: 봇 %s 상태 %s (잠금 대기 중 RUNNING 이탈)"
                    " signal_id=%s",
                    self.bot_id,
                    self.status.value,
                    event.signal_id,
                )
                return
            if self._run is not run:
                logger.warning(
                    "외부 시그널 거부: 봇 %s 세대 %d → %d (잠금 대기 중 재시작)"
                    " signal_id=%s",
                    self.bot_id,
                    run.number,
                    self._run.number,
                    event.signal_id,
                )
                return
            if run.orders_closed:
                logger.warning(
                    "외부 시그널 거부: 봇 %s 세대 %d (잠금 대기 중 주문 닫힘)"
                    " signal_id=%s",
                    self.bot_id,
                    run.number,
                    event.signal_id,
                )
                return
            follow_up = await self.strategy.on_data(
                {
                    "signal_id": event.signal_id,
                    "symbol": event.symbol,
                    "action": event.action,
                    "reason": event.reason,
                    "confidence": event.confidence,
                    "metadata": event.metadata,
                    "timestamp": event.timestamp,
                }
            )
            await self._owned(partial(self._publish_signals, follow_up or [], run=run))

    async def _publish_signals(
        self,
        signals: list[Signal],
        *,
        run: BotRun,
        kind: Kind = Kind.NEW_ORDER,
        work: HookWork | None = None,
    ) -> None:
        """Signal → OrderRequestEvent 변환 + EventBus 발행(시그널마다 판정)."""
        from ante.eventbus.events import OrderRequestEvent

        for index, signal in enumerate(signals):
            phase = self._phase(run)
            if work is not None and work.over and phase is not Phase.DELETING:
                phase = Phase.BLOCKED
            if admit(kind, phase) is not Answer.SEND:
                self._log_dropped(kind, phase, run, len(signals) - index)
                return
            await self._send(
                work,
                OrderRequestEvent(
                    bot_id=self.bot_id,
                    account_id=self.config.account_id,
                    strategy_id=self.config.strategy_id,
                    symbol=signal.symbol,
                    side=signal.side,
                    quantity=signal.quantity,
                    order_type=signal.order_type,
                    price=signal.price,
                    stop_price=signal.stop_price,
                    reason=signal.reason,
                    exchange=self.exchange,
                ),
            )

    async def _send(self, work: HookWork | None, event: Any) -> None:
        """주문 요청을 낸다. 줄의 일이면 그 주문을 적어 둔다."""
        if work is not None:
            work.order = str(event.event_id)
        await self._eventbus.publish(event)

    def _log_dropped(self, kind: Kind, phase: Phase, run: BotRun, count: int) -> None:
        """버린 시그널의 경고 한 줄(후속 주문과 새 주문의 글)."""
        if kind is Kind.FOLLOW_UP:
            why = "정지를 처리하는 중" if phase is Phase.BLOCKED else "삭제 중"
            logger.warning(
                "후속 주문 요청 버림: 봇 %s 시그널 %d건 (%s)", self.bot_id, count, why
            )
        elif phase in (Phase.BLOCKED, Phase.DELETING):
            why = "정지를 처리하는 중" if phase is Phase.BLOCKED else "삭제 중"
            logger.warning(
                "주문 요청 버림: 봇 %s 시그널 %d건 (%s)", self.bot_id, count, why
            )
        else:
            logger.warning(
                "주문 요청 버림: 봇 %s 시그널 %d건 (주문 닫힘 %s, 세대 %d → %d)",
                self.bot_id,
                count,
                self._run.orders_closed,
                run.number,
                self._run.number,
            )

    def _past_breaker(self, actions: list[Any]) -> set[str]:
        """이어진 취소 가운데 차단기를 보지 않는 것의 주문. 읽지 못하면 없는 것이다."""
        if len(actions) < 2 or actions[0].action != "cancel":
            return set()
        try:
            orders = self._ctx.get_open_orders()
            past = [o for o in orders if cancels_past_breaker(o.get("order_type", ""))]
            return {o["order_id"] for o in past}
        except Exception:
            logger.warning("열린 주문을 읽지 못함: %s", self.bot_id, exc_info=True)
            return set()

    async def _publish_actions(self, actions: list[Any], *, run: BotRun) -> None:
        """꺼낸 OrderAction을 발행 직전에 하나씩 판정해 EventBus 이벤트로 낸다."""
        from ante.eventbus.events import OrderCancelEvent, OrderModifyEvent

        dropped: list[str] = []

        async def lane(part: list[Any]) -> None:
            for action in part:
                kind = _DRAWN_KINDS.get(action.action)
                if kind is not None and admit(kind, self._phase(run)) is Answer.DROP:
                    dropped.append(action.order_id)
                elif action.action == "cancel":
                    await self._eventbus.publish(
                        OrderCancelEvent(
                            bot_id=self.bot_id,
                            account_id=self.config.account_id,
                            strategy_id=self.config.strategy_id,
                            order_id=action.order_id,
                            reason=action.reason,
                        )
                    )
                elif action.action == "modify":
                    await self._eventbus.publish(
                        OrderModifyEvent(
                            bot_id=self.bot_id,
                            account_id=self.config.account_id,
                            strategy_id=self.config.strategy_id,
                            order_id=action.order_id,
                            quantity=action.quantity or 0.0,
                            price=action.price,
                            reason=action.reason,
                        )
                    )

        async def batch(part: list[Any]) -> None:
            past = self._past_breaker(part)
            await in_lanes(
                part, lambda a: a.order_id in past, lambda own: self._owned(lane, own)
            )

        try:
            for _, group in groupby(actions, lambda a: a.action == "cancel"):
                await batch(list(group))
        finally:
            if dropped:
                logger.warning(
                    "주문 닫힘 — %s 대기 액션 %d건 버림: %s (%s)",
                    "on_step",
                    len(dropped),
                    self.bot_id,
                    ", ".join(map(str, dropped)),
                )

    def get_info(self) -> dict[str, Any]:
        """봇 상태 정보 반환.

        ``config`` nested object 는 ``BotConfig`` 의 runtime control 6 필드
        (SSOT: ``src/ante/bot/config.py``) 를 상세 조회 prefill 용도로
        노출한다. top-level ``interval_seconds`` 는 backward compatibility
        용으로 유지된다 (기존 list/detail 호출자의 flat key 의존성). 다른
        runtime control 필드는 top-level 에 추가하지 않는다 (계약 중복
        방지). ``stop_reason`` 키는 읽기 함수를 받은 봇(새 길)에만 있다.
        """
        info: dict[str, Any] = {
            "bot_id": self.bot_id,
            "name": self.config.name,
            "status": self.status.value,
            "account_id": self.config.account_id,
            "strategy_id": self.config.strategy_id,
            "interval_seconds": self.config.interval_seconds,
            "trading_mode": self.trading_mode,
            "exchange": self.exchange,
            "currency": self.currency,
            "started_at": (self.started_at.isoformat() if self.started_at else None),
            "stopped_at": (self.stopped_at.isoformat() if self.stopped_at else None),
            "error_message": self.error_message,
            "config": {
                "interval_seconds": self.config.interval_seconds,
                "auto_restart": self.config.auto_restart,
                "max_restart_attempts": self.config.max_restart_attempts,
                "restart_cooldown_seconds": self.config.restart_cooldown_seconds,
                "step_timeout_seconds": self.config.step_timeout_seconds,
                "max_signals_per_step": self.config.max_signals_per_step,
            },
        }
        if self._stop_reason is not None:
            reason = self._stop_reason()
            info["stop_reason"] = None if reason is None else reason.value
        return info
