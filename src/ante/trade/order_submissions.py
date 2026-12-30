"""보내기 전에 적는 새 주문의 제출. 행이 있으면 나갔을 수 있고 끝을 모른다.

정본: ``docs/specs/broker-adapter/18-fill-recovery.md`` 4.5절."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import astuple, dataclass, replace
from typing import TYPE_CHECKING, Any

from ante.core.fill_report import Stage
from ante.core.notice_interval import NoticeInterval

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)

RECORD_LIMIT = 2.0
"보내기 앞에서 적기를 기다리는 기한(초)."

ORDER_SUBMISSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS order_submissions (
    order_id        TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL,
    bot_id          TEXT NOT NULL,
    strategy_id     TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    side            TEXT NOT NULL,
    order_type      TEXT NOT NULL,
    quantity        REAL NOT NULL,
    price           REAL,
    stop_price      REAL,
    exchange        TEXT,
    submitted_at    TEXT NOT NULL,
    submitted_date  TEXT NOT NULL,
    broker_order_id TEXT,
    absent_at       TEXT
);
"""

_SAVE = """INSERT INTO order_submissions
           (order_id, account_id, bot_id, strategy_id, symbol, side, order_type,
            quantity, price, stop_price, exchange, submitted_at, submitted_date,
            broker_order_id, absent_at)
    SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15
     WHERE NOT EXISTS (SELECT 1 FROM order_tracker WHERE order_id = ?1)
        ON CONFLICT(order_id) DO UPDATE
       SET broker_order_id = COALESCE(excluded.broker_order_id, broker_order_id)"""
"행을 적는 하나뿐인 문장. 추적 기록이 있는 주문은 적지 않는다."


async def untracked_reservations(
    db: Database, account_id: str
) -> dict[str, list[dict[str, Any]]]:
    """그 계좌의 추적 기록이 없는 예약. 봇마다 낸 차례다. DB만 읽는다.

    제출 기록을 추적 기록보다 먼저 읽어, 그 사이에 추적된 주문을 싣지 않는다. 서버가
    아직 만들지 않은 표는 빈 것으로 본다.
    """
    rows = await db.fetch_all(
        """SELECT bot_id, order_id, remaining FROM treasury_reservations
            WHERE account_id = ? ORDER BY order_id""",
        (account_id,),
    )
    if not rows:
        return {}
    tables = await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'table'")
    made, orders = (
        {t["name"] for t in tables},
        json.dumps([r["order_id"] for r in rows]),
    )
    sent = tracked = []
    if "order_submissions" in made:
        sent = await db.fetch_all(
            """SELECT order_id, symbol, submitted_at, absent_at FROM order_submissions
                WHERE order_id IN (SELECT value FROM json_each(?))""",
            (orders,),
        )
    if "order_tracker" in made:
        tracked = await db.fetch_all(
            """SELECT order_id FROM order_tracker
                WHERE order_id IN (SELECT value FROM json_each(?))""",
            (orders,),
        )
    of, known = {s["order_id"]: s for s in sent}, {t["order_id"] for t in tracked}
    found: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if (order_id := row["order_id"]) not in known:
            record = of.get(order_id)
            state = "ended" if record and record["absent_at"] else "unanswered"
            line = {
                "order_id": order_id,
                "symbol": record and record["symbol"],
                "amount": row["remaining"],
                "submitted_at": record and record["submitted_at"],
                "state": state if record else "unrecorded",
            }
            found.setdefault(row["bot_id"], []).append(line)
    for lines in found.values():
        lines.sort(key=lambda line: line["submitted_at"] or "")
    return found


@dataclass(frozen=True, slots=True)
class Submission:
    """제출 하나. 값은 증권사로 보낸 그대로다."""

    order_id: str
    account_id: str
    bot_id: str
    strategy_id: str
    symbol: str
    side: str
    order_type: str
    quantity: float
    price: float | None
    stop_price: float | None
    exchange: str
    submitted_at: str
    submitted_date: str
    broker_order_id: str | None = None
    absent_at: str | None = None


@dataclass(eq=False, slots=True)
class _Sending:
    """제출의 쓰기. ``over`` 면 보내기를 마쳤고 행을 지우거나 채우는 일만 남았다."""

    submission: Submission
    write: asyncio.Task[bool]
    over: bool = False

    @property
    def written(self) -> bool:
        """적기가 커밋까지 끝났는가."""
        write = self.write
        return write.done() and not write.cancelled() and write.result()


