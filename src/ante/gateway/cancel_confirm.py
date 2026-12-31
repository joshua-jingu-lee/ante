"""보낸 취소를 줄 밖에서 계좌마다 확인해 맡은 끝을 낸다.

규칙의 정본: ``docs/specs/api-gateway/api-gateway.md`` 「이벤트 연동」."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import Context
from dataclasses import dataclass, field
from math import inf
from typing import TYPE_CHECKING, Any

from ante.broker.base import HistoryProof, history_proved
from ante.core import clock
from ante.core.fill_report import order_number_key

if TYPE_CHECKING:
    from ante.trade.order_tracker import OrderTrackerRecord

logger = logging.getLogger(__name__)

CALM_SECONDS, AGAIN_SECONDS = 1.0, 2.0
ANSWER_SECONDS, PATIENCE_SECONDS = 5.0, 60.0
UNCONFIRMED = "취소를 보냈으나 확인하지 못함"
NEEDED = frozenset(
    {
        HistoryProof.LOCAL_DATE,
        HistoryProof.NUMBER_ONCE,
        HistoryProof.CANCEL_DONE,
        HistoryProof.FILLS_FINAL,
    }
)
"확인을 여는 조건. 모두 선 어댑터에만 묻는다."

type Rows = list[dict[str, Any]] | None
type End = Callable[[str], Awaitable[None]]


@dataclass(eq=False, slots=True)
class _Sent:
    """맡은 취소 하나. ``end`` 는 실패의 사유로 끝을 낸다. 빈 글이면 취소됨이다."""

    order: OrderTrackerRecord
    end: End
    since: float
    asked: int = 0
    over: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(eq=False, slots=True)
class _Line:
    """계좌 하나의 나가 있는 취소의 수, 마지막 취소의 때, 다시 물을 때, 맡은 것."""

    underway: int = 0
    last: float = -inf
    due: float = -inf
    waiting: list[_Sent] = field(default_factory=list)
    task: asyncio.Task[Any] | None = None
    asking: asyncio.Task[Any] | None = None


def doubt(
    order: OrderTrackerRecord, rows: list[dict[str, Any]], sent: Iterable[str]
) -> str | None:
    """취소로 끝났다고 하지 못하는 까닭. 끝났으면 빈 글, 처리 중일 수 있으면 없다.

    ``sent`` 는 이 주문에 보낸 취소들의 응답이 준 번호다. 그 취소의 행만 근거로 쓴다.
    """
    key = order_number_key(order.broker_order_id), order.submitted_date
    ours = {order_number_key(number) for number in sent} - {"", key[0]}
    if not ours:
        return "보낸 취소의 번호를 받지 못했다"
    mine = [r for r in rows if (order_number_key(r["order_id"]), r["timestamp"]) == key]
    if order.number_unknown or len(mine) > 1:
        return "번호로 행 하나를 고르지 못했다"
    if not mine:
        return None
    [row] = mine
    filled, terms = (
        row["filled_quantity"],
        (order.symbol, order.side, order.ordered_qty),
    )
    if (row["symbol"], row["side"], row["quantity"]) != terms:
        return "종목이나 방향이나 수량이 추적과 다르다"
    if ours.isdisjoint(row["cancelled_by"]):
        return "전량 체결됐다" if order.is_whole(filled) else None
    return "" if filled == order.recorded_filled_qty else "체결이 추적과 다르다"


class CancelConfirm:
    """계좌마다 태스크 하나로, 취소가 멎은 뒤 증권사의 목록을 물어 끝을 낸다.

    ``ever_unconfirmed`` 는 확인하지 못함으로 끝난 적이 있는 주문이고 ``_numbers`` 는
    주문마다 보낸 취소들의 응답이 준 번호다. 둘 다 메모리에만 있다.
    """

    def __init__(self, tracker: Any, get_broker: Callable[[str], Awaitable[Any]]):
        self._tracker = tracker
        self._get_broker = get_broker
        self._sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
        self._lines: dict[str, _Line] = {}
        self._ends: set[asyncio.Task[Any]] = set()
        self._limit = inf
        self._numbers: dict[str, set[str]] = {}
        self.ever_unconfirmed: set[str] = set()
        self._ending: set[_Sent] = set()
        self.closed = False

    @contextmanager
    def underway(self, account_id: str) -> Iterator[None]:
        """블록이 도는 동안 그 계좌에 나가 있는 취소로 센다."""
        line = self._lines.setdefault(account_id, _Line())
        line.underway += 1
        try:
            yield
        finally:
            line.underway -= 1
            line.last = clock.monotonic()

    def took(self, order_id: str, number: str) -> None:
        """그 주문의 취소의 응답이 준 번호를 더한다. 빈 번호는 적지 않는다."""
        if order_number_key(number):
            self._numbers.setdefault(order_id, set()).add(number)

    def numbered(self, order_id: str) -> bool:
        """그 주문에 번호를 받은 취소가 있는지."""
        return order_id in self._numbers

    def hand(self, order: OrderTrackerRecord, end: End) -> None:
        """보낸 취소의 끝을 맡는다. 확인이 ``end`` 를 한 번 부른다."""
        line = self._lines.setdefault(order.account_id, _Line())
        line.waiting.append(_Sent(order, end, clock.monotonic()))
        if line.task is None or line.task.done():
            run = self._run(order.account_id, line)
            line.task = asyncio.create_task(run, context=Context())

    def holds(self, order_id: str) -> bool:
        """그 주문의 취소의 끝을 맡고 있는지."""
        lines = self._lines.values()
        return any(x.order.order_id == order_id for y in lines for x in y.waiting)

    def busy(self, account_id: str, mine: set[str]) -> bool:
        """그 계좌에 나가 있는 취소나, ``mine`` 이 아닌 주문의 맡은 끝이 있는지."""
        line = self._lines.get(account_id, _Line())
        held = {x.order.order_id for x in line.waiting}
        return line.underway > 0 or not held <= mine

    async def ended(self, order_ids: list[str]) -> None:
        """그 주문들의 맡은 끝과 내고 있는 끝을 모두 낼 때까지 기다린다."""
        held = [x for line in self._lines.values() for x in line.waiting]
        for one in (*self._ending, *held):
            if one.order.order_id in order_ids:
                await one.over.wait()

    async def close(self) -> None:
        """더 맡지 않고 맡은 것을 모두 끝낸다. 여러 번 불러도 기한은 처음의 하나다."""
        self.closed = True
        now = asyncio.get_running_loop().time()
        self._limit = min(self._limit, now + ANSWER_SECONDS)
        lines = list(self._lines.values())
        runs = {line.task for line in lines if line.task is not None}
        for run in runs:
            run.cancel()
        await self._give_up(*lines)
        await self._wait(runs | self._ends | {x.asking for x in lines if x.asking})

    async def _run(self, account_id: str, line: _Line) -> None:
        """맡은 것이 없어질 때까지 묻는다. 예외와 취소에서도 모두 끝낸 뒤 나간다."""
        try:
            while line.waiting:
                if await self._calm(line):
                    await self._round(account_id, line)
        except Exception:
            logger.warning("취소의 확인의 예외: %s", account_id, exc_info=True)
        finally:
            while line.waiting:
                await self._give_up(line)

    async def _calm(self, line: _Line) -> bool:
        """물을 때면 참이다. 제 기한이나 두 번의 물음을 넘긴 것은 묻지 않고 끝낸다."""
        now, due = clock.monotonic(), line.due
        calm = inf if line.underway else max(line.last + CALM_SECONDS, due)
        limits = {x: max(x.since + PATIENCE_SECONDS, due) for x in line.waiting}
        late = [x for x, at in limits.items() if x.asked > 1 or now >= at < calm]
        if late:
            await self._each(self._end(line, x, "제때 묻지 못했다") for x in late)
        elif now < calm:
            await self._sleep(min(CALM_SECONDS, calm - now))
        return not late and now >= calm

    async def _round(self, account_id: str, line: _Line) -> None:
        """한 번 묻고 그때 맡고 있던 것을 모두 가른다. 앞의 물음이 남았으면 없다."""
        batch, rows = list(line.waiting), None
        for one in batch:
            one.asked += 1
        if line.asking is None or line.asking.done():
            query = self._query(account_id, min(x.order.submitted_date for x in batch))
            line.asking = asyncio.create_task(query)
            await asyncio.wait({line.asking}, timeout=ANSWER_SECONDS)
            rows = line.asking.result() if line.asking.done() else None
        line.due = clock.monotonic() + AGAIN_SECONDS
        await self._each(self._settle(line, x, x.asked, rows) for x in batch)

    async def _query(self, account_id: str, since: str) -> Rows:
        """여는 조건이 모두 선 어댑터에만 묻는다. 실패는 경고만 남긴다."""
        try:
            broker = await self._get_broker(account_id)
            if history_proved(broker, NEEDED) is not True:
                return None
            rows: Rows = await broker.cancel_ends(since)
            return rows
        except Exception:
            logger.warning("취소의 확인의 조회 실패: %s", account_id, exc_info=True)
            return None

    async def _settle(self, line: _Line, one: _Sent, asked: int, rows: Rows) -> None:
        """지금의 추적과 답으로 하나를 가른다. 처리 중일 수 있으면 한 번 더 둔다."""
        why: str | None = (
            "확인을 여는 조건이 아직 서지 않았거나 추적이나 목록을 읽지 못했다"
        )
        with suppress(Exception):
            order = await self._latest(one.order.order_id)
            if not order.is_open:
                why = (
                    "" if order.status == "cancelled" else f"끝난 주문: {order.status}"
                )
            elif rows is not None:
                why = doubt(order, rows, self._numbers.get(order.order_id, ()))
        if why is not None or asked > 1:
            await self._end(line, one, "취소로 끝나지 않았다" if why is None else why)

    async def _latest(self, order_id: str) -> OrderTrackerRecord:
        """지금의 추적. 읽는 사이에 끝난 주문이면 다시 읽는다."""
        order = await self._tracker.get(order_id)
        current: OrderTrackerRecord = self._tracker.current(order)
        if current is order and order.is_open:
            current = await self._tracker.get(order_id)
        return current

    async def _give_up(self, *lines: _Line) -> None:
        """남은 것을 한 묶음으로 모두 확인하지 못함으로 끝낸다."""
        left = [(line, one) for line in lines for one in line.waiting]
        await self._each(self._end(line, one, "확인이 끊겼다") for line, one in left)

    async def _each(self, works: Iterable[Coroutine[Any, Any, None]]) -> None:
        """일마다 태스크를 띄우고 기한까지만 기다린다. 멈춘 구독자의 것은 두고 간다."""
        tasks: set[asyncio.Task[Any]] = {asyncio.create_task(w) for w in works}
        self._ends |= tasks
        for task in tasks:
            task.add_done_callback(self._ends.discard)
        await self._wait(tasks)

    async def _wait(self, tasks: set[asyncio.Task[Any]]) -> None:
        """끊지 않고 기다린다. 한 번의 기한과 닫기의 기한을 넘기지 않는다."""
        if tasks:
            left = self._limit - asyncio.get_running_loop().time()
            await asyncio.wait(tasks, timeout=max(0.0, min(left, ANSWER_SECONDS)))

    async def _end(self, line: _Line, one: _Sent, why: str) -> None:
        """맡은 끝을 한 번 내는 하나뿐인 자리. 발행의 예외는 ``Ending`` 이 남긴다."""
        if one not in line.waiting:
            return
        line.waiting.remove(one)
        self._ending.add(one)
        if why:
            self.ever_unconfirmed.add(one.order.order_id)
            why = f"{UNCONFIRMED}: {why}"
            logger.warning("%s (order_id=%s)", why, one.order.order_id)
        try:
            with suppress(Exception):
                await one.end(why)
        finally:
            self._ending.discard(one)
            one.over.set()
