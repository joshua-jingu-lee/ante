"""FillReconcileScheduler — 계좌별 event-gated 체결 백스톱 폴러."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, timedelta, tzinfo
from typing import TYPE_CHECKING

from ante.broker.base import HistoryProof, history_proved
from ante.broker.circuit_breaker import unrecorded
from ante.broker.exceptions import APIError, CircuitOpenError, IncompleteListError
from ante.broker.fill_rows import SeenRow, astray, read_fill, read_rows, same_order
from ante.broker.stop_limit_watch import (
    HistoryRow,
    StopLimitWatch,
    WatchedPoll,
    notification,
)
from ante.broker.unanswered_orders import Answer, UnansweredOrders
from ante.broker.unfinished_lists import NAMELESS_FILLS, uncounted
from ante.broker.unfit_fills import NOT_SHOWN, UNSEEN, UnfitFills, excuse
from ante.core import clock
from ante.core.account_id import require_account_id
from ante.core.fill_report import (
    FillMismatchError,
    FillReport,
    PriceBasis,
    Stage,
    UnfitFill,
    known_amount,
    order_number_key,
    sent_symbol,
)
from ante.core.time import business_date, day_bounds
from ante.core.time import business_date_kst as business_date_kst
from ante.core.uncancelled import cancel_requested
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.broker.base import BrokerAdapter
    from ante.eventbus.bus import EventBus
    from ante.instrument.service import InstrumentService
    from ante.trade.fill_applier import FillApplier
    from ante.trade.order_tracker import (
        HeldFill,
        NumberedOrder,
        OrderTracker,
        OrderTrackerRecord,
    )
    from ante.trade.service import TradeService
    from ante.treasury.treasury import Treasury

logger = logging.getLogger(__name__)
type _Due = list[OrderTrackerRecord] | None

MIN_POLL_INTERVAL = 60.0
DEFAULT_POLL_INTERVAL = 60.0

CATCH_UP_MAX_ATTEMPTS = 3
CATCH_UP_BACKOFF_BASE = 1.0

LOOP_BACKOFF_MULTIPLIER_CAP = 8

UNSEEN_POLLS = 3
"온전한 이력에 이어서 없는 오늘의 주문을 보류하는 폴의 수."
_DATED = frozenset({HistoryProof.LOCAL_DATE})
"접수 여부를 모르는 주문을 이력으로 붙이거나 끝내는 데 드는 근거."

_LOOP_BACKOFF_EXCEPTIONS: tuple[type[Exception], ...] = (
    TimeoutError,
    CircuitOpenError,
    APIError,
    ConnectionError,
    OSError,
)


@dataclass(slots=True)
class _Sorted:
    """조회 하나의 행을 분류한 것. ``undated`` 면 날짜를 정하지 못한 행이 있다."""

    fit: list[tuple[NumberedOrder, FillReport]] = field(default_factory=list)
    unfit: list[tuple[OrderTrackerRecord, UnfitFill]] = field(default_factory=list)
    undated: bool = False


@dataclass(frozen=True, slots=True)
class _FallbackVerifyEntry:
    """fallback 이 advance 한 주문의 사후 ccld 검증 항목.

    이 항목은 **in-memory 보조 상태일 뿐**이며 OrderTracker/positions/trades/
    outbox 를 직접 수정하지 않는다(§11.8 단일 권위 보존). 폴 window 의 from_date
    가 ``submitted_date`` 까지 거슬러 덮도록 보장하고, ccld 절대 누적이 fallback
    이 advance 한 ``recorded`` 미만이면 alert 1회 후 제거, 동일/높으면 조용히
    제거한다. 무한 누적 방지를 위해 영업일 경계(D+1)에 정리한다(§11.5).
    """

    recorded: float
    submitted_date: str


@dataclass(frozen=True, slots=True)
class CatchUpResult:
    """기동 카치업 결과.

    ``succeeded`` 는 startup 폴이 **명시적으로 끝났는지**(정상 0건/open-없음/체결
    적용 포함)를 뜻한다. CB/rate/network 로 폴 자체가 실패하면 ``succeeded=False``
    다 — "0건 성공" 과 구분해야 main barrier 가 미복구 체결을 "외부 매수" 로 오분류하지
    않는다. ``list_incomplete`` 는 이력이나 보유가 끝까지 오지 않은 실패다. 받은 체결은
    반영했고 준비 상태를 막지 않는다(spec 18 §6.1). ``applied`` 는 적용된 체결
    (delta>0) 건수이고 실패면 0이다.
    """

    succeeded: bool
    applied: int
    list_incomplete: bool = False


class FillReconcileScheduler:
    """계좌별 체결 백스톱 폴러."""

    def __init__(
        self,
        *,
        broker: BrokerAdapter,
        order_tracker: OrderTracker,
        fill_applier: FillApplier,
        account_id: str,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        sync_interval: float = 0.0,
        trade_service: TradeService | None = None,
        eventbus: EventBus | None = None,
        fallback_enabled: bool = True,
        instrument_service: InstrumentService | None = None,
        previous: FillReconcileScheduler | None = None,
        treasury: Treasury | None = None,
    ) -> None:
        """계좌별 체결 백스톱 폴러.

        Args:
            eventbus: late-ccld over-attribution alert(§11.4) 발행용.
                ``None`` 이면 alert 를 surface 하지 못하나(best-effort), 멱등성·
                수렴 정확성은 영향받지 않는다.
            fallback_enabled: position-derived fallback **마스터 disable flag**
                (§11.6). ``False`` 면 끄고, 켜는지는 어댑터의
                ``backfills_from_holdings`` 가 답한다.
        """
        require_account_id(account_id, context="fill_scheduler.__init__")
        self._broker = broker
        self._tracker = order_tracker
        self._applier = fill_applier
        self._account_id = account_id
        self._poll_interval = max(poll_interval, MIN_POLL_INTERVAL)
        self._read_interval = max(self._poll_interval, sync_interval)
        self._trade_service = trade_service
        self._eventbus = eventbus
        self._fallback_enabled = fallback_enabled
        self._instrument_service = instrument_service
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._fallback_verify: dict[str, _FallbackVerifyEntry] = {}
        self._last_success_poll_date: str | None = None
        self._read_day: str = "" if previous is None else previous._read_day
        self._halted: set[str] = set()
        self._stop_limit_watch = StopLimitWatch()
        self._unknown_polls: dict[str, int] = {}
        self._told_unknown: set[str] = set()
        self._unfit: UnfitFills = (
            previous._unfit
            if previous is not None
            else UnfitFills(
                account_id,
                eventbus,
                self._symbol_label,
                lambda bot_id: self._tracker.is_refunded(bot_id),
            )
        )
        self._unanswered = UnansweredOrders(
            account_id,
            order_tracker,
            eventbus,
            self._symbol_label,
            treasury,
            lambda: history_proved(broker, _DATED) is not False,
        )
        self._missed: dict[tuple[str, str], int] = (
            {} if previous is None else previous._missed
        )
        self._history_read, self._alone = False, ""
        self._attached: set[str] = set() if previous is None else previous._attached
        self._strays: set[tuple[str, str]] = set()
        self._undated: dict[tuple[str, str], set[object]] = {}
        self._asked_day = ""

    @property
    def account_id(self) -> str:
        return self._account_id

    async def catch_up_once(self) -> CatchUpResult:
        """기동 카치업: open 주문이 있으면 1회 폴 → FillApplier.

        다운타임 체결을 멱등 따라잡는다. open·감시 대상이 없으면 0콜·0건이며
        명시적 **성공**(``succeeded=True``)으로 본다.

        폴 자체가 CB/rate/network 로 실패하면 **bounded backoff 로 재시도**하고,
        그래도 실패하면 ``succeeded=False`` 를 반환한다 — main barrier 가 이 결과로
        reconcile external-buy 분류를 건너뛸지 정한다. 목록이 끝까지 오지 않은 실패는
        재시도하지 않고 바로 알린다.
        """
        last_exc: Exception | None = None
        for attempt in range(1, CATCH_UP_MAX_ATTEMPTS + 1):
            try:
                applied = await self._poll_and_apply()
            except IncompleteListError as exc:
                logger.warning(
                    "기동 카치업의 목록이 끝까지 오지 않음 (account=%s) — 받은 "
                    "체결만 반영했다. 주기 폴이 다시 묻는다: %s",
                    self._account_id,
                    exc,
                )
                await self._broker.tell_incomplete_list(exc)
                return CatchUpResult(succeeded=False, applied=0, list_incomplete=True)
            except Exception as exc:
                last_exc = exc
                if attempt < CATCH_UP_MAX_ATTEMPTS:
                    backoff = CATCH_UP_BACKOFF_BASE * attempt
                    logger.warning(
                        "기동 카치업 폴 실패 (account=%s, attempt=%d/%d) — "
                        "%.1fs 후 재시도",
                        self._account_id,
                        attempt,
                        CATCH_UP_MAX_ATTEMPTS,
                        backoff,
                        exc_info=True,
                    )
                    await asyncio.sleep(backoff)
                continue
            else:
                return CatchUpResult(succeeded=True, applied=applied)

        logger.error(
            "기동 카치업 폴 %d회 모두 실패 (account=%s) — reconcile external-buy "
            "분류를 연기한다",
            CATCH_UP_MAX_ATTEMPTS,
            self._account_id,
            exc_info=last_exc,
        )
        return CatchUpResult(succeeded=False, applied=0)

    async def start(self) -> None:
        """주기 폴 루프 시작 (catch_up_once 와 별개의 background task)."""
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(
            self._loop(), name=f"fill-reconcile-{self._account_id}"
        )
        logger.info(
            "FillReconcileScheduler 시작 (account=%s, cadence=%.0fs)",
            self._account_id,
            self._poll_interval,
        )

    async def stop(self) -> None:
        """루프 중지."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        """steady-state 주기 폴 루프 (+ 연속 실패 cooldown)."""
        consecutive_transient_failures = 0
        while self._running:
            if consecutive_transient_failures > 0:
                multiplier = min(
                    2**consecutive_transient_failures, LOOP_BACKOFF_MULTIPLIER_CAP
                )
                sleep_for = self._poll_interval * multiplier
            else:
                sleep_for = self._poll_interval
            await asyncio.sleep(sleep_for)
            if not self._running:
                return
            try:
                await self._poll_and_apply()
            except asyncio.CancelledError:
                raise
            except IncompleteListError as exc:
                consecutive_transient_failures = 0
                logger.warning(
                    "FillReconcileScheduler 의 목록이 끝까지 오지 않음 (account=%s) — "
                    "받은 체결만 반영했다. 다음 사이클 재시도: %s",
                    self._account_id,
                    exc,
                )
            except _LOOP_BACKOFF_EXCEPTIONS:
                consecutive_transient_failures += 1
                logger.warning(
                    "FillReconcileScheduler 폴 오류 (account=%s, 연속실패=%d) — "
                    "%.0fs 후 재시도",
                    self._account_id,
                    consecutive_transient_failures,
                    self._poll_interval
                    * min(
                        2**consecutive_transient_failures,
                        LOOP_BACKOFF_MULTIPLIER_CAP,
                    ),
                    exc_info=True,
                )
            except Exception:
                consecutive_transient_failures = 0
                logger.warning(
                    "FillReconcileScheduler 폴 오류 (account=%s) — 다음 사이클 재시도",
                    self._account_id,
                    exc_info=True,
                )
            else:
                consecutive_transient_failures = 0

    async def _poll_and_apply(self) -> int:
        """폴 하나를 돌고, 성공하든 실패하든 보류와 이어진 실패를 알린다."""
        self._history_read, self._alone = False, ""
        await self._unanswered.look()
        failed = True
        try:
            applied = await self._poll()
            failed = False
            return applied
        except IncompleteListError:
            failed = False
            raise
        finally:
            if not cancel_requested():
                if failed:
                    self._unfit.failed()
                await self._unfit.tell()
                with self._logging_watch_failure("반영한 주문의 행의 지움 실패"):
                    await self._tracker.submissions.drop_seen()
                await self._ask_unanswered_day()

    async def _ask_unanswered_day(self) -> None:
        """접수 여부를 모르는 주문이 있는 하루를 따로 물어 붙이거나 끝낸다."""
        with self._logging_watch_failure("접수 여부를 모르는 주문의 대조 실패"):
            zone = self._tracker.day_zone(self._account_id)
            today = business_date(clock.now(UTC), zone)
            if not (day := self._unanswered.next_day(self._alone)):
                return
            answer, extra = None, not self._unanswered.asks_past()
            if self._history_read:
                with self._logging_watch_failure("모르는 주문의 날의 조회 실패"):
                    with uncounted(), unrecorded(answers=extra):
                        answer = await self._ask(day, day, zone, apart=True)
            if answer is not None:
                await self._read_unseen(day, *answer)
            attached = await self._unanswered.settle(day, today, answer)
            self._attached.update(attached)
            if attached and answer is not None:
                await self._read_unseen(day, *answer)
            for order_id in attached if day < today else ():
                if not self._tracker.submissions.unseen(order_id):
                    await self._tracker.mark_terminal(order_id, "expired")

    async def _attach_today(self, today: str, answer: Answer) -> Collection[str]:
        """본 조회의 답을 반영하기 앞에 오늘의 모르는 주문을 붙인다. 붙인 주문이다."""
        with self._logging_watch_failure("오늘의 모르는 주문의 대조 실패"):
            unknown = self._tracker.submissions.unknown(self._account_id)
            if self._history_read and any(o.submitted_date == today for o in unknown):
                return await self._unanswered.settle(today, today, answer)
        return ()

    async def _read_unseen(
        self, day: str, rows: list[SeenRow], error: IncompleteListError | None
    ) -> None:
        """따로 물은 그 날의 답에 온, 추적된 모르는 주문의 행을 반영하고 뺀다."""
        store = self._tracker.submissions
        left = [o for o in store.left(self._account_id) if o.submitted_date == day]
        asked = [await self._tracker.get(o.order_id) for o in left]
        orders = [o for o in asked if o is not None]
        keys = {order_number_key(order.broker_order_id) for order in orders}
        await self._take([row for row in rows if row.key in keys], set())
        whole = error is None or error.query == NAMELESS_FILLS
        self._saw(orders if whole else [], rows, error)

    async def _poll(self) -> int:
        """open·감시(만료 전) → history 1콜 → fallback → 만료 → 감시 → 보류된 날."""
        began = clock.monotonic()
        started = clock.now(UTC)
        zone = self._tracker.day_zone(self._account_id)
        today = business_date(started, zone)

        self._read_day = self._read_day or today
        since = self._late_fill_watch_since(today, zone)
        everything = await self._tracker.get_open_orders(self._account_id)
        watching = await self._tracker.get_late_fill_watch(self._account_id, since)
        read = self._late_fill_watch_since(self._read_day, zone)
        watched = {o.order_id for o in watching}
        await self._hold_unlooked(watched, read, since)
        held = self._tracker.held_fills(self._account_id)
        apart = {h.record.order_id for h in held if h.unfit.date < today}
        open_orders = [o for o in everything if o.order_id not in apart | watched]
        watch = [o for o in watching if o.order_id not in apart]
        candidate_dates = [o.submitted_date for o in [*open_orders, *watch]]
        candidate_dates.extend(e.submitted_date for e in self._fallback_verify.values())
        fresh = [h for h in held if h.unfit.date >= today]
        candidate_dates.extend(h.unfit.date for h in fresh)
        apart_days = {h.unfit.date for h in held}
        if not candidate_dates:
            self._tracker.history_applied(self._account_id, apart_days)
            self._tracker.expiry_done(self._account_id, began, self._read_interval)
            self._read_day = today
            self._history_read, self._alone = True, today
            await self._tell_stop_limits()
            self._unfit.unasked()
            applied = await self._ask_held_day(held, "", today, everything, zone)
            self._end(held, {})
            left = self._tracker.held_fills(self._account_id)
            self._unfit.looked(left, self._asked_day)
            return applied
        from_date = min(candidate_dates)
        asked = [(o, o.submitted_date) for o in [*open_orders, *watch]]
        asked += [(h.record, h.unfit.date) for h in fresh]
        excused = not self._fallback_verify and self._excused(asked, today)

        await self._ask_numbers(open_orders)
        self._tracker.asking_history(self._account_id, from_date)
        ids = {o.order_id for o, _ in asked}
        extra = not self._fallback_verify and ids <= self._attached
        with unrecorded(excused, answers=extra):
            rows, incomplete = await self._ask(from_date, today, zone)
        self._tracker.list_cut(self._account_id, incomplete)
        nameless = incomplete is not None and incomplete.query == NAMELESS_FILLS
        self._history_read = incomplete is None or nameless
        past = {o.order_id for o in open_orders if o.submitted_date < today}
        halted = past if nameless else set()
        self._halted = halted if self._history_read else self._halted
        watched = {o.order_id for o in watch}
        attached = await self._attach_today(today, (rows, incomplete))
        self._attached.update(attached)
        applied, filled, undated = await self._take(rows, watched)
        history_complete = incomplete is None and not undated
        await self._hold_unseen(open_orders, rows, incomplete, today)
        whole = self._history_read and not undated
        found = [await self._tracker.get(order_id) for order_id in attached]
        shown = [*open_orders, *watch, *(order for order in found if order)]
        self._saw(shown if whole else [], rows, incomplete)

        if incomplete is None:
            older = {day for day in apart_days if day < from_date}
            self._tracker.history_applied(self._account_id, older)
            try:
                with unrecorded(False, answers=extra):
                    applied += await self._apply_position_fallback()
            except IncompleteListError as exc:
                incomplete = exc
                self._tracker.list_cut(self._account_id, exc)

        if incomplete is None:
            await self._expire(everything, today)
            self._tracker.expiry_done(self._account_id, began, self._read_interval)
        if incomplete is None or nameless:
            self._unfit.readable()
            self._expire_stale_fallback_verify(before_date=today)
            self._last_success_poll_date = self._read_day = today
        await self._watch_stop_limits(
            [row for row in rows if row.date],
            open_orders,
            watch,
            filled,
            from_date=from_date,
            complete=history_complete,
        )
        day = ""
        if incomplete is None or incomplete.dropped:
            due = everything if incomplete is None else None
            applied += await self._ask_held_day(held, from_date, today, due, zone)
            day = self._asked_day
        if incomplete is None:
            self._end(held, {})
        elif nameless:
            self._tracker.others_applied(self._account_id)
            reason = "그 날의 내역에 번호 없는 체결이 있다"
            self._end(held, dict.fromkeys(past, reason))
        self._unfit.looked(self._tracker.held_fills(self._account_id), day)
        if incomplete is not None:
            raise incomplete
        return applied

    async def _expire(self, due: _Due, today: str) -> None:
        """지난 날의 주문을 만료한다. 근거의 목록을 쓰면 폴이 읽은 것만이다."""
        if due is None:
            return
        plain = history_proved(self._broker, frozenset()) is None
        only = None if plain else {order.order_id for order in due}
        await self._tracker.expire_stale(self._account_id, today, only)

    def _excused(
        self, asked: list[tuple[OrderTrackerRecord, str]], today: str = ""
    ) -> bool:
        """묻는 주문이 모두 지금 까닭을 갖는지. ``today`` 가 없으면 따로 묻는 조회다."""
        held = self._tracker.held_fills(self._account_id)
        return all(excuse(o, d, held, self._halted, today) for o, d in asked)

    async def _ask(
        self, start: str, end: str, zone: tzinfo, *, apart: bool = False
    ) -> Answer:
        """그 기간의 이력의 행과, 온전하지 않은 목록이면 그 오류."""
        try:
            history = await self._broker.get_order_history(from_date=start, to_date=end)
        except IncompleteListError as exc:
            if not apart:
                self._tracker.saw_nameless(self._account_id, start, exc.nameless)
            return read_rows(exc.received, start, end, zone), exc
        return read_rows(history, start, end, zone), None

    def _end(self, held: list[HeldFill], stuck: dict[str, str]) -> None:
        """본 이력을 추적기에 알린다. 이 폴에 풀린 주문은 봇의 삭제가 닫아도 된다."""
        left = {h.record.order_id for h in self._tracker.held_fills(self._account_id)}
        freed = {h.record.order_id for h in held if h.record.is_open} - left
        reason = "만료를 기다리는 지난 날의 주문이다"
        self._tracker.looked(self._account_id, dict.fromkeys(freed, reason) | stuck)

    async def _hold_unlooked(self, watched: set[str], read: str, since: str) -> None:
        """못 본 채 감시의 창(``since`` 부터)을 지난 주문을 그 날의 답까지 보류한다."""
        unread = self._tracker.unlooked(self._account_id)
        if read < since:
            unread += await self._tracker.get_late_fill_watch(self._account_id, read)
        for record in unread:
            if record.order_id not in watched:
                unfit = UnfitFill("", record.submitted_date, UNSEEN, filled=False)
                await self._hold(record, unfit)

    def _saw(
        self,
        orders: list[OrderTrackerRecord],
        rows: list[SeenRow],
        error: IncompleteListError | None,
    ) -> None:
        """온전한 목록에 행이 왔고 보류되지 않은 되살린 주문을 모름에서 뺀다."""
        plain = history_proved(self._broker, frozenset()) is None
        held = {h.record.order_id for h in self._tracker.held_fills(self._account_id)}
        names = {sent_symbol(name) for name in error.nameless} if error else set()
        shown = {(row.key, row.date): row for row in rows}
        found = set()
        for order in orders:
            key = order_number_key(order.broker_order_id), order.submitted_date
            named = names & {"", sent_symbol(order.symbol)}
            row = None if named or order.order_id in held else shown.get(key)
            if row is not None and (plain or same_order(row, order)):
                found.add(order.order_id)
        self._tracker.submissions.saw(found)

    async def _hold_unseen(
        self,
        orders: list[OrderTrackerRecord],
        rows: list[SeenRow],
        error: IncompleteListError | None,
        today: str,
    ) -> None:
        """온전한 이력에 이어서 없는 열린 주문을 보류한다. 지난 날의 것은 곧바로다."""
        if history_proved(self._broker, frozenset()) is None:
            return
        dropped = frozenset[str]() if error is None else error.dropped
        whole = error is None or bool(dropped)
        shown = {(row.key, row.date): row for row in rows}
        held = self._tracker.held_fills(self._account_id)
        known = {(h.record.order_id, h.unfit.key) for h in held}
        before, self._missed = self._missed, {}
        for order in orders:
            number, day = order.broker_order_id, order.submitted_date
            key = order_number_key(number)
            past, one = day < today, (order.order_id, key)
            row = shown.get((key, day))
            seen = row is not None and same_order(row, order)
            unseen = self._tracker.submissions.unseen(order.order_id)
            if seen or unseen or (order.number_unknown and not past):
                continue
            counted = whole and key not in dropped
            self._missed[one] = polls = before.get(one, 0) + counted
            if not counted or one in known or not (past or polls >= UNSEEN_POLLS):
                continue
            now = await self._tracker.get(order.order_id)
            if now is not None and now.is_open and now.broker_order_id == number:
                await self._hold(now, UnfitFill(number, day, NOT_SHOWN[past], False))

    async def _take(
        self, rows: list[SeenRow], watched: set[str]
    ) -> tuple[int, list[tuple[str, str]], bool]:
        """행을 분류하고 보류를 걸고 푼 뒤 반영한다. 끝은 날짜를 모르는 행의 유무다."""
        found = await self._sort(rows, watched)
        whole = {
            owner.record.order_id
            for owner, report in found.fit
            if not owner.revised and owner.record.is_whole(report.cumulative)
        }
        blocked = set()
        for record, unfit in found.unfit:
            if record.order_id not in whole and await self._hold(record, unfit):
                blocked.add((record.order_id, unfit.key))
        self._let_go(rows, blocked)
        for row in rows:
            if row.filled:
                await self._verify_fallback_against_ccld(
                    broker_order_id=row.number,
                    observed_cumulative=row.filled,
                    item_date=row.date,
                )
        filled = []
        for owner, report in found.fit:
            try:
                key = (owner.record.order_id, order_number_key(report.number))
                delta = await self._applier.apply_cumulative(
                    account_id=self._account_id, report=report, frees=key not in blocked
                )
            except FillMismatchError as exc:
                unfit = UnfitFill(report.number, report.date, exc.reason, filled=True)
                await self._hold(owner.record, unfit)
                continue
            if delta > 0:
                filled.append((report.number, report.date))
                ordered = owner.record.ordered_qty
                self._unfit.doubted(
                    owner.record, report.unsure(ordered, revised=owner.revised)
                )
        return len(filled), filled, found.undated

    async def _sort(self, rows: list[SeenRow], watched: set[str]) -> _Sorted:
        """체결이 있거나 모르는 행의 주인을 찾아 반영할 것과 보류할 것으로 가른다."""
        found = _Sorted()
        given = {(row.key, row.date) for row in rows}
        for row in rows:
            if row.filled == 0:
                continue
            own, owners = await self._owners(row)
            if not row.date:
                found.undated = True
                found.unfit += [
                    (o.record, UnfitFill(row.number, o.date, "날짜를 모른다", False))
                    for o in owners
                    if (o.record.is_open or o.record.order_id in watched)
                    and not self._answered(o.record, row)
                ]
                continue
            owner = next((o for o in owners if o.date == row.date), None)
            if owner is not None:
                answer = read_fill(row, owner)
                if isinstance(answer, FillReport):
                    found.fit.append((owner, answer))
                else:
                    found.unfit.append((owner.record, answer))
            elif stray := astray(row, own, given):
                reason = "번호의 날짜와 다른 날의 행이다"
                unfit = UnfitFill(row.number, stray.date, reason, filled=False)
                found.unfit.append((stray.record, unfit))
            elif owners and (row.key, row.date) not in self._strays:
                self._strays.add((row.key, row.date))
                logger.warning(
                    "다른 날의 주문의 체결 행을 무시한다: account=%s odno=%s date=%s",
                    self._account_id,
                    row.number,
                    row.date,
                )
        return found

    async def _owners(
        self, row: SeenRow
    ) -> tuple[list[NumberedOrder], list[NumberedOrder]]:
        """그 번호를 쓴 우리 주문들과, 원주문번호를 따라간 것(지정가)까지 더한 것."""
        found: list[NumberedOrder] = []
        own: list[NumberedOrder] = []
        for at, number in enumerate(row.chain):
            orders = await self._tracker.orders_by_number(self._account_id, number)
            lost = self._tracker.submissions.lost
            orders = [o for o in orders if not lost(o.record.order_id)]
            if at:
                orders = [
                    replace(o, revised=True, counted=0.0, amount=0.0)
                    for o in orders
                    if o.record.order_type == "limit"
                ]
            else:
                own = orders
            found += orders
            if any(o.date == row.date for o in orders):
                break
        return own, found

    def _answered(self, record: OrderTrackerRecord, row: SeenRow) -> bool:
        """같은 날짜 없는 행을 보류했다가 풀었는지. 그 날의 조회가 답을 정한 것이다."""
        key = (record.order_id, row.key)
        seen = self._undated.setdefault(key, set())
        content = (row.filled, row.amount("price"))
        same = content in seen
        seen.add(content)
        held = self._tracker.held_fills(self._account_id)
        return same and key not in {(h.record.order_id, h.unfit.key) for h in held}

    async def _hold(self, record: OrderTrackerRecord, unfit: UnfitFill) -> bool:
        """통보를 보류한다. 전량 체결, 지운 봇, 찾지 못해 끝낸 주문에는 걸지 않는다."""
        if self._tracker.submissions.lost(record.order_id):
            return False
        if record.status == "filled" or record.is_whole(record.recorded_filled_qty):
            return False
        if await self._tracker.is_refunded(record.bot_id):
            return False
        self._tracker.hold_fill(record, unfit)
        logger.warning(
            "체결의 통보를 보류한다: account=%s order=%s odno=%s date=%s — %s",
            self._account_id,
            record.order_id,
            unfit.number,
            unfit.date,
            unfit.reason,
        )
        return True

    def _let_go(self, rows: list[SeenRow], blocked: set[tuple[str, str]]) -> None:
        """체결 0의 행이 푸는 보류를 푼다. 체결이 있는 행의 것은 반영의 커밋이 푼다."""
        empty = {(row.key, row.date): row for row in rows if row.filled == 0}
        plain = history_proved(self._broker, frozenset()) is None
        for held in self._tracker.held_fills(self._account_id):
            key = (held.record.order_id, held.unfit.key)
            row = empty.get((held.unfit.key, held.unfit.date))
            if row is None or held.unfit.filled or key in blocked:
                continue
            if plain or same_order(row, held.record):
                self._tracker.release_fill(*key)

    async def _ask_held_day(
        self, held: list[HeldFill], since: str, today: str, due: _Due, zone: tzinfo
    ) -> int:
        """폴의 앞부터 보류된 날 하나를 따로 묻는다. 본 조회가 하루로 물은 날은 뺀다."""
        left = self._tracker.held_fills(self._account_id)
        now = {h.unfit.date for h in left if not h.unfit.date == since == today}
        days = sorted(now & {h.unfit.date for h in held})
        if not days:
            return 0
        day = next((d for d in days if d > self._asked_day), days[0])
        self._asked_day = day
        asked = [(h.record, day) for h in left if h.unfit.date == day]
        with self._logging_watch_failure("보류된 날의 체결 내역의 조회 실패"):
            with uncounted(), unrecorded(self._excused(asked)):
                rows, incomplete = await self._ask(day, day, zone)
            applied, _, _ = await self._take(rows, set())
            if incomplete is not None:
                logger.warning("보류된 날의 체결 내역이 끝까지 안 옴: %s", incomplete)
            else:
                self._tracker.drop_nameless(self._account_id, day)
                for left_over in self._tracker.held_fills(self._account_id):
                    if (left_over.unfit.key, left_over.unfit.date) == ("", day):
                        self._tracker.release_fill(left_over.record.order_id, "")
                await self._expire(due, today)
            return applied
        return 0

    async def _ask_numbers(self, open_orders: list[OrderTrackerRecord]) -> None:
        """번호를 모르는 오늘의 주문이 있으면 증권사에 한 번 묻는다. 실패는 로그만."""
        asked = [
            o.order_id
            for o in open_orders
            if o.number_unknown and not self._tracker.is_past_day(o)
        ]
        self._unknown_polls = {o: self._unknown_polls.get(o, 0) + 1 for o in asked}
        self._told_unknown &= {o.order_id for o in open_orders}
        if not asked:
            return
        with self._logging_watch_failure("정정한 주문의 번호를 찾지 못함"):
            since = max(self._tracker.unknown_since(o) for o in asked)
            answer = await self._broker.ask_living_orders(since, fresh=True)
            await self._tracker.settle_numbers(self._account_id, answer, polled=True)
        with self._logging_watch_failure("번호를 모르는 주문의 알림 실패"):
            due = {o for o, polls in self._unknown_polls.items() if polls >= 2}
            for order_id in sorted(due - self._told_unknown):
                record = await self._tracker.get(order_id)
                if record is not None and record.number_unknown:
                    await self._tell_unknown(record)
                    self._told_unknown.add(order_id)

    async def _tell_unknown(self, record: OrderTrackerRecord) -> None:
        """살아 있는 번호를 이어진 두 폴에서도 모르는 주문의 알림."""
        event = NotificationEvent(
            level="error",
            title="정정한 주문의 번호를 모름 — 직접 확인 필요",
            message=(
                f"계좌 `{record.account_id}` · 봇 `{record.bot_id}` · "
                f"주문 `{record.order_id}` · 마지막 주문번호 "
                f"`{record.broker_order_id}`\n"
                f"{'매수' if record.side == 'buy' else '매도'} "
                f"{self._symbol_label(record.symbol, record.exchange)} "
                f"{record.ordered_qty:g}주\n"
                "정정한 뒤의 주문번호를 찾지 못했습니다. 취소가 듣지 않을 수 있으니 "
                "증권사의 미체결에서 확인하세요."
            ),
            category="trade",
        )
        logger.error("%s\n%s", event.title, event.message)
        if self._eventbus is not None:
            await self._eventbus.publish(event)

    @contextmanager
    def _logging_watch_failure(
        self, what: str = "스톱지정가의 감시 실패"
    ) -> Iterator[None]:
        """감시의 실패를 로그로만 남긴다(취소의 예외는 그대로 나간다)."""
        try:
            yield
        except Exception:
            logger.exception("%s: account=%s", what, self._account_id)

    async def _watch_stop_limits(
        self,
        rows: list[SeenRow],
        open_orders: list[OrderTrackerRecord],
        late_orders: list[OrderTrackerRecord],
        filled: list[tuple[str, str]],
        *,
        from_date: str,
        complete: bool,
    ) -> None:
        """스톱지정가의 감시를 판정하고 알린다(spec 18 §6.4)."""
        with self._logging_watch_failure():
            joined = await self._filled_since_start(
                filled, [*open_orders, *late_orders]
            )
            opened = [
                o for o in [*open_orders, *joined] if o.order_type == "stop_limit"
            ]
            late = [o for o in late_orders if o.order_type == "stop_limit"]
            poll = WatchedPoll(
                at=clock.now(UTC),
                from_date=from_date,
                open_orders=opened,
                late_orders=late,
                rows=[
                    HistoryRow.from_item(row.item, row.date)
                    for row in (rows if opened or late else [])
                ],
                complete=complete,
            )
            unknown = [
                row
                for row in self._stop_limit_watch.suspects(poll)
                if await self._tracker.lookup_order_id(
                    self._account_id, row.order_id, row.date
                )
                is None
            ]
            self._stop_limit_watch.judge(poll, unknown)
        await self._tell_stop_limits()

    async def _tell_stop_limits(self) -> None:
        """감시가 들고 있는 일을 알린다. 실패한 것은 남아 다음 폴에서 다시 난다."""
        for finding in self._stop_limit_watch.held:
            with self._logging_watch_failure():
                event = notification(finding, self._symbol_label)
                logger.error("%s\n%s", event.title, event.message)
                if self._eventbus is not None:
                    await self._eventbus.publish(event)
                self._stop_limit_watch.remember(finding)

    async def _filled_since_start(
        self, filled: list[tuple[str, str]], read: list[OrderTrackerRecord]
    ) -> list[OrderTrackerRecord]:
        """폴이 시작한 뒤에 적혔고 이 폴에서 체결이 반영된 주문."""
        known = {(order_number_key(o.broker_order_id), o.submitted_date) for o in read}
        records = [
            await self._tracker.find_by_broker_order(self._account_id, number, date)
            for number, date in filled
            if (order_number_key(number), date) not in known
        ]
        ids = {o.order_id for o in read}
        return [r for r in records if r is not None and r.order_id not in ids]

    def _symbol_label(self, symbol: str, exchange: str | None) -> str:
        """알림에 적는 종목의 표기."""
        if self._instrument_service is None:
            return f"`{symbol}`"
        return self._instrument_service.format_label(
            symbol, exchange or "KRX", markdown=True
        )

    def _late_fill_watch_since(self, today: str, zone: tzinfo) -> str:
        """감시 창의 시작(오늘 첫 성공 폴 전이면 어제의 자정)을 UTC 문자열로."""
        day = date.fromisoformat(today)
        if self._last_success_poll_date != today:
            day -= timedelta(days=1)
        start, _ = day_bounds(day, zone)
        return start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")

    def _expire_stale_fallback_verify(self, *, before_date: str) -> None:
        """``_fallback_verify`` 의 D-1 이전 항목을 정리한다 (§11.5)."""
        stale = [
            odno
            for odno, entry in self._fallback_verify.items()
            if entry.submitted_date < before_date
        ]
        for odno in stale:
            del self._fallback_verify[odno]
        if stale:
            logger.debug(
                "fallback verify EOD 정리: account=%s, %d건 (before=%s)",
                self._account_id,
                len(stale),
                before_date,
            )

    async def _verify_fallback_against_ccld(
        self,
        *,
        broker_order_id: str,
        observed_cumulative: float,
        item_date: str,
    ) -> None:
        """fallback 적용 주문의 ccld 절대 누적을 검증해 over-attribution 을 surface."""
        key = order_number_key(broker_order_id)
        entry = self._fallback_verify.get(key)
        if entry is None:
            return
        if entry.submitted_date != item_date:
            return
        recorded = entry.recorded
        if 0 < observed_cumulative < recorded:
            await self._emit_late_ccld_alert(
                broker_order_id=broker_order_id,
                recorded=recorded,
                observed_cumulative=observed_cumulative,
                submitted_date=entry.submitted_date,
            )
        self._fallback_verify.pop(key, None)

    async def _emit_late_ccld_alert(
        self,
        *,
        broker_order_id: str,
        recorded: float,
        observed_cumulative: float,
        submitted_date: str,
    ) -> None:
        """late-ccld over-attribution 경보 1회 발행 (§11.4, normative)."""
        if self._eventbus is None:
            return
        record = await self._tracker.find_by_broker_order(
            self._account_id, broker_order_id, submitted_date
        )
        if record is None:
            return
        order_id = record.order_id
        diff = recorded - observed_cumulative
        logger.warning(
            "late-ccld over-attribution 의심: account=%s odno=%s order=%s "
            "recorded=%s ccld_cumulative=%s diff=%s — 비가역(CAS no-op), 경보만",
            self._account_id,
            broker_order_id,
            order_id,
            recorded,
            observed_cumulative,
            diff,
        )
        from ante.eventbus.events import PositionMismatchEvent

        await self._eventbus.publish(
            PositionMismatchEvent(
                account_id=self._account_id,
                bot_id=record.bot_id,
                symbol=record.symbol,
                internal_qty=recorded,
                broker_qty=observed_cumulative,
                reason=(
                    "late_ccld_over_attribution: position-derived fallback advanced "
                    f"recorded={recorded} but ccld returned lower cumulative="
                    f"{observed_cumulative} (odno={broker_order_id}, "
                    f"order={order_id}, diff={diff}) — irreversible (CAS no-op)"
                ),
            )
        )
        symbol_label = (
            self._instrument_service.format_label(
                record.symbol, record.exchange or "KRX"
            )
            if self._instrument_service is not None
            else record.symbol
        )
        await self._eventbus.publish(
            NotificationEvent(
                level="warning",
                title="체결 over-attribution 의심 (모의 fallback)",
                message=(
                    f"잔고 역도출 fallback 이 {symbol_label} 주문(odno="
                    f"{broker_order_id})을 recorded={recorded} 로 올렸으나, 이후 "
                    f"ccld 가 더 낮은 누적={observed_cumulative} (diff={diff})를 "
                    "반환했습니다. 비가역이라 정정되지 않으며 협소 외부 매수 흡수 "
                    "가능성을 경보합니다(§11.4·§11.7)."
                ),
                category="reconcile",
            )
        )

    def _unanswered_buys(self) -> set[str]:
        """접수 여부를 모르거나 보내는 중인 매수의 종목(보낸 꼴)."""
        found = self._tracker.submissions.unanswered(self._account_id, Stage)
        return {sent_symbol(order.symbol) for order in found if order.side == "buy"}

    async def _apply_position_fallback(self) -> int:
        """position-derived bounded fallback (§11). 적용 건수 반환."""
        if not (self._fallback_enabled and self._trade_service is not None):
            return 0
        if not self._broker.backfills_from_holdings():
            return 0

        open_orders = await self._tracker.get_open_orders(self._account_id)
        open_buy_count_by_symbol: dict[str, int] = {}
        for o in open_orders:
            if o.side == "buy":
                open_buy_count_by_symbol[o.symbol] = (
                    open_buy_count_by_symbol.get(o.symbol, 0) + 1
                )
        unrecovered_buys = [
            o
            for o in open_orders
            if o.side == "buy" and o.recorded_filled_qty == 0 and o.ordered_qty > 0
        ]
        held = {h.record.order_id for h in self._tracker.held_fills(self._account_id)}
        unrecovered_buys = [o for o in unrecovered_buys if o.order_id not in held]
        if not unrecovered_buys:
            return 0

        unsure = self._unanswered_buys()
        broker_positions = await self._broker.get_positions()
        broker_qty_by_symbol: dict[str, float] = {}
        avg_price_by_symbol: dict[str, float] = {}
        for bp in broker_positions:
            symbol = str(bp.get("symbol", ""))
            if not symbol:
                continue
            qty = float(bp.get("quantity", 0.0) or 0.0)
            broker_qty_by_symbol[symbol] = broker_qty_by_symbol.get(symbol, 0.0) + qty
            if symbol not in avg_price_by_symbol:
                avg_price_by_symbol[symbol] = float(bp.get("avg_price", 0.0) or 0.0)

        internal_positions = await self._trade_service.get_all_positions(
            account_id=self._account_id
        )
        internal_qty_by_symbol: dict[str, float] = {}
        for p in internal_positions:
            if p.quantity > 0:
                internal_qty_by_symbol[p.symbol] = (
                    internal_qty_by_symbol.get(p.symbol, 0.0) + p.quantity
                )

        buys_by_symbol: dict[str, list[OrderTrackerRecord]] = {}
        for o in unrecovered_buys:
            buys_by_symbol.setdefault(o.symbol, []).append(o)

        applied = 0
        for symbol, orders in buys_by_symbol.items():
            if sent_symbol(symbol) in unsure | self._unanswered_buys():
                logger.debug(
                    "fallback 미적용(접수 여부를 모르거나 보내는 중인 매수): "
                    "account=%s symbol=%s",
                    self._account_id,
                    symbol,
                )
                continue
            if open_buy_count_by_symbol.get(symbol, 0) != 1:
                logger.debug(
                    "fallback 미적용(다중 non-terminal open buy): account=%s "
                    "symbol=%s open_buy_count=%d",
                    self._account_id,
                    symbol,
                    open_buy_count_by_symbol.get(symbol, 0),
                )
                continue
            order = orders[0]
            broker_qty = broker_qty_by_symbol.get(symbol, 0.0)
            internal_qty = internal_qty_by_symbol.get(symbol, 0.0)
            excess = broker_qty - internal_qty
            if excess <= 0:
                continue
            if excess != order.ordered_qty:
                logger.debug(
                    "fallback 미적용(partial/모호 excess): account=%s symbol=%s "
                    "excess=%s ordered=%s — D+1 ccld 대기",
                    self._account_id,
                    symbol,
                    excess,
                    order.ordered_qty,
                )
                continue
            avg_price = avg_price_by_symbol.get(symbol, order.avg_fill_price)
            number, day = order.broker_order_id, order.submitted_date
            if known_amount(avg_price) is None:
                reason = "잔고의 평균가를 모른다"
                await self._hold(order, UnfitFill(number, day, reason, filled=True))
                continue
            delta = await self._applier.apply_cumulative(
                account_id=self._account_id,
                report=FillReport(
                    number=number,
                    date=day,
                    cumulative=order.ordered_qty,
                    price=avg_price,
                    basis=PriceBasis.FILLED,
                    symbol=order.symbol,
                    side=order.side,
                    quantity=order.ordered_qty,
                ),
            )
            if delta > 0:
                applied += 1
                self._fallback_verify[order_number_key(number)] = _FallbackVerifyEntry(
                    recorded=order.ordered_qty,
                    submitted_date=order.submitted_date,
                )
                logger.info(
                    "position-derived fallback 수렴: account=%s symbol=%s odno=%s "
                    "order=%s full_fill=%s @ %s (excess==ordered)",
                    self._account_id,
                    symbol,
                    order.broker_order_id,
                    order.order_id,
                    order.ordered_qty,
                    avg_price,
                )
        return applied
