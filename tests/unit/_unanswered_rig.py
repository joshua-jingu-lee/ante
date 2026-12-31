"""접수 여부를 모르게 된 주문을 만들고 며칠을 보내는 틀 (#3945).

봇, 규칙, 자금, 게이트웨이, 추적기, 반영, 폴러, 국내 어댑터와 DB가 실제이고 HTTP와
시계만 가짜다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.eventbus.events import NotificationEvent
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    KST,
    NO,
    Desk,
    Exchange,
    Hands,
    _Answer,
    signal,
    within,
)
from tests.unit.test_kis_order_outcome_unknown import _status

DAY = 24 * 60 * 60.0
OTHER = "000660"
TITLE = "주문 접수 여부 미상"
GONE = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"
type Raw = dict[str, Any]


class LosingExchange(Exchange):
    """``losing`` 이면 새 주문을 받고 답을 잃는다. 물은 기간의 행만 준다.

    ``broken`` 의 날을 묻는 조회는 500으로 끝나고, ``cut`` 의 날은 이어지지 않는 쪽이다.
    """

    def __init__(self) -> None:
        super().__init__()
        self.losing = False
        self.asked: list[tuple[str, str]] = []
        self.broken: set[str] = set()
        self.cut: set[str] = set()
        self.hidden: set[str] = set()
        self.extra: list[Raw] = []

    def _place(self, body: Raw) -> Any:
        given = super()._place(body)
        return TimeoutError if self.losing else given

    def lines(self) -> list[Raw]:
        """감추지 않은 행."""
        own = [o.row for n, o in self.orders.items() if n not in self.hidden]
        return [*own, *self.extra]

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        assert url.endswith("inquire-daily-ccld"), url
        start, end = params["INQR_STRT_DT"], params["INQR_END_DT"]
        self.asked.append((start, end))
        if any(start <= day <= end for day in self.broken):
            return _Answer(self, _status(500, '{"rt_cd": "1"}'))
        rows = [r for r in self.lines() if start <= (r["ord_dt"] or start) <= end]
        body: Raw = {"rt_cd": "0", "output1": rows}
        made = _status(200, json.dumps(body))()
        if any(start <= day <= end for day in self.cut):
            made.headers = {"tr_cont": "F"}
        return _Answer(self, lambda: made)

    def row_of(self, number: str = "") -> Raw:
        return self.orders[number or list(self.orders)[-1]].row


async def _refuse(*_: str) -> bool:
    return False


@dataclass
class World:
    """칸 하나의 자리."""

    hands: Hands
    desk: Desk
    exchange: LosingExchange
    order_id: str = ""
    number: str = ""
    sent_on: str = ""
    told: list[NotificationEvent] = field(default_factory=list)
    seen: list[dict[str, Any]] = field(default_factory=list)
    asked: int = 0
    repeats: bool = False
    reclaims: bool = True
    """폴마다 회수를 돌린다. 앞의 소스로 뜬 표들은 회수 없이 떴으므로 돌리지 않는다."""
    revives: bool = True
    """거짓이면 정지의 표지에 없는 주문처럼, 모르는 주문을 되살리거나 붙이지 않는다."""

    def repeat(self) -> None:
        """모르는 주문과 같은 종목의 매수를 잇게 미복구 매수 가드를 끈다."""
        self.repeats = True
        self.desk.engine.set_unrecovered_buy_overlap(BOT, True)

    def keep_unrevived(self) -> None:
        self.revives = False
        self.desk.tracker._may_revive = _refuse

    def listen(self) -> None:
        if not self.revives:
            self.keep_unrevived()
        if self.repeats:
            self.repeat()
        self.desk.bus.subscribe(NotificationEvent, self.told.append, priority=0)

    async def reboot(self, *, bot: bool = True) -> None:
        """서버를 끄고 다시 띄운다. ``bot`` 이 거짓이면 지운 봇이라 서비스만 올린다."""
        if bot:
            self.desk = await self.hands.reboot(start=True)
        else:
            await self.desk.shut()
            self.desk = Desk(self.hands.path, self.exchange)
            await self.desk.open()
            self.hands.opened.append(self.desk)
        self.listen()

    async def poll(self) -> None:
        """폴 하나와 자금의 만료의 회수. 폴의 실패는 주기 폴처럼 삼킨다."""
        try:
            await self.desk.poll()
        except Exception:
            await within(self.desk.publisher.catch_up_once())
        if self.reclaims:
            await self.desk.treasury._release_expired_reservations()

    async def note(self, when: str) -> None:
        """그때의 돈과 보유와 기록과, 앞의 기록 뒤의 알림과 조회."""
        db = self.desk.db
        rows = await db.fetch_all("SELECT order_id, absent_at FROM order_submissions")
        trades = await db.fetch_all(
            "SELECT order_id, quantity, price, status FROM trades ORDER BY rowid"
        )
        tracked = await db.fetch_all(
            "SELECT order_id, status, recorded_filled_qty FROM order_tracker"
            " ORDER BY rowid"
        )
        budget = self.desk.treasury.get_budget(BOT)
        held = await db.fetch_all(
            "SELECT symbol, quantity, avg_entry_price FROM positions ORDER BY symbol"
        )
        names = {self.order_id: "그 주문"}
        found = {
            "when": when,
            "reserved": sorted(self.desk.treasury.get_reservations(BOT).values()),
            "budget": budget
            and [round(budget.available, 6), round(budget.spent, 6), budget.reserved],
            "positions": [[*row.values()] for row in held],
            "trades": [
                [names.get(t["order_id"], ""), t["quantity"], t["price"], t["status"]]
                for t in trades
            ],
            "tracked": [
                [names.get(t["order_id"], ""), t["status"], t["recorded_filled_qty"]]
                for t in tracked
            ],
            "sent": [
                [body.get(k, "") for k in ("PDNO", "ORGN_ODNO", "RVSE_CNCL_DVSN_CD")]
                for _, body in self.exchange.sent
            ],
            "updates": self.desk.script.statuses(),
            "doubts": sorted({d.kind.name for d in self.desk.tracker.doubts(ACCOUNT)}),
            "record": ["모름" if r["absent_at"] is None else "끝남" for r in rows],
            "notices": [f"{n.level}: {n.title}" for n in self.told],
            "asked": [list(a) for a in self.exchange.asked[self.asked :]],
        }
        self.told.clear()
        self.exchange.sent.clear()
        self.desk.script.updates.clear()
        self.asked = len(self.exchange.asked)
        self.seen.append(found)


ORDERS = {
    "지정가 매수": ("limit", "buy"),
    "지정가 매도": ("limit", "sell"),
    "시장가 매수": ("market", "buy"),
}
WORLDS = {"접수되지 않음": None, "체결 0": 0.0, "부분 체결": 4.0, "전량 체결": 10.0}
"증권사에 있는 그 주문의 체결의 양. 없으면 닿지 않았다."


async def lose(at: World, kind: str, side: str, filled: float | None) -> None:
    """주문 하나를 내고 답을 잃는다."""
    at.sent_on = clock.now(KST).strftime("%Y%m%d")
    if filled is None:
        at.exchange.refusals = [TimeoutError] * 8
    at.exchange.losing = True
    [at.order_id] = await at.desk.give(signal(kind, side))
    at.exchange.losing = False
    at.exchange.refusals.clear()
    if filled is not None:
        at.number = list(at.exchange.orders)[-1]
        if filled:
            at.exchange.fill(filled, 995.0)


async def undropped(at: World) -> None:
    """분명한 거부인데 행의 지움이 실패한다."""
    db: Any = at.desk.db
    real = db.execute

    async def failing(sql: str, params: Any = ()) -> Any:
        if "DELETE FROM order_submissions" in sql:
            raise OSError("disk I/O error")
        return await real(sql, params)

    at.sent_on = clock.now(KST).strftime("%Y%m%d")
    at.exchange.refusals = [NO]
    db.execute = failing
    try:
        [at.order_id] = await at.desk.give(signal("limit"))
    finally:
        db.execute = real
    await at.reboot()


class KilledError(BaseException):
    """그 자리에서 서버가 죽음."""


def kill(at: World, where: str, title: str = "") -> list[str]:
    """그 자리에 처음 닿으면 죽는다. 자리는 알림이나 문장의 앞과 뒤다.

    ``notice`` 는 제목에 ``title`` 이 든 알림이고, ``end`` 와 ``drop`` 은 제출 기록의
    끝을 적는 문장과 지우는 문장, ``close`` 는 그 저장의 커밋이다. 닿은 자리를 준다.
    """
    side, what = where.split(" ")
    died: list[str] = []

    def die() -> None:
        if not died:
            died.append(where)
            raise KilledError(where)

    def noticed(event: NotificationEvent) -> None:
        if title in event.title:
            die()

    db: Any = at.desk.db
    real = db.execute
    word = {"end": "SET absent_at", "drop": "DELETE FROM order_submissions"}.get(what)

    async def execute(sql: str, params: Any = ()) -> Any:
        hit = word is not None and word in sql
        if hit and side == "앞":
            die()
        done = await real(sql, params)
        if hit:
            die()
        return done

    db.execute = execute
    if what == "close":
        store: Any = at.desk.tracker.submissions
        close = store.end

        async def closed(*given: Any) -> Any:
            await close(*given)
            die()

        store.end = closed
    if what == "notice":
        priority = 100 if side == "앞" else -1
        at.desk.bus.subscribe(NotificationEvent, noticed, priority=priority)
    return died


@asynccontextmanager
async def world(path: Path, manual: Any) -> AsyncIterator[World]:
    """칸 하나의 새 DB와 증권사. 시계는 함께 쓴다."""
    own = Hands(path)
    own.clock = manual
    own.exchange = LosingExchange()
    try:
        made = World(own, await own.boot(), own.exchange)
        made.listen()
        yield made
    finally:
        for desk in reversed(own.opened):
            if desk.db._writer is not None:
                await within(desk.shut())


async def gone(at: World) -> None:
    """체결을 본 매수의 행은 예약과 함께 남고, 봇을 정지한 뒤의 폴이 지운다."""
    await at.desk.stop()
    await at.poll()
    assert at.desk.tracker.submissions.left(ACCOUNT) == []
