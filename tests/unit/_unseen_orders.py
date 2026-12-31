"""체결 내역에 보이지 않는 주문을 실제 폴과 추적기에 태운 표 (#3966, 스펙 18 5.4절).

증권사의 장부 하나를 폴마다 정한 꼴로 답한다. 해외의 칸은 실제 어댑터의 요청과 해석과
접기를 지나고, 국내와 ``mock`` 과 ``test`` 는 그 타입의 어댑터가 장부를 이력의 꼴로
준다. 추적기, 반영, 폴러, 알림, DB가 실제다. 고치기 전의 소스에서도 돈다.

``fixtures/unseen_orders_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를 두고
``PYTHONPATH=src:. python -m tests.unit._unseen_orders <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any

from ante.broker import base
from ante.broker.exceptions import APIError, IncompleteListError
from ante.broker.kis_overseas import _history_record, _order_rows
from ante.broker.mock import MockBrokerAdapter
from ante.broker.test import TestBrokerAdapter
from ante.core import clock
from ante.core.database import Database
from ante.core.fill_report import UnfitFill
from ante.core.time import business_date
from ante.eventbus.events import NotificationEvent, OrderApprovedEvent
from ante.trade.performance import PerformanceTracker
from ante.trade.service import TradeService
from ante.treasury.treasury import TREASURY_SCHEMA
from tests.conftest import ManualClock
from tests.unit._kis_wire import Wire, adapter
from tests.unit._stop_limit_bench import BOT
from tests.unit.kis_overseas_orders import ACCT, TODAY, Orders, fill_row
from tests.unit.kis_overseas_replies import NEW_YORK
from tests.unit.kis_overseas_wire import Reply
from tests.unit.test_kis_overseas_orders_poll import Desk

BEFORE = Path(__file__).parent.parent / "fixtures" / "unseen_orders_before.json"
DAY = 24 * 60 * 60.0
KST = timedelta(hours=9)
NOON = datetime(2026, 12, 28, 17, 0, tzinfo=UTC)
"뉴욕의 12월 28일 낮 12시. 한국은 29일이다."
YESTERDAY, NEXT = "20261227", "20261229"

US, PROVED, PAPER = "해외", "해외, 근거를 채움", "해외 모의"
LISTED = (US, PROVED, PAPER)
PLAIN = ("국내", "mock", "test")
WHOLE, CUT, FAILED, OTHERS = "온전", "끊김", "실패", "남의 맞지 않는 주문"
"폴 하나의 답의 꼴."
STRANGER = "0000000990"
FILED = "_filed"
"행을 거르는 날짜의 칸. 없으면 ``ord_dt`` 로 거른다. 답에는 싣지 않는다."
type Raw = dict[str, Any]


class Book(Orders):
    """장부를 ``mode`` 의 꼴로 답한다. ``hidden`` 의 번호의 행은 빠진다."""

    def __init__(self, *, is_paper: bool = False) -> None:
        super().__init__(is_paper=is_paper)
        self.rows: list[Raw] = []
        self.hidden: set[str] = set()
        self.broken: set[str] = set()
        self.mode = WHOLE

    def seen(self, start: str, end: str) -> list[Raw]:
        """그 기간의 행. 맞지 않는 주문은 체결이 주문보다 많다."""
        found = [
            {**row, "ft_ccld_qty": "99"} if row["odno"] in self.broken else row
            for row in self.rows
            if row["odno"] not in self.hidden
            and start <= row.get(FILED, row["ord_dt"]) <= end
        ]
        found = [{k: v for k, v in row.items() if k != FILED} for row in found]
        if self.mode == OTHERS:
            found.append(fill_row(STRANGER, 10, 4, ovrs_excg_cd="SEHK", ord_dt=end))
        return found

    def _answer(self, name: str) -> Any:
        def reply(params: dict[str, str]) -> Reply:
            self.asked.append((name, dict(params)))
            if self.mode == FAILED:
                return Reply(error=TimeoutError())
            rows = self.seen(params["ORD_STRT_DT"], params["ORD_END_DT"])
            mark = "F" if self.mode == CUT else "D"
            return Reply.of({"rt_cd": "0", "output": rows}, tr_cont=mark)

        return reply

    async def history(
        self, from_date: str | None = None, to_date: str | None = None
    ) -> list[Raw]:
        """해외가 아닌 타입의 이력. 맞지 않는 주문이라는 답이 없어 끊긴 목록과 같다."""
        start, end = str(from_date), str(to_date)
        self.asked.append(("history", {"ORD_STRT_DT": start, "ORD_END_DT": end}))
        if self.mode == FAILED:
            raise APIError("fake")
        found = [_history_record(row) for row in _order_rows(self.seen(start, end))]
        if self.mode != WHOLE:
            raise IncompleteListError("fake", query="fake", received=found)
        return found


def street(kind: str) -> tuple[Book, Any]:
    """장부와 그 타입의 어댑터."""
    book = Book(is_paper=kind == PAPER)
    if kind in LISTED:
        made: Any = book.adapter
        if kind == PROVED and hasattr(base, "HistoryProof"):
            made.history_proofs = frozenset(base.HistoryProof)
        return book, made
    if kind in ("국내", HOME_PAPER):
        made = adapter(Wire({}), is_paper=kind == HOME_PAPER)
    else:
        made = (MockBrokerAdapter if kind == "mock" else TestBrokerAdapter)({})
    made.get_order_history = book.history
    return book, made


class Till(Desk):
    """뉴욕의 하루를 쓰는 계좌 하나. ``reboot`` 는 메모리만 버린다."""

    def __init__(self, db: Database, hand: ManualClock, kind: str) -> None:
        super().__init__(db, hand)
        self.kind = kind
        self.orders, self.broker = street(kind)
        self.broker.bind_account(ACCT, self.bus)
        self.scheduler = self.new_scheduler()

    async def reboot(self) -> None:
        book, alerts = self.orders, self.alerts
        Desk.__init__(self, self.db, self.clock)
        self.orders, self.alerts = book, alerts
        self.bus.subscribe(NotificationEvent, alerts.append)
        self.broker = book.adapter
        if self.kind not in LISTED:
            self.broker = street(self.kind)[1]
            self.broker.get_order_history = book.history
        self.broker.bind_account(ACCT, self.bus)
        self.scheduler = self.new_scheduler()
        await self.ready()

    async def ready(self) -> Till:
        """모르는 주문의 끝이 예약을 물으므로 그 표도 만든다."""
        await self.db.execute_script(TREASURY_SCHEMA)
        await super().ready()
        return self

    async def go(self, after: float = 60.0) -> None:
        """시계를 옮기고 폴 하나. 실패는 주기 폴처럼 삼킨다."""
        self.clock.advance(after)
        if self.kind in LISTED:
            self.broker.token_expires_at = clock.now(UTC).replace(year=2100)
        try:
            await self.scheduler._poll_and_apply()
        except (APIError, TimeoutError):
            pass

    async def follow(self) -> None:
        """다음 날의 새 주문 하나. 내역에 보이고 체결이 없다."""
        await self.limit(number(800), NEXT)
        self.orders.rows.append(fill_row(number(800), 10, 0, ord_dt=NEXT))

    async def lose(self, name: str, quantity: float) -> None:
        """번호를 받지 못해 접수 여부를 모르는 지정가 매수."""
        await self.tracker.record_submission(
            OrderApprovedEvent(
                account_id=ACCT,
                order_id=name,
                bot_id=BOT,
                strategy_id="st1",
                symbol="AAPL",
                side="buy",
                quantity=quantity,
                price=101.0,
                order_type="limit",
                exchange="US",
            )
        )
        store = self.tracker.submissions
        await store.close(name, alive=True, number=None)
        store.finish(name, alive=True, number=None, told=True)

    async def unknown(self) -> str:
        """모르는 주문마다의 글자. ``?`` 모름, ``.`` 끝났으나 남음. 지운 것은 없다."""
        rows = await self.db.fetch_all(
            "SELECT order_id, absent_at FROM order_submissions ORDER BY order_id"
        )
        return " ".join(
            f"{row['order_id']}{'?' if row['absent_at'] is None else '.'}"
            for row in rows
        )

    async def letters(self) -> str:
        """주문마다 상태의 글자. 보류된 것은 대문자다.

        ``o`` 열림, ``p`` 부분 체결, ``f`` 전량, ``e`` 만료, ``x`` 체결을 적은 만료."""
        rows = await self.db.fetch_all(
            "SELECT order_id, status, recorded_filled_qty AS done FROM order_tracker"
            " ORDER BY order_id"
        )
        held = {h.record.order_id for h in self.tracker.held_fills(ACCT)}
        found = ""
        for row in rows:
            letter = str(row["status"])[0]
            letter = "x" if letter == "e" and row["done"] else letter
            found += letter.upper() if row["order_id"] in held else letter
        return found


@asynccontextmanager
async def counter(path: Path, kind: str, at: datetime = NOON) -> AsyncIterator[Till]:
    hand = ManualClock(at)
    db = Database(str(path))
    with clock.use_clock(hand):
        await db.connect()
        try:
            made = Till(db, hand, kind)
            await made.ready()
            yield made
        finally:
            await db.close()


# ── 보이지 않음 (V1) ────────────────────────────────────────────────────────

POLLS = 5
SCRIPTS = ["".join(cell) for cell in product("v.", repeat=POLLS)]
"폴마다 그 번호의 행이 보이는가(``v``)와 없는가(``.``)."
TROUBLES = [(WHOLE, 0)] + [
    (mode, at) for mode in (CUT, FAILED, OTHERS) for at in range(POLLS)
]
"폴 하나가 온전하지 않은 자리."
AGES = {"오늘의 주문": TODAY, "지난 날의 주문": YESTERDAY}
FEW = [(WHOLE, 0), (CUT, 1), (FAILED, 1), (OTHERS, 1)]
"해외의 실전 밖의 타입이 보는 자리. 폴러의 길이 같아 적게 본다."
CELLS = [
    f"{kind} / {age} / {mode} {at}"
    for kind, age in product((*LISTED, *PLAIN), AGES)
    for mode, at in (TROUBLES if kind == US else FEW)
]


def number(at: int) -> str:
    return f"{at + 101:010d}"


async def unseen(folder: Path, cell: str) -> dict[str, Any]:
    """글마다 주문 하나를 함께 두고 폴 다섯과 하루의 뒤와 재기동과 보임까지 돈다."""
    kind, age, trouble = cell.split(" / ")
    mode, _, bad = trouble.rpartition(" ")
    day = AGES[age]
    async with counter(folder / "cell.db", kind) as desk:
        book = desk.orders
        for at, _ in enumerate(SCRIPTS):
            await desk.limit(number(at), day)
            book.rows.append(fill_row(number(at), 10, 4, ord_dt=day))
        seen: dict[str, Any] = {"letters": [], "asked": []}

        async def look(after: float = 60.0) -> None:
            await desk.go(after)
            seen["letters"].append(await desk.letters())

        for poll in range(POLLS):
            book.mode = mode if poll == int(bad) else WHOLE
            book.hidden = {
                number(at) for at, one in enumerate(SCRIPTS) if one[poll] == "."
            }
            await look()
        book.mode = WHOLE
        await look(DAY)
        await desk.reboot()
        await look()
        book.hidden = set()
        for _ in range(3):
            await look()
        seen["asked"] = [
            f"{given['ORD_STRT_DT']}-{given['ORD_END_DT']}" for _, given in book.asked
        ]
        seen["told"] = dict(Counter(n.title for n in desk.alerts))
        rows = await desk.db.fetch_all("SELECT order_id FROM trades")
        seen["bought"] = dict(Counter(Counter(r["order_id"] for r in rows).values()))
        return json.loads(json.dumps(seen))  # type: ignore[no-any-return]


async def table(folder: Path, cells: Iterable[str]) -> dict[str, Any]:
    found = {}
    for at, cell in enumerate(cells):
        room = folder / f"{at}"
        room.mkdir()
        found[cell] = await unseen(room, cell)
    return found


LAGS = range(8)
"행이 늦게 보이는 폴의 수. 마지막 것은 끝내 보이지 않는다."


async def lagged(folder: Path, mode: str, bad: int) -> list[int | None]:
    """늦음마다 주문 하나를 두고, 처음 보류된 폴의 차례(없으면 없다)를 준다."""
    async with counter(folder / "lag.db", US) as desk:
        for lag in LAGS:
            await desk.limit(number(lag))
            desk.orders.rows.append(fill_row(number(lag), 10, 4))
        first: list[int | None] = [None] * len(LAGS)
        for poll in range(len(LAGS) - 1):
            desk.orders.mode = mode if poll == bad else WHOLE
            desk.orders.hidden = {number(lag) for lag in LAGS if lag > poll}
            await desk.go()
            for lag, letter in enumerate(await desk.letters()):
                if letter.isupper() and first[lag] is None:
                    first[lag] = poll + 1
        return first


# ── 다른 까닭의 보류와 겹침 ─────────────────────────────────────────────────

REASONS = {
    "온전한 체결 내역에 값이 같은 행이 없다": False,
    "번호의 날짜와 다른 날의 행이다": False,
    "날짜를 모른다": False,
    "종목이 주문과 다르다": True,
}
"먼저 걸린 보류의 까닭과, 체결이 있다고 본 것인가."
OURS, FILLED, LATE = "우리 행, 체결 0", "우리 행, 체결 4", "뒤의 날의 우리 행"
ROWS: dict[str, list[tuple[int, int, int, str]]] = {
    "행이 없음": [],
    OURS: [(0, 10, 0, "AAPL")],
    FILLED: [(0, 10, 4, "AAPL")],
    "종목이 다른 행, 체결 0": [(0, 10, 0, "MSFT")],
    "수량이 많은 행, 체결 0": [(0, 12, 0, "AAPL")],
    "수량이 적은 행, 체결 0": [(0, 7, 0, "AAPL")],
    "종목이 다른 행, 체결 4": [(0, 10, 4, "MSFT")],
    LATE: [(1, 10, 4, "AAPL")],
    "뒤의 날의 우리 행과 종목이 다른 행": [(1, 10, 4, "AAPL"), (0, 10, 0, "MSFT")],
    "뒤의 날의 우리 행과 수량이 많은 행": [(1, 10, 4, "AAPL"), (0, 12, 0, "AAPL")],
}
"그 번호의 행마다 (주문의 날의 며칠 뒤, 주문 수량, 체결, 종목)."
HOLDS = [*product(REASONS, ROWS)]
HOLD_CELLS = [
    f"겹침 / {kind} / {age} / {mode}"
    for kind, age, mode in product((US, "국내"), AGES, (WHOLE, OTHERS))
]


async def overlapped(folder: Path, cell: str) -> list[str]:
    """먼저 보류된 주문을 까닭과 행마다 하나씩 두고 폴 셋을 돈다. 오늘의 새 주문이
    따로 있어 본 조회는 보류된 지난 날을 묻지 않는다."""
    _, kind, age, mode = cell.split(" / ")
    async with counter(folder / "cell.db", kind) as desk:
        desk.orders.mode = mode
        start = datetime.strptime(AGES[age], "%Y%m%d")
        for at, (reason, rows) in enumerate(HOLDS):
            order_id = await desk.limit(number(at), AGES[age])
            for later, quantity, filled, name in ROWS[rows]:
                day = (start + timedelta(days=later)).strftime("%Y%m%d")
                desk.orders.rows.append(
                    fill_row(number(at), quantity, filled, ord_dt=day, pdno=name)
                )
            record = await desk.tracker.get(order_id)
            assert record is not None
            unfit = UnfitFill(number(at), AGES[age], reason, REASONS[reason])
            desk.tracker.hold_fill(record, unfit)
        await desk.limit(number(800))
        desk.orders.rows.append(fill_row(number(800), 10, 0))
        seen = []
        for _ in range(3):
            await desk.go()
            seen.append((await desk.letters())[: len(HOLDS)])
        return seen


async def hold_table(folder: Path, cells: Iterable[str]) -> dict[str, Any]:
    found = {}
    for at, cell in enumerate(cells):
        room = folder / f"h{at}"
        room.mkdir()
        found[cell] = await overlapped(room, cell)
    return found


# ── 모의투자의 잔고의 메우기 ───────────────────────────────────────────────

HOME_PAPER = "국내 모의"
BACKFILLED = "잔고"
LEFT, BOUGHT = "그 주문만", "같은 종목의 새 매수와"
OUTSIDE = "앱에서 산 같은 수량"
ENDED = "취소로 끝난 새 매수의 체결"
LATE_ROW = "내역에 늦게 보이는 체결"
LUCK = "무작위"
BACKFILLS = [
    f"{BACKFILLED} / {kind} / {story} / {first} / {later}"
    for kind in (PAPER, HOME_PAPER)
    for story, firsts, laters in (
        (LEFT, (1, 3, 5), (0, 1, 2)),
        (BOUGHT, (1, 3, 5), (0, 1, 2)),
        (OUTSIDE, (4,), (0, 1, 2, 5)),
        (ENDED, (1, 3, 5), (0, 1, 2, 3)),
        (LATE_ROW, (0,), (0, 1, 2, 3, 4, 9)),
        (LUCK, range(12), (0,)),
    )
    for first, later in product(firsts, laters)
]
"""이야기마다의 두 수. 앞은 하루가 바뀌기 앞의 폴의 수이고 무작위면 씨앗이다. 뒤는
체결이 잔고에(뒤의 둘은 내역에) 보이기까지의 폴이나 날의 수다."""


class Shares:
    """잔고로 답하는 모의투자. ``true`` 는 우리 주문마다의 참 체결이다."""

    def __init__(self, desk: Till) -> None:
        self.desk, self.asked, self.shares = desk, 0, 0.0
        self.true: dict[str, float] = {}
        desk.broker.get_positions = self.positions
        trades = TradeService(
            desk.recorder, desk.positions, PerformanceTracker(desk.db)
        )
        desk.scheduler = desk.new_scheduler(trade_service=trades)

    async def positions(self) -> list[Raw]:
        self.asked += 1
        row = {"symbol": "AAPL", "quantity": self.shares, "avg_price": 100.0}
        return [row] if self.shares else []

    async def order(self, at: int, day: str = TODAY) -> str:
        order_id = await self.desk.limit(number(at), day)
        self.true[order_id] = 0.0
        return order_id

    def fill(self, order_id: str) -> None:
        """그 주문이 전량 체결돼 잔고에 보인다."""
        self.true[order_id] = 10.0
        self.shares += 10.0

    def show(self, at: int, day: str = TODAY) -> None:
        """그 번호의 행이 내역에 보인다."""
        filled = self.true[f"ord-{int(number(at))}"]
        self.desk.orders.rows.append(fill_row(number(at), 10, filled, ord_dt=day))


async def _told_story(shares: Shares, story: str, first: int, later: int) -> None:
    desk = shares.desk
    order_id = await shares.order(0)
    if story == LATE_ROW:
        await desk.go()
        shares.fill(order_id)
        for _ in range(later):
            await desk.go()
        if later < 9:
            shares.show(0)
        return
    for _ in range(first):
        await desk.go()
    desk.clock.advance(DAY)
    if story == OUTSIDE:
        for _ in range(later):
            await desk.go()
            desk.clock.advance(DAY)
        shares.shares += 10.0
        return
    other = "" if story == LEFT else await shares.order(1, NEXT)
    if story == ENDED:
        await desk.go()
        await desk.tracker.mark_terminal(other, "cancelled")
        shares.fill(other)
        for _ in range(later):
            await desk.go()
        shares.show(1, NEXT)
        return
    for _ in range(later):
        await desk.go()
    shares.fill(order_id)


async def _by_luck(shares: Shares, seed: int) -> None:
    """매수, 체결, 앱의 매수, 행의 보임, 취소, 하루를 섞는다."""
    desk, luck = shares.desk, random.Random(seed)
    days: dict[str, tuple[int, str]] = {}
    for _ in range(24):
        deed = luck.choice(["산다", "체결", "앱", "보임", "취소", "하루", *["폴"] * 4])
        picked = luck.choice([*days]) if days else ""
        if deed == "산다":
            day = local_day(clock.now(UTC))
            days[await shares.order(len(days), day)] = (len(days), day)
        elif deed == "체결" and picked and not shares.true[picked]:
            shares.fill(picked)
        elif deed == "앱":
            shares.shares += 10.0
        elif deed == "보임" and picked:
            shares.show(*days[picked])
        elif deed == "취소" and picked:
            await desk.tracker.mark_terminal(picked, "cancelled")
        elif deed == "하루":
            desk.clock.advance(DAY)
        await desk.go()


async def backfilled(folder: Path, cell: str) -> dict[str, Any]:
    """모의투자의 매수와 잔고. 끝에 주문마다 적힌 거래와 참 체결을 함께 준다."""
    _, kind, story, first, later = cell.split(" / ")
    async with counter(folder / "cell.db", kind) as desk:
        shares = Shares(desk)
        if story == LUCK:
            await _by_luck(shares, int(first))
        else:
            await _told_story(shares, story, int(first), int(later))
        seen = []
        for _ in range(4):
            await desk.go()
            seen.append(await desk.letters())
        rows = await desk.db.fetch_all(
            "SELECT order_id, SUM(quantity) AS sum FROM trades GROUP BY order_id"
        )
        booked = {row["order_id"]: row["sum"] for row in rows}
        return {
            "letters": seen,
            "booked": [[booked.get(i, 0.0), true] for i, true in shares.true.items()],
            "asked": shares.asked,
            "told": sorted({n.title for n in desk.alerts}),
        }


async def backfill_table(folder: Path, cells: Iterable[str]) -> dict[str, Any]:
    found = {}
    for at, cell in enumerate(cells):
        room = folder / f"b{at}"
        room.mkdir()
        found[cell] = await backfilled(room, cell)
    return found


# ── 날짜의 기준이 한국인 세계 (V2) ──────────────────────────────────────────


def korean_day(moment: datetime) -> str:
    return (moment + KST).strftime("%Y%m%d")


def local_day(moment: datetime) -> str:
    return business_date(moment, NEW_YORK)


HOURS = {"한국의 자정의 앞": 14, "한국의 자정의 뒤": 16}
"주문한 때(12월 28일의 UTC의 시). 뉴욕으로는 9시와 11시다."
FILLS = (0, 4, 10)
NOBODY, SAME, LESS, MORE = "없음", "값이 모두 같음", "수량이 적음", "수량이 많음"
ELSEWHERE = "종목이 다름"
SIZES = {SAME: 10, LESS: 7, MORE: 12, ELSEWHERE: 10}
OUTSIDERS = [(NOBODY, 0), *product(SIZES, (0, 4))]
"우리 주문의 번호를 한국의 앞의 날에 쓴 남의 주문과 그 체결."
LINES = [*product(HOURS, FILLS, OUTSIDERS)]
LOST = [*product(HOURS, FILLS)]
"번호를 받지 못한 주문. 수량이 저마다 다르고 남의 주문이 없다."
QUIET, SAME_DAY, NEXT_DAY, AFTER = "없음", "그 날", "다음 날의 폴 앞", "다음 날의 폴 뒤"
BOOTS = (QUIET, SAME_DAY, NEXT_DAY, AFTER)
ALONE, FOLLOWED = "새 주문 없음", "새 주문 있음"
"다음 날에 오늘의 주문이 있으면 본 조회가 보류된 날을 묻지 않는다."
WORLD_CELLS = [
    f"{kind} / {polls} / {boot} / {after}"
    for kind, asked in ((US, (0, 1, 2, 3, 5)), (PAPER, (0, 3)))
    for polls, boot, after in product(asked, BOOTS, (ALONE, FOLLOWED))
]


async def korean(folder: Path, cell: str) -> dict[str, Any]:
    """현지의 날짜로 묻고 한국의 날짜로 답하는 증권사에 주문을 줄마다 하나 둔다."""
    kind, polls, boot, after = cell.split(" / ")
    noon = NOON
    async with counter(folder / "cell.db", kind, noon) as desk:
        for at, (when, filled, (whose, theirs)) in enumerate(LINES):
            made = noon.replace(hour=HOURS[when])
            await desk.limit(number(at), local_day(made))
            mine = korean_day(made)
            row = fill_row(number(at), 10, filled, ord_dt=mine)
            desk.orders.rows.append(row)
            if whose != NOBODY:
                day = korean_day(made - timedelta(days=1))
                given = {"pdno": "MSFT"} if whose == ELSEWHERE else {}
                desk.orders.rows.append(
                    fill_row(number(at), SIZES[whose], theirs, ord_dt=day, **given)
                )
        for at, (when, filled) in enumerate(LOST):
            made, quantity = noon.replace(hour=HOURS[when]), 20 + at
            await desk.lose(f"lost-{at}", float(quantity))
            theirs = {0: 0, 4: 4, 10: quantity}[filled]
            mine = korean_day(made)
            desk.orders.rows.append(
                fill_row(number(500 + at), quantity, theirs, ord_dt=mine)
            )
        for _ in range(int(polls)):
            await desk.go()
        if boot == SAME_DAY:
            await desk.reboot()
            await desk.go()
        if boot == NEXT_DAY:
            await desk.reboot()
        desk.clock.advance(DAY)
        if after == FOLLOWED:
            await desk.follow()
        for _ in range(3):
            await desk.go()
        if boot == AFTER:
            await desk.reboot()
        for _ in range(4):
            await desk.go()
        rows = await desk.db.fetch_all(
            "SELECT status, recorded_filled_qty AS done FROM order_tracker"
            " ORDER BY order_id"
        )
        rows = rows[: len(LINES)]
        return {
            "letters": (await desk.letters())[: len(LINES)],
            "done": [row["done"] for row in rows],
            "unknown": await desk.unknown(),
        }


PREMISE = "날짜의 전제"
WORLDS = {
    "응답과 거름이 한국": (korean_day, korean_day),
    "응답은 현지, 거름은 한국": (local_day, korean_day),
    "응답은 한국, 거름은 현지": (korean_day, local_day),
}
"증권사마다의 (행에 적는 날짜, 질의가 거르는 날짜). 제품은 둘 다 현지로 읽는다."
PREMISE_CELLS = [
    f"{PREMISE} / {world} / {polls} / {boot} / {after}"
    for world, polls, boot, after in product(
        WORLDS, (0, 1, 2, 3, 5), BOOTS, (ALONE, FOLLOWED)
    )
]


async def premised(
    folder: Path,
    cell: str,
    lines: Iterable[tuple[str, int]] = LOST,
    *,
    proved: bool = False,
) -> dict[str, Any]:
    """실전의 전제만 선 실전의 어댑터에 ``lines`` 의 때와 체결마다 주문 둘을 둔다.

    하나는 번호를 받았고 하나는 접수 여부를 모른다. 번호는 다시 쓰이지 않는다. 함께 둔
    주문이 있으면 그 감시가 본 조회를 돌리므로, 줄 하나만 두면 답이 다를 수 있다.
    ``proved`` 면 어댑터의 목록에 날짜의 근거를 올린다."""
    _, world, polls, boot, after = cell.split(" / ")
    (dated, filed), lines = WORLDS[world], list(lines)
    async with counter(folder / "cell.db", US) as desk:
        if proved:
            desk.broker.history_proofs = frozenset({base.HistoryProof.LOCAL_DATE})
            desk.scheduler = desk.new_scheduler()
        for at, (when, filled) in enumerate(lines):
            made, quantity = NOON.replace(hour=HOURS[when]), 20 + at
            days = {"ord_dt": dated(made), FILED: filed(made)}
            await desk.limit(number(at), local_day(made))
            desk.orders.rows.append(fill_row(number(at), 10, filled, **days))
            await desk.lose(f"lost-{at}", float(quantity))
            theirs = {0: 0, 4: 4, 10: quantity}[filled]
            desk.orders.rows.append(
                fill_row(number(500 + at), quantity, theirs, **days)
            )
        seen: list[str] = []
        boots: list[int] = []

        async def look(count: int) -> None:
            for poll in range(1, count + 1):
                await desk.go()
                seen.append((await desk.letters())[: len(lines)])
                boots.append(poll)

        await look(int(polls))
        if boot == SAME_DAY:
            await desk.reboot()
            await look(1)
        if boot == NEXT_DAY:
            await desk.reboot()
        same_day = len(seen)
        desk.clock.advance(DAY)
        if after == FOLLOWED:
            await desk.follow()
        await look(3)
        if boot == AFTER:
            await desk.reboot()
        await look(4)
        rows = await desk.db.fetch_all(
            "SELECT recorded_filled_qty AS done FROM order_tracker ORDER BY order_id"
        )
        return {
            "letters": seen,
            "same_day": same_day,
            "done": [row["done"] for row in rows][: len(lines)],
            "unknown": await desk.unknown(),
            "told": [(n.title, n.message) for n in desk.alerts],
            "since": boots,
            "traded": sorted(
                row["order_id"]
                for row in await desk.db.fetch_all("SELECT order_id FROM trades")
            ),
            "proofs": desk.broker.history_proofs,
            "is_paper": desk.broker.is_paper,
        }


async def world_table(folder: Path, cells: Iterable[str]) -> dict[str, Any]:
    found = {}
    for at, cell in enumerate(cells):
        room = folder / f"w{at}"
        room.mkdir()
        found[cell] = await korean(room, cell)
    return found


def _main(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        found = {
            **asyncio.run(table(Path(folder), CELLS)),
            **asyncio.run(hold_table(Path(folder), HOLD_CELLS)),
            **asyncio.run(backfill_table(Path(folder), BACKFILLS)),
            **asyncio.run(world_table(Path(folder), WORLD_CELLS)),
        }
    lines = [
        f"{json.dumps(cell, ensure_ascii=False)}: "
        f"{json.dumps(seen, ensure_ascii=False)}"
        for cell, seen in found.items()
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