class OrderSubmissions:
    """제출 기록의 저장소. 이 표의 SQL은 이 파일에만 있다.

    보내는 중인 주문은 메모리로 가른다. 보내기를 마치고 남은 주문은 거울(``_left``)에
    있다. 끝과 지움은 커밋의 뒤에만 옮기고, 새 주문은 저장의 앞에 둔다. ``notices``
    는 마지막으로 알린 때다.
    """

    def __init__(
        self, db: Database, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    ) -> None:
        self._db = db
        self._sleep = sleep
        self._sending: dict[str, _Sending] = {}
        self._left: dict[str, Submission] = {}
        self._apart: dict[tuple[str, str], Collection[str]] = {}
        self.notices = NoticeInterval()

    async def initialize(self) -> None:
        """표를 만들고 남은 행을 메모리로 읽는다."""
        await self._db.execute_script(ORDER_SUBMISSIONS_SCHEMA)
        rows = await self._db.fetch_all("SELECT * FROM order_submissions")
        self._left = {row["order_id"]: Submission(**row) for row in rows}

    async def record(self, submission: Submission) -> bool:
        """적고 커밋했으면 참이다. 기한을 넘긴 쓰기는 끊지 않고 거짓을 준다.

        돌아온 뒤에도, 취소된 뒤에도 ``close`` 를 불러 끝내야 한다.
        """
        order_id = submission.order_id
        saving = self._tried("제출을 적지 못함", self._save(submission), [order_id])
        write = asyncio.create_task(saving)
        self._sending[order_id] = sending = _Sending(submission, write)
        limit = asyncio.ensure_future(self._sleep(RECORD_LIMIT))
        try:
            await asyncio.wait({write, limit}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            limit.cancel()
        if not write.done():
            logger.error("제출의 적기가 기한을 넘김: order=%s", order_id)
        return sending.written

    async def _save(self, submission: Submission) -> None:
        """행을 적는다. 이미 있으면 번호만 채운다."""
        await self._db.execute(_SAVE, astuple(submission))

    async def _landed(self, order_id: str) -> None:
        """그 주문의 끝나지 않은 적기를 기다린다. 없으면 기다리지 않는다."""
        sending = self._sending.get(order_id)
        if sending is not None and not sending.write.done():
            await asyncio.wait({sending.write})

    async def settle(self, order_id: str, number: str | None) -> None:
        """**추적기의 트랜잭션 안에서만** 행을 지우거나, 받은 번호를 채워 남긴다."""
        if number is None:
            await self._db.execute(
                "DELETE FROM order_submissions WHERE order_id = ?", (order_id,)
            )
        else:
            await self._db.execute(
                "UPDATE order_submissions SET broker_order_id = ? WHERE order_id = ?",
                (number, order_id),
            )

    def tracked(self, order_id: str) -> None:
        """**post-commit 전용** 추적 기록이 생긴 주문을 메모리에서 뺀다."""
        self._sending.pop(order_id, None)
        self._left.pop(order_id, None)

    def finish(self, order_id: str, *, alive: bool, number: str | None) -> None:
        """보내기를 마쳤다. 살아 있을 수 있으면 모름으로 옮긴다. 한 번만 한다."""
        sending = self._sending.get(order_id)
        if sending is None or sending.over:
            return
        sending.over = True
        if alive:
            self._left[order_id] = replace(sending.submission, broker_order_id=number)

    async def close(self, order_id: str, *, alive: bool, number: str | None) -> None:
        """보내기를 마친 제출을 끝낸다. 추적 기록이 생긴 주문이면 할 일이 없다.

        증권사에 있을 수 있으면(``alive``) 행을 남기고 받은 번호를 채우며, 적지 못한
        것은 한 번 더 적는다. 아니면 지운다. 지우지 못한 행은 다음 끝에서 다시 지운다.
        """
        self.finish(order_id, alive=alive, number=number)
        if order_id in self._left and order_id in self._sending:
            await self._keep(self._sending[order_id], self._left[order_id])
        await self._sweep()

    async def _keep(self, sending: _Sending, left: Submission) -> None:
        """행을 남긴다. 더 적을 것이 있을 때만 저장한다."""
        order_id = left.order_id
        await self._landed(order_id)
        if left.broker_order_id is not None or not sending.written:
            await self._tried(
                "증권사에 있을 수 있는 주문을 적지 못함", self._save(left), [order_id]
            )
        self._sending.pop(order_id, None)

    def told(self, order_id: str) -> None:
        """끝을 모르게 된 그 주문을 방금 알렸다. 폴의 알림의 간격을 여기부터 센다."""
        with self.notices.claim((order_id,)):
            pass

    async def _sweep(self) -> None:
        """끝난 주문의 행을 지운다. 실패하면 메모리에 남긴다."""
        over = [i for i, s in self._sending.items() if s.over and i not in self._left]
        if not over:
            return
        for order_id in over:
            await self._landed(order_id)
        dropping = self._db.execute(
            """DELETE FROM order_submissions
                WHERE order_id IN (SELECT value FROM json_each(?))""",
            (json.dumps(over),),
        )
        if await self._tried("끝난 제출의 행을 지우지 못함", dropping, over):
            for order_id in over:
                self._sending.pop(order_id, None)

    @staticmethod
    async def _tried(what: str, saving: Awaitable[None], orders: list[str]) -> bool:
        """저장하고 참을 준다. 실패하면 오류 로그를 남기고 거짓이다."""
        try:
            await saving
        except Exception:
            logger.exception("%s: orders=%s", what, orders)
            return False
        return True

    async def end(
        self, ended: Collection[str], at: str, dropped: Collection[str] = ()
    ) -> None:
        """찾지 못해 끝냈다고 적고, ``dropped`` 의 행은 지운다. 커밋 하나다."""
        if not ended and not dropped:
            return
        async with self._db.transaction():
            await self._db.execute(
                """UPDATE order_submissions SET absent_at = ?
                    WHERE absent_at IS NULL
                      AND order_id IN (SELECT value FROM json_each(?))""",
                (at, json.dumps([*ended])),
            )
            await self._db.execute(
                """DELETE FROM order_submissions
                    WHERE order_id IN (SELECT value FROM json_each(?))""",
                (json.dumps([*dropped]),),
            )
        for order_id in self._left.keys() & set(ended):
            old = self._left[order_id]
            self._left[order_id] = replace(old, absent_at=old.absent_at or at)
        for order_id in dropped:
            self._left.pop(order_id, None)

    def left(self, account_id: str) -> list[Submission]:
        """그 계좌의 보내기를 마치고 남은 주문. 보낸 차례다. 끝낸 것도 든다."""
        found = [s for s in self._left.values() if s.account_id == account_id]
        return sorted(found, key=lambda s: (s.submitted_at, s.order_id))

    def unknown(self, account_id: str) -> list[Submission]:
        """그 계좌의 접수 여부를 모르는 주문. ``absent_at`` 이 있는 것은 뺀다."""
        return [s for s in self.left(account_id) if s.absent_at is None]

    def sending(self, account_id: str) -> list[Submission]:
        """그 계좌의 보내는 중인 주문. 끝나고 지움만 남은 것은 뺀다."""
        found = [s.submission for s in self._sending.values() if not s.over]
        return [s for s in found if s.account_id == account_id]

    def unanswered(
        self, account_id: str, stages: Collection[Stage]
    ) -> list[Submission]:
        """그 계좌의 그 때들의 주문. 장부에 빠진 체결이 있을 수 있는지를 모두 이것으로
        묻는다(대사, 매수의 관문, 미복구 매수 가드, 메우기, 자금, 봇의 정지)."""
        found = self.sending(account_id) if Stage.SENDING in stages else []
        return found + (self.unknown(account_id) if Stage.UNKNOWN in stages else [])

    async def reserved(self, orders: Collection[str]) -> set[str]:
        """그 주문 가운데 예약이 남은 것."""
        rows = await self._db.fetch_all(
            "SELECT value FROM treasury_reservations,json_each(?) WHERE order_id=value",
            (json.dumps([*orders]),),
        )
        return {row["value"] for row in rows}

    def saw_nameless_apart(
        self, account_id: str, day: str, symbols: Collection[str], *, whole: bool
    ) -> None:
        """따로 물은 그 날의 번호 없는 체결의 종목. 끊긴 목록이면 앞의 것에 더한다."""
        before = () if whole else self._apart.get((account_id, day), ())
        self._apart[account_id, day] = {*before, *symbols}

    def nameless(self, account_id: str) -> set[str]:
        """모르는 주문이 남은 날들의 번호 없는 체결의 종목."""
        days = {(account_id, s.submitted_date) for s in self.unknown(account_id)}
        return {name for day in days for name in self._apart.get(day, ())}
