"""보낸 취소를 정지와 삭제가 어떻게 세고 언제 다음으로 가는지의 틀 (#3965).

봇 관리자, 감독자의 기한, 게이트웨이와 그 확인, 추적기, 자금, 남은 주문의 회차, 국내
어댑터와 요청의 한도가 실제이고 증권사의 답과 시계만 가짜다. ``sure`` 가 아니면 증권사가
받은 취소를 어댑터가 「보냈으나 모른다」의 오류로 올리고, 확인은 ``answer`` 의 목록을
본다. 여는 조건이 선 어댑터는 이 틀에만 있다. 고치기 전의 소스에서도 돌아서 새 이름을
가져오지 않는다.

``fixtures/sent_cancels_before.json`` 을 다시 뜨려면 고치기 전의 커밋에서 이 파일만 얹고
``PYTHONPATH=src:. python -m tests.unit._sent_cancels <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from itertools import product
from pathlib import Path
from typing import Any

from ante.broker import base
from ante.broker.exceptions import CancelUnconfirmedError, IncompleteListError
from ante.core import clock
from ante.eventbus.events import (
    BotStoppedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
)
from tests.conftest import ManualClock
from tests.unit._budget_overlap_rig import BOT
from tests.unit._ending_rig import Cuts
from tests.unit._halt_lanes import OK, REFUSED, Order, _cancel_all, _Cell
from tests.unit._stop_limit_rig import TEN, Hands, within

STOP, DELETE, SUSPEND, KILL = "stop", "delete", "account", "kill"
STRATEGY, AGAIN = "strategy", "again"
WAYS = (STOP, DELETE, SUSPEND, KILL, STRATEGY, AGAIN)
"``again`` 은 처음의 취소가 모두 거부된 정지와 그 뒤의 다시 취소의 회차다."
SIZES = (1, 3, 10, 30)
DONE, OPEN, EMPTY, TORN, LATER = "done", "open", "empty", "torn", "later"
UNOPENED = "unopened"
ANSWERS = (DONE, OPEN, EMPTY, TORN, LATER, UNOPENED)
"""증권사의 목록의 꼴: 모두 취소됨, 아직 아님, 행이 없음, 끊김, 둘째에 취소됨. 끝은
여는 조건이 서지 않은 어댑터이고 지금의 제품이 그렇다."""
SHUT = "shut"
WAITING_TITLE = "멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요"


@dataclasses.dataclass
class Sent:
    """한 칸에서 본 것."""

    times: list[list[float]]
    "주문마다 취소가 증권사로 나간 때 전부."
    calls: list[str]
    events: list[str]
    replies: list[str]
    payloads: list[dict[str, Any]]
    returned: dict[str, float]
    "부름마다 돌아온 때."
    orders: list[str]
    reserved: float
    yields: list[int]
    "취소의 출구가 양보한 수. 부른 차례다."
    asked: list[float]
    "증권사의 목록을 물은 때."
    notices: list[tuple[float, str, str]]
    requests: Counter[str]
    "주문마다 나간 취소의 요청의 수."
    repeated: list[str]
    "확인을 기다리는데 정리가 다시 낸 취소. 회차가 다시 낸 것은 세지 않는다."

    def text(self) -> str:
        """견줄 글."""
        parts = [
            f"나간 때: {self.times}",
            *(f"어댑터: {c}" for c in self.calls),
            *(f"이벤트: {e}" for e in self.events),
            *(f"답: {r}" for r in self.replies),
            f"돌아온 때: {self.returned}",
            f"주문: {self.orders}",
            f"예약: {self.reserved}",
            f"양보: {self.yields}",
        ]
        return "\n".join(parts)


type Plan = list[tuple[float, str, int]]
"(때, 길, 봇의 번호)의 차례. 계좌와 전체의 정지는 봇의 번호를 보지 않는다."


class SentCell(_Cell):
    """주문들을 걸고 ``plan`` 대로 거두며 다 적는 한 칸."""

    def __init__(self, *args: Any, sure: bool, answer: str) -> None:
        super().__init__(*args)
        self.sure, self.answer = sure, answer
        self.kept: list[Any] = []
        n = len(self.orders)
        self.sent = Sent(
            [[] for _ in range(n)],
            [],
            [],
            [],
            [],
            {},
            [],
            0.0,
            [],
            [],
            [],
            Counter(),
            [],
        )

    def name(self, text: object) -> str:
        shown = str(text)
        for number, order_id in enumerate(self.ids):
            shown = shown.replace(order_id, f"주문{number}")
        return shown

    def _watch(self) -> None:
        super()._watch()
        desk, sent = self.desk, self.sent
        exchange, broker, gateway = desk.exchange, desk.broker, desk.gateway
        manager = desk.manager
        assert manager is not None
        post, cancel = exchange.post, broker.cancel_order

        def logged(url: str, headers: Any, json: Any, **more: Any) -> Any:
            sent.times[self.numbers.index(json["ORGN_ODNO"])].append(self.now())
            return post(url, headers, json, **more)

        async def ordered(order_id: str, **more: Any) -> bool:
            at = self.numbers.index(order_id)
            kept = {k: v for k, v in sorted(more.items())}
            sent.calls.append(f"{self.now()} 취소 {at} {kept}")
            answer = bool(await cancel(order_id, **more))
            if answer and not self.sure:
                raise CancelUnconfirmedError("주문 전송 완료", number=f"C{order_id}")
            return answer

        exchange.post = logged  # type: ignore[method-assign, assignment]
        broker.cancel_order = ordered
        if not self.sure and self.answer not in (DONE, LATER):
            taken = exchange._cancel

            def alive(body: Any) -> Any:
                made = taken(body)
                exchange.orders[body["ORGN_ODNO"]].open = True
                return made

            exchange._cancel = alive  # type: ignore[method-assign]
        broker.cancel_ends = self._list
        confirm: Any = gateway._confirm
        confirm._sleep = self.sleeps.sleep
        if not self.sure and self.answer != UNOPENED:
            broker.history_proofs = frozenset(base.HistoryProof)
        if hasattr(manager, "set_cancel_confirm"):
            manager.set_cancel_confirm(confirm)
        exit_ = manager._request_cancel

        async def counted(*args: Any, **more: Any) -> str:
            cuts, out = Cuts(), []

            async def run(_: object) -> None:
                out.append(await exit_(*args, **more))

            place = len(sent.yields)
            sent.yields.append(0)
            try:
                await cuts.wrap(run)(None)
            finally:
                sent.yields[place] = cuts.count
            return str(out[0])

        manager._request_cancel = counted  # type: ignore[method-assign]

        def early(event: Any) -> None:
            held = [x for line in confirm._lines.values() for x in line.waiting]
            if any(x.order.order_id == event.order_id for x in held):
                if event.reason != "test" and not event.retry:
                    sent.repeated.append(self.name(event.order_id))

        desk.bus.subscribe(OrderCancelEvent, early, priority=1000)
        for kind in (
            OrderCancelEvent,
            OrderCancelledEvent,
            OrderCancelFailedEvent,
            NotificationEvent,
            BotStoppedEvent,
        ):
            desk.bus.subscribe(kind, self._see, priority=-1000)

    def _see(self, event: Any) -> None:
        row = {
            f.name: getattr(event, f.name)
            for f in dataclasses.fields(event)
            if f.name not in ("event_id", "timestamp", "buttons", "category")
        }
        row = {k: v for k, v in row.items() if v not in ("", 0.0, False, "acc", "s1")}
        self.sent.events.append(f"{self.now()} {type(event).__name__} {self.name(row)}")
        if isinstance(event, NotificationEvent):
            told = (self.now(), event.title, self.name(event.message))
            self.sent.notices.append(told)
        if isinstance(event, OrderCancelEvent):
            self.sent.requests[self.name(event.order_id)] += 1

    async def _list(self, since: str) -> list[dict[str, Any]]:
        asked = self.sent.asked
        asked.append(self.now())
        if self.answer == TORN:
            raise IncompleteListError("끝까지 받지 못함", query="q", received=[])
        if self.answer == EMPTY:
            return []
        done = self.answer == DONE or (self.answer == LATER and len(asked) % 2 == 0)
        records = [await self.desk.tracker.get(o) for o in self.ids]
        return [
            {
                "order_id": r.broker_order_id,
                "symbol": r.symbol,
                "side": r.side,
                "quantity": r.ordered_qty,
                "filled_quantity": 0.0,
                "timestamp": r.submitted_date,
                "cancelled_by": {f"C{r.broker_order_id}"} if done else set(),
            }
            for r in records
            if r is not None
        ]

    async def _one(self, at: float, how: str, number: int) -> None:
        manager = self.desk.manager
        assert manager is not None
        await self._until(at)
        bot = self.bots[number]
        reply: Any = None
        try:
            if how == STOP:
                reply = await manager.stop_bot(bot.bot_id)
            elif how == DELETE:
                reply = await manager.delete_bot(bot.bot_id)
            elif how == SHUT:
                await manager.stop_all()
            elif how == STRATEGY:
                mine = zip(self.ids, self.orders, strict=True)
                await _cancel_all(bot, [i for i, o in mine if o[2] == number])
            else:
                await self._suspend_all(how)
        except Exception as error:
            reply = error
        key = f"{how} {number}"
        self.sent.returned[key] = self.now()
        if reply is None or isinstance(reply, Exception):
            self.sent.replies.append(
                f"{key}: {type(reply).__name__} {self.name(reply)}"
            )
            return
        payload = json.dumps(reply.payload(), ensure_ascii=False)
        self.sent.payloads.append(reply.payload())
        self.sent.replies.append(f"{key}: {payload} {reply.summary_lines()}")

    async def _suspend_all(self, how: str) -> None:
        self.desk.swept = self._noted  # type: ignore[method-assign]
        try:
            await (self.desk.suspend() if how == SUSPEND else self._kill())
        finally:
            del self.desk.swept

    async def _noted(self) -> None:
        """정지의 발행이 돌아온 때를 적고 계좌의 정리의 끝을 기다린다."""
        self.sent.returned["정지의 발행"] = self.now()
        await self._swept()

    async def play(self, plan: Plan, horizon: float) -> Sent:
        """계획을 돌리고 ``horizon`` 까지 본다."""
        real, asyncio.sleep = asyncio.sleep, self.sleeps.sleep  # type: ignore[assignment]
        kept = [owner._sleep for owner in self.timed]
        for owner in self.timed:
            owner._sleep = self.sleeps.sleep

        async def work() -> None:
            self.works.start()
            try:
                await asyncio.gather(*(self._one(*turn) for turn in plan))
                await self._until(horizon)
            finally:
                tasks = self.works.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        try:
            await self.sleeps.drive(work())
        finally:
            asyncio.sleep = real
            for owner, sleep in zip(self.timed, kept, strict=True):
                owner._sleep = sleep
        records = [await self.desk.tracker.get(o) for o in self.ids]
        self.sent.orders = [r.status for r in records if r is not None]
        money = self.desk.treasury
        self.sent.reserved = sum(
            sum(money.get_reservations(b.bot_id).values()) for b in self.bots
        )
        for script in self.scripts:
            for update in script.updates:
                self.sent.events.append(f"전략 {self.name(update)}")
        return self.sent


async def sent_cell(
    path: Path,
    plan: Plan,
    orders: list[Order],
    *,
    sure: bool,
    answer: str = DONE,
    horizon: float = 30.0,
    back: float = 0.0,
    arrange: Callable[[SentCell], None] | None = None,
) -> Sent:
    """새 DB에서 한 칸을 돌린다. ``arrange`` 는 돌리기 직전에 손댈 것이다."""
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            how = plan[0][1]
            if len(orders) > 95:
                await desk.treasury.allocate(BOT, 2_000_000.0)
            cell = SentCell(desk, manual, how, orders, sure=sure, answer=answer)
            await cell.arrange(None, back)
            assert len(cell.numbers) == len(orders), "주문이 다 걸리지 않았다"
            if arrange is not None:
                arrange(cell)
            return await cell.play(plan, horizon)
        finally:
            await within(desk.gateway.close())
            await within(desk.shut())


async def way(
    path: Path, how: str, orders: list[Order], *, sure: bool, answer: str = DONE
) -> Sent:
    """길 하나를 봇마다 한꺼번에 돌린다."""
    bots = range(1 if how in (SUSPEND, KILL) else 1 + max(b for *_, b in orders))
    if how == AGAIN:
        return await sent_cell(
            path,
            [(0.0, STOP, number) for number in bots],
            [(kind, REFUSED, bot) for kind, _, bot in orders],
            sure=sure,
            answer=answer,
            horizon=290.0,
            back=50.0,
        )
    plan = [(0.0, how, number) for number in bots]
    horizon = 60.0 if len(orders) > 10 else 30.0
    return await sent_cell(
        path, plan, orders, sure=sure, answer=answer, horizon=horizon
    )


def limits(size: int, bots: int = 1) -> list[Order]:
    """지정가 ``size`` 개. 봇들이 차례로 나눠 갖는다."""
    return [("L", OK, number % bots) for number in range(size)]


DOMESTIC: dict[str, list[Order]] = {
    **{f"지정가 {size}": limits(size) for size in SIZES},
    "섞임": [("L", OK, 0), ("S", OK, 0), ("L", REFUSED, 0), ("S", REFUSED, 0)],
    "거부 뒤 받음": [("L", REFUSED, 0), ("L", OK, 0)],
}


HALTED_AGAIN = (120.05, 121.0, 130.0, 180.05)
"이미 「남음」을 알린 봇에 계좌의 정지가 오는 때: 회차의 도중과 뒤."


async def domestic(path: Path) -> dict[str, str]:
    """성공이 곧 취소인 어댑터에서 길마다의 글."""
    found = {}
    for how in WAYS:
        for name, orders in DOMESTIC.items():
            file = path / f"{len(found)}.db"
            seen = await way(file, how, orders, sure=True)
            found[f"{how} / {name}"] = seen.text()
    for how, at in product((SUSPEND, KILL), HALTED_AGAIN):
        seen = await sent_cell(
            path / f"{len(found)}.db",
            [(0.0, STOP, 0), (at, how, 0)],
            [("L", REFUSED, 0)],
            sure=True,
            horizon=430.0,
            back=1000.0,
        )
        found[f"{how} / 다시 취소하던 봇 {at}"] = seen.text()
    return found


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        made = asyncio.run(domestic(Path(folder)))
    Path(sys.argv[1]).write_text(
        json.dumps(made, ensure_ascii=False, indent=0) + "\n", encoding="utf-8"
    )
