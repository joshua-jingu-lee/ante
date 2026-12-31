"""접수 여부를 모르는 주문을 알리고, 그 날의 체결 내역으로 끝낸다.

규칙의 정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 4.7절."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import ExitStack
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING

from ante.broker.submission_match import (
    Matches,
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
from ante.core.fill_report import order_number_key, sent_symbol
from ante.core.money import money
from ante.core.time import business_date
from ante.eventbus.events import NotificationEvent, OrderSubmittedEvent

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
    "실행 중인 봇을 정지하거나(멈춘 봇은 다시 실행한 뒤 정지합니다) 봇을 지우면 예약이 "
    "풀립니다."
)

_SEEN = (
    "앞서 끝낸 주문인데, 그 주문의 것일 수 있는 체결을 내역에서 보아 매수의 예약을 "
    "풀지 않았습니다. 증권사 앱에서 확인하세요. 실행 중인 봇을 정지하거나(멈춘 봇은 "
    "다시 실행한 뒤 정지합니다) 봇을 지우면 풀리고, 그 금액이 다시 쓸 수 있는 "
    "돈으로 보입니다."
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
        "체결 내역에서 하나로 정해지면 추적에 붙이고 알립니다. 주문을 낸 날이 지나면 "
        "그 날의 체결 내역으로 끝내고, 내역으로 가를 수 없으면 끝내지 않습니다. 더 "
        "기다리지 않으려면"
        if dated
        else "이 증권사는 체결 내역의 날짜의 기준을 확인하지 못해, 낸 날이 지나도 "
        "내역으로 끝내지 않습니다. 끝내려면"
    )
    return (
        "증권사 앱에서 이 주문을 확인하세요. 지금은 체결됐어도 장부에 없습니다. "
        f"{how} 앱에서 이 주문과 보유를 정리한 뒤 봇을 정지하고 지우세요: "
        f"{', '.join(ends)}"
    )


def _taken(order: Submission, rows: list[SeenRow], of: dict[str, str]) -> list[SeenRow]:
    """다른 주문의 번호인데 이 주문의 조건과 맞는 체결. ``of`` 는 번호의 주문이다."""
    sent, mine = _asked(order).terms, f"{order.symbol}{order.side}{int(order.quantity)}"
    taken = [r for r in rows if r.filled != 0 and of.get(r.key, mine) != mine]
    return [r for r in taken if same_terms(row_terms(r), sent) is not False]


def _without(orders: list[Unanswered], ended: set[str]) -> list[Unanswered]:
    return [order for order in orders if order.order_id not in ended]


def _could_be(
    order: Submission, rows: list[SeenRow], of: dict[str, str], gone: Collection[str]
) -> list[SeenRow]:
    """그 주문의 것일 수 있는 남은 행. ``gone`` 은 다른 주문의 것으로 정해진 번호다."""
    sent = _asked(order).terms
    free = [r for r in rows if r.key not in {*of, *gone} and _original(r) not in of]
    ours = [Terms(r.date, r.symbol, r.side, None) for r in free]
    near = [r for r, terms in zip(free, ours) if same_terms(terms, sent) is None]
    return near + _taken(order, rows, of)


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
        """``dated`` 가 거짓이면 이력의 날짜를 믿지 못해 붙이지도 끝내지도 않는다."""
        self._account_id = account_id
        self._tracker = tracker
        self._send = _nowhere if eventbus is None else eventbus.publish
        self._label = label
        self._dated = dated
        self._treasury = treasury
        self._asked_day = ""
        self._found: set[tuple[str, str]] = set()
        self._bound: set[str] = set()
        self._maybe: dict[str, set[tuple[str, bool]]] = {}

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
        left = store.left(self._account_id)
        self._maybe = {i: self._maybe.get(i, set()) for i in [o.order_id for o in left]}
        seen = {order_id for order_id in bound if self._maybe.get(order_id)}
        for order_id in bound - seen - self._bound:
            if self._treasury is not None and self._treasury.owes(order_id):
                with store.notices.claim((order_id,)):
                    pass
        self._bound = self._bound - last | bound
        left = [order for order in left if order.order_id in bound]
        await self._remind([o for o in left if o.order_id in seen], _SEEN)
        await self._remind([o for o in left if o.order_id not in seen], _BOUND)

    def _weighed(
        self,
        here: dict[str, Submission],
        rows: list[SeenRow],
        of: dict[str, str],
        gone: set[str],
        nameless: Collection[str | None],
    ) -> set[str]:
        """그 주문의 것일 수 있는 체결을 지금까지 본 주문. 남의 것이 되면 잊는다."""
        lost = {name and sent_symbol(name) for name in nameless}
        for order_id, order in here.items():
            others = gone - {order_number_key(order.broker_order_id or "")}
            near = _could_be(order, rows, of, others)
            seen = self._maybe.setdefault(order_id, set())
            seen |= {(row.key, row.key in of) for row in near if row.filled != 0}
            if order.absent_at and lost & {None, "", sent_symbol(order.symbol)}:
                seen.add(("", True))
            seen -= {(number, False) for number in {*of, *others}}
        return {order_id for order_id in here if self._maybe[order_id]}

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

    def next_day(self, alone: str = "") -> str:
        """이번에 따로 물을 날. 여럿이면 돌아가며 준다. 없으면 빈 글이다.

        ``alone`` 은 본 조회가 없던 폴의 오늘이다. 모르는 주문이 있으면 그 날도 든다."""
        days = sorted({order.submitted_date for order in self._due()})
        unknown = self._tracker.submissions.unknown(self._account_id)
        if self._dated() and any(o.submitted_date == alone for o in unknown):
            days.append(alone)
        later = (day for day in days if day > self._asked_day)
        self._asked_day = next(later, days[0] if days else "")
        return self._asked_day

    def asks_past(self) -> bool:
        """오늘 말고 물을 날이 있는지."""
        return bool(self._due())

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

    async def settle(self, day: str, today: str, answer: Answer | None) -> list[str]:
        """그 날의 답으로 모르는 주문을 붙이거나 끝내고, 앞서 끝낸 주문의 행을 지운다.

        붙인 주문을 준다. ``today`` 는 묻기 앞에 본 오늘이다. 그 날의 답이면 붙이거나
        알리기만 한다.
        """
        store, account_id = self._tracker.submissions, self._account_id
        rows, error = answer or ([], None)
        whole = answer is not None and (error is None or error.query == NAMELESS_FILLS)
        nameless = error.nameless if error else frozenset[str]()
        store.saw_nameless_apart(account_id, day, nameless, whole=whole)
        held = {h.record.order_id for h in self._tracker.held_fills(account_id)}
        read = self._tracker.numbers_on
        before = await read(account_id, day)
        sent = await self._tracker.sent_on(account_id, day)
        left_over, sending = store.rivals(account_id)
        free = [o for o in left_over if o.order_id not in held]
        here = {o.order_id: o for o in free if o.submitted_date == day}
        unknown = {i for i, order in here.items() if order.absent_at is None}
        last = {order.order_id for order in self._due()} & here.keys() - unknown
        own = {o.broker_order_id or "" for i, o in here.items() if store.unseen(i)}
        own = {order_number_key(number) for number in own}
        numbers = {number: of for number, of in before.items() if number not in own}
        owned = {order_number_key(o.broker_order_id or "") for o in here.values()}
        named = owned - {""} if day == today else set[str]()
        asked = [
            _asked(o)
            for i, o in here.items()
            if (i, "") not in self._found and not (day == today and o.broker_order_id)
        ]
        match = partial(
            match_submissions,
            rows=rows,
            whole=whole,
            nameless=nameless,
            known={(number, day) for number in numbers.keys() | named} | self._found,
            sending=[_asked(o).terms for o in sending],
            changed=[Terms(day, o.symbol, o.side, o.ordered_qty) for o in sent],
            day=day,
            today=today,
        )
        found = match(asked)
        decided = found.attached or found.notices
        if decided and await read(account_id, day) != before:
            return []
        matched = [(here[order.order_id], row) for order, row in found.attached]
        attached, lost = await self._attach(matched, owned, day < today)
        taken = {row.key for o, row in matched if o.order_id in attached}
        weighed = self._weighed(here, rows, numbers, owned | taken, nameless)
        lost += self._cleared(found, match(_without(asked, last)), here)
        seen = NoticeKind.APPEARED
        told = {o.order_id: (self._notice(seen, [o], [r]), [r]) for o, r in lost}
        pairs = {(order_id, "") for order_id in told}
        paired = {order_id for order_id, _ in pairs | self._found}
        unsure = last - paired - {order.order_id for order in found.ended}
        vague: dict[str, list[SeenRow]] = {}
        for kind, group, left in found.notices:
            ids = [order.order_id for order in group]
            vague |= dict.fromkeys(ids, left)
            if kind is NoticeKind.NOT_FOUND and ids[0] in unknown:
                told_of = {key for key, on in self._found if on == day}
                left = _could_be(here[ids[0]], rows, numbers, taken | told_of)
                why = "" if rows else "그 날의 체결 내역에 행이 없습니다."
                if any(row.key in numbers for row in left):
                    why = "다른 주문이 쓰는 번호의 체결이 있습니다."
                notice = self._notice(kind, [here[ids[0]]], left, why)
                told.setdefault(ids[0], (notice, []))
            elif kind is NoticeKind.SEVERAL and day < today:
                notice = self._notice(kind, [here[i] for i in ids], left)
                told |= dict.fromkeys(ids, (notice, left))
            elif waiting := [here[i] for i in ids if i in unknown]:
                notice = self._notice(NoticeKind.UNCLEAR, waiting, left)
                await self._told(("가름", *ids), notice)
        unread = [o for i, o in here.items() if i in last and not whole]
        await self._remind(unread, _UNREAD)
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
        store.clear(last - weighed if whole else ())
        ended = unknown & (told.keys() | {i for i, _ in self._found})
        open_ = [*store.unknown(account_id), *store.sending(account_id)]
        waits = {o.order_id for o in open_ if o.submitted_date == day} - ended
        contended = bool(waits) and self._dated()
        await self._tell_kept(here, last & weighed if whole and contended else set())
        await self._drop(last if whole and not contended else set(), ended)
        return attached

    async def _tell_kept(self, here: dict[str, Submission], seen: set[str]) -> None:
        """그 날의 다른 주문이 남은 동안에도, 체결을 보아 묶은 예약을 알린다."""
        if seen and (kept := await self._tracker.submissions.reserved(seen)):
            await self._remind([o for i, o in here.items() if i in kept], _SEEN)

    def _cleared(
        self, found: Matches, alone: Matches, here: dict[str, Submission]
    ) -> list[tuple[Submission, SeenRow]]:
        """끝낸 주문 때문에만 가를 수 없던 주문의 짝. ``alone`` 은 그것을 뺀 답이다."""
        doubt, several = NoticeKind.UNCLEAR, NoticeKind.SEVERAL
        vague = {o.order_id for kind, g, _ in found.notices if kind is doubt for o in g}
        if not self._dated():
            return []
        more = [n for n in alone.notices if n[0] is several]
        found.notices += [n for n in more if n[1][0].order_id in vague]
        return [(here[o.order_id], r) for o, r in alone.attached if o.order_id in vague]

    async def _attach(
        self,
        pairs: Iterable[tuple[Submission, SeenRow]],
        owned: set[str],
        over: bool,
    ) -> tuple[list[str], list[tuple[Submission, SeenRow]]]:
        """모르는 주문을 추적에 붙이고 알린다. 붙인 것과, 붙이지 않고 끝낼 짝을 준다."""
        attached: list[str] = []
        lost: list[tuple[Submission, SeenRow]] = []
        for order, row in pairs:
            with logged("모르는 주문의 붙이기", self._account_id):
                free = order.broker_order_id is None and row.key not in owned
                may = free and self._dated()
                if may and await self._tracker.revive(order, row.number):
                    attached.append(order.order_id)
                    await self._tell_attached(order, row)
                    continue
                known = self._tracker.order_by_number
                taken = await known(order.account_id, row.number, row.date)
                mine = taken is not None and taken.record.order_id == order.order_id
                if row.filled and order.absent_at or (over and (taken is None or mine)):
                    lost.append((order, row))
        return attached, lost

    async def _tell_attached(self, order: Submission, row: SeenRow) -> None:
        """붙인 주문의 접수를 전략에, 붙였음을 사람에게 알린다."""
        event = OrderSubmittedEvent(
            account_id=order.account_id,
            order_id=order.order_id,
            bot_id=order.bot_id,
            strategy_id=order.strategy_id,
            broker_order_id=row.number,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            order_type=order.order_type,
            price=order.price,
            exchange=order.exchange,
            stop_price=order.stop_price,
        )
        notice = self._notice(NoticeKind.ATTACHED, [order], [row])
        for told in (event, _shown(notice)):
            with logged("붙인 주문의 통보", self._account_id):
                await self._send(told)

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
            "반영하지 않았습니다. 보유는 대사가 이미 맞췄을 수 있으니 고치기 전에 "
            "장부와 증권사 앱의 보유를 견주세요."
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
        elif kind is NoticeKind.ATTACHED:
            title, level = "접수 여부를 모르던 주문을 내역에서 찾아 붙임", "warning"
            end = (
                "이제 추적하고 체결을 장부에 반영합니다. 직접 낸 주문이면 확인하세요. "
                "정지가 취소하기로 한 주문이면 곧 취소를 요청하고, 아니면 저절로 "
                "취소되지 않습니다."
            )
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
