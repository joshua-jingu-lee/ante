"""접수 여부를 모르는 주문을 알리고, 그 날의 체결 내역으로 끝낸다.

규칙의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 4.7절."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ante.broker.submission_match import (
    NoticeKind,
    Terms,
    Unanswered,
    match_submissions,
    row_terms,
    same_terms,
)
from ante.broker.unfinished_lists import NAMELESS_FILLS, logged
from ante.broker.unfit_fills import _nowhere, _shown
from ante.core import clock
from ante.core.fill_report import order_number_key
from ante.core.money import money
from ante.core.time import business_date
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.broker.exceptions import IncompleteListError
    from ante.broker.fill_rows import SeenRow
    from ante.eventbus.bus import EventBus
    from ante.trade.order_submissions import Submission
    from ante.trade.order_tracker import OrderTracker
    from ante.treasury.treasury import Treasury

type Answer = tuple[list[SeenRow], IncompleteListError | None]

TOLD_AT_ONCE = 10
"이어지는 알림 하나에 싣는 주문의 수."
TOLD_BYTES = 2 * 4_000
"그 알림의 글의 길이(UTF-16). 텔레그램의 한도 4,096자에서 제목의 몫을 남긴다."


_UNSURE = (
    "앞서 찾지 못해 끝낸 주문의 체결인지 마지막 확인에서 가르지 못했습니다. 거래와 "
    "예산에 반영하지 않았습니다. 증권사 앱에서 확인하세요."
)

_UNREAD = (
    "앞서 끝낸 주문인데, 마지막으로 확인할 그 날의 체결 내역을 다시 읽지 못하고 "
    "있습니다. 읽을 때까지 다시 묻습니다. 증권사 앱에서 체결을 확인하세요."
)

_BOUND = (
    "앞서 끝낸 주문인데 매수의 예약이 남아 있습니다. 증권사 앱에서 체결을 확인하세요. "
    "실행 중인 봇을 정지하거나 봇을 지우면 예약이 풀립니다."
)


def _original(row: SeenRow) -> str:
    """견주는 꼴의 원주문번호."""
    return order_number_key(str(row.item.get("original_order_id") or ""))


def _asked(order: Submission) -> Unanswered:
    """짝의 함수에 넘기는 꼴."""
    sent = (order.submitted_date, order.symbol, order.side, order.quantity)
    terms = Terms(*sent, order.price, order.stop_price)
    return Unanswered(order.order_id, order.bot_id, order.order_type, terms)


def _todo(bots: Iterable[str], *, dated: bool) -> str:
    """끝나지 않은 주문의 알림에 적는 할 일. ``dated`` 는 이력으로 끝내는지다."""
    ends = [f"`ante bot stop {b}`, `ante bot remove {b} --yes`" for b in bots]
    how = (
        "주문을 낸 날이 지나면 그 날의 체결 내역으로 끝내고, 내역으로 가를 수 없으면 "
        "끝내지 않습니다. 더 기다리지 않으려면"
        if dated
        else "이 증권사는 체결 내역의 날짜의 기준을 확인하지 못해, 낸 날이 지나도 "
        "내역으로 끝내지 않습니다. 끝내려면"
    )
    return (
        "증권사 앱에서 이 주문을 확인하세요. 체결됐어도 장부에 반영되지 않습니다. "
        f"{how} 앱에서 이 주문과 보유를 정리한 뒤 봇을 정지하고 지우세요: "
        f"{', '.join(ends)}"
    )


def _taken(order: Submission, rows: list[SeenRow], of: dict[str, str]) -> list[SeenRow]:
    """다른 주문의 번호인데 이 주문의 조건과 맞는 체결. ``of`` 는 번호의 주문이다."""
    sent, mine = _asked(order).terms, f"{order.symbol}{order.side}{int(order.quantity)}"
    taken = [r for r in rows if r.filled != 0 and of.get(r.key, mine) != mine]
    return [r for r in taken if same_terms(row_terms(r), sent) is not False]


class UnansweredOrders:
    """계좌 하나의 모르는 주문의 알림과 끝. ``_found`` 는 이미 알린 주문과 행이다."""

    def __init__(
        self,
        account_id: str,
        tracker: OrderTracker,
        eventbus: EventBus | None,
        label: Callable[[str, str | None], str],
        treasury: Treasury | None = None,
        dated: Callable[[], bool] = lambda: True,
    ) -> None:
        """``dated`` 가 거짓이면 이력의 날짜를 믿지 못해 모르는 주문을 끝내지 않는다."""
        self._account_id = account_id
        self._tracker = tracker
        self._send = _nowhere if eventbus is None else eventbus.publish
        self._label = label
        self._dated = dated
        self._treasury = treasury
        self._asked_day = ""
        self._found: set[tuple[str, str]] = set()
        self._bound: set[str] = set()

    async def _revived(self, order: Submission) -> bool:
        """그 주문의 추적을 지금 되살렸는가."""
        unseen = self._tracker.submissions.unseen
        if unseen(order.order_id):
            return False
        with logged("추적하지 못한 주문의 되살리기", self._account_id):
            await self._tracker.revive(order)
        return unseen(order.order_id)

    async def look(self) -> None:
        """추적을 되살리거나 알리고, 예산을 환수한 봇의 것은 목록 없이 끝낸다."""
        store, left = self._tracker.submissions, []
        if not self._dated():
            store.undated.add(self._account_id)
        for order in store.unknown(self._account_id):
            if await self._revived(order):
                continue
            with logged("접수 여부를 모르는 주문의 확인", self._account_id):
                if not await self._tracker.is_refunded(order.bot_id):
                    left.append(order)
                    continue
                why = "봇이 지워져 예산이 환수됐습니다."
                notice = self._notice(NoticeKind.NOT_FOUND, [order], why=why)
                if await self._told((notice.title, order.order_id), notice):
                    await store.end([order.order_id], clock.now(UTC).isoformat())
        await self._remind(left)
        with logged("예약이 남은 끝낸 주문의 확인", self._account_id):
            await self._drop(self._bound)

    async def _drop(self, last: set[str], ended: Collection[str] = ()) -> None:
        """끝을 적고, 마지막 물음을 마친 주문의 행을 예약이 남지 않았을 때만 지운다."""
        store = self._tracker.submissions
        bound = await store.reserved(last) if last else set()
        await store.end(ended, clock.now(UTC).isoformat(), last - bound)
        for order_id in filter(store.lost, ended):
            await self._tracker.mark_terminal(order_id, "expired")
        self._bound = self._bound - last | bound
        left = store.left(self._account_id)
        await self._remind([o for o in left if o.order_id in bound], _BOUND)

    async def _remind(self, orders: list[Submission], why: str = "") -> None:
        """이어지는 알림. 6시간이 지난 주문을 봇마다 묶고, 많거나 길면 나눈다."""
        submissions = self._tracker.submissions
        for bot in dict.fromkeys(order.bot_id for order in orders):
            waiting = [order for order in orders if order.bot_id == bot]
            while waiting:
                with (
                    logged("모르는 주문의 알림", self._account_id),
                    ExitStack() as told,
                ):
                    due: list[Submission] = []
                    while waiting and len(due) < TOLD_AT_ONCE:
                        if due:
                            more = [*due, waiting[0]]
                            text = self._notice(NoticeKind.LEFT, more, why=why).message
                            if len(text.encode("utf-16-le")) > TOLD_BYTES:
                                break
                        order = waiting.pop(0)
                        if told.enter_context(
                            submissions.notices.claim((order.order_id,))
                        ):
                            due.append(order)
                    if due:
                        notice = self._notice(NoticeKind.LEFT, due, why=why)
                        await self._send(_shown(notice))

    def next_day(self) -> str:
        """이번에 물을 지난 날. 여럿이면 돌아가며 준다. 없으면 빈 글이다."""
        days = sorted({order.submitted_date for order in self._due()})
        later = (day for day in days if day > self._asked_day)
        self._asked_day = next(later, days[0] if days else "")
        return self._asked_day

    def _due(self) -> list[Submission]:
        """제출일이 지난 모르는 주문과, 끝낸 날이 지난 주문."""
        zone = self._tracker.day_zone(self._account_id)
        today = business_date(clock.now(UTC), zone)
        left = self._tracker.submissions.left(self._account_id)
        left = [order for order in left if order.order_id not in self._bound]
        left = [o for o in left if o.absent_at or self._dated()]
        times = [
            datetime.fromisoformat(o.absent_at) if o.absent_at else None for o in left
        ]
        days = [business_date(at, zone) if at else "" for at in times]
        return [o for o, day in zip(left, days) if (day or o.submitted_date) < today]

    async def settle(self, day: str, answer: Answer | None) -> None:
        """그 날의 답으로 모르는 주문을 끝내고, 앞서 끝낸 주문의 행을 지운다."""
        store, account_id = self._tracker.submissions, self._account_id
        zone = self._tracker.day_zone(self._account_id)
        rows, error = answer or ([], None)
        whole = answer is not None and (error is None or error.query == NAMELESS_FILLS)
        nameless = error.nameless if error else frozenset[str]()
        store.saw_nameless_apart(account_id, day, nameless, whole=whole)
        held = {h.record.order_id for h in self._tracker.held_fills(account_id)}
        free = [o for o in store.left(account_id) if o.order_id not in held]
        here = {o.order_id: o for o in free if o.submitted_date == day}
        unknown = {i for i, order in here.items() if order.absent_at is None}
        last = {order.order_id for order in self._due()} & here.keys() - unknown
        own = {o.broker_order_id or "" for i, o in here.items() if store.unseen(i)}
        own = {order_number_key(number) for number in own}
        numbers = await self._tracker.numbers_on(account_id, day)
        numbers = {number: of for number, of in numbers.items() if number not in own}
        found = match_submissions(
            [_asked(o) for i, o in here.items() if (i, "") not in self._found],
            rows,
            whole=whole,
            nameless=nameless,
            known={(number, day) for number in numbers} | self._found,
            sending=[_asked(o).terms for o in store.sending(account_id)],
            changed=(),
            day=day,
            today=business_date(clock.now(UTC), zone),
        )
        seen = NoticeKind.APPEARED
        told = {
            o.order_id: (self._notice(seen, [here[o.order_id]], [row]), [row])
            for o, row in found.attached
        }
        pairs = {(order_id, "") for order_id in told}
        paired = {order_id for order_id, _ in pairs | self._found}
        unsure = last - paired - {order.order_id for order in found.ended}
        vague: dict[str, list[SeenRow]] = {}
        for kind, group, left in found.notices:
            ids = [order.order_id for order in group]
            vague |= dict.fromkeys(ids, left)
            if kind is NoticeKind.NOT_FOUND and ids[0] in unknown:
                left = [r for r in left if _original(r) not in numbers]
                why = "" if rows else "그 날의 체결 내역에 행이 없습니다."
                if taken := _taken(here[ids[0]], rows, numbers):
                    left, why = left + taken, "다른 주문이 쓰는 번호의 체결이 있습니다."
                notice = self._notice(kind, [here[ids[0]]], left, why)
                told.setdefault(ids[0], (notice, []))
            elif kind is NoticeKind.SEVERAL:
                notice = self._notice(kind, [here[i] for i in ids], left)
                told |= dict.fromkeys(ids, (notice, left))
            elif waiting := [here[i] for i in ids if i in unknown]:
                await self._told(("가름", *ids), self._notice(kind, waiting, left))
        if not whole:
            await self._remind([o for i, o in here.items() if i in last], _UNREAD)
        for order_id in unsure if whole else ():
            left = vague.get(order_id, [])
            notice = self._notice(NoticeKind.UNCLEAR, [here[order_id]], left, _UNSURE)
            told[order_id] = (notice, [])
        told = self._sure(told, unknown)
        for order_id, (notice, shown) in list(told.items()):
            if not await self._told((notice.title, notice.message), notice):
                del told[order_id]
                last.discard(order_id)
            else:
                self._found |= {(r.key, day) for r in shown} | {(order_id, "")} & pairs
        ended = unknown & (told.keys() | {i for i, _ in self._found})
        await self._drop(last if whole else set(), ended)

    def _sure[T](self, told: dict[str, T], unknown: set[str]) -> dict[str, T]:
        """날짜의 근거가 없으면 모르는 주문의 끝을 뺀 것이다."""
        if self._dated():
            return told
        return {i: end for i, end in told.items() if i not in unknown}

    async def _told(self, key: tuple[str, ...], notice: NotificationEvent) -> bool:
        """알린다. 6시간 안에 알린 것이면 다시 내지 않는다. 내지 못했으면 거짓이다."""
        with logged("모르는 주문의 알림", self._account_id):
            with self._tracker.submissions.notices.claim(key) as due:
                if due:
                    await self._send(_shown(notice))
            return True
        return False

    def _notice(
        self,
        kind: NoticeKind,
        orders: list[Submission],
        rows: Sequence[SeenRow] = (),
        why: str = "",
    ) -> NotificationEvent:
        """주문들과 내역의 주문번호와 할 일을 적은 알림. ``why`` 는 끝낸 까닭이다."""
        bots = dict.fromkeys(o.bot_id for o in orders)
        level, end = "error", _todo(bots, dated=self._dated())
        held: dict[str, str] = {}
        lost = (
            "내역에서 체결을 찾았습니다. 장부에 붙이지 않고 끝냈고, 거래와 예산에 "
            "반영하지 않았습니다. 증권사 앱에서 확인하세요."
        )
        if kind is NoticeKind.LEFT:
            title, end = "주문 접수 여부 미상", why or end
            if not why and any(o.side == "buy" for o in orders):
                end = f"매수의 예약은 적어도 끝이 정해질 때까지 묶입니다. {end}"
            if (t := self._treasury) is not None:
                held = {
                    order_id: f" · 묶인 예약 {money(amount, t.currency)}"
                    for order_id, amount in t.get_reservations(orders[0].bot_id).items()
                }
        elif kind is NoticeKind.NOT_FOUND:
            title = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"
            sure = not (why or rows or orders[0].broker_order_id)
            level, end = "info" if sure else "error", f"{why} 증권사 앱에서 확인하세요."
        elif kind is NoticeKind.APPEARED:
            title, end = "찾지 못해 끝낸 주문의 체결이 나타남 — 직접 확인 필요", lost
        else:
            title = "접수 여부를 모르는 주문과 맞는 주문을 가르지 못함 — 직접 확인 필요"
            end = why or (lost if kind is NoticeKind.SEVERAL else end)
        lines = [
            f"계좌 `{o.account_id}` · 봇 `{o.bot_id}` · 주문 `{o.order_id}` · "
            f"주문번호 {o.broker_order_id or '모름'}\n"
            f"{'매수' if o.side == 'buy' else '매도'} "
            f"{self._label(o.symbol, o.exchange)} {o.quantity:g}주 · {o.submitted_date}"
            f"{held.get(o.order_id, '')}"
            for o in orders
        ]
        if rows:
            numbers = dict.fromkeys(f"`{row.number}`" for row in rows)
            lines.append(f"내역에서 볼 주문번호 {', '.join(numbers)}")
        message = "\n".join([*lines, end.strip()]).rstrip()
        return NotificationEvent(
            level=level, title=title, message=message, category="trade"
        )
