"""주문의 제출일, 체결의 조회, 만료, 감시 창이 계좌의 하루를 쓴다 (#3915).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. 틀과 고치기 전의 산식의 사본은
``_account_day_orders`` 에 있다. 기대의 시각은 UTC 의 글로 적는다.
"""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.broker.mock import FillMode, MockBrokerAdapter
from ante.core import clock
from ante.eventbus.events import OrderSubmittedEvent
from ante.trade.order_tracker import OrderTracker, OrderTrackerRecord
from tests.conftest import ManualClock
from tests.unit._account_day import ACCT, BOT, BROKEN, NEW_YORK, SEOUL, utc
from tests.unit._account_day_orders import (
    Daemon,
    at,
    daemon,
    live,
    old_business_date,
    old_history_date,
    old_watch_since,
    row,
)

DAY, TICK = timedelta(days=1), timedelta(microseconds=1)
SECOND, HOUR = timedelta(seconds=1), timedelta(hours=1)
FIRST, LAST = date(2024, 1, 1), date(2037, 12, 31)
ZONED = ("+00:00", "+09:00", "-05:00")


def korean_edges() -> list[datetime]:
    """모든 날의 한국의 자정의 바로 앞과 자정과 바로 뒤와 정오."""
    first = datetime(FIRST.year, FIRST.month, FIRST.day, tzinfo=UTC) - 9 * HOUR
    return [
        first + n * DAY + away
        for n in range((LAST - FIRST).days + 1)
        for away in (-TICK, 0 * TICK, TICK, 12 * HOUR)
    ]


def submitted(
    account_id: str, order_id: str, number: str, **more: Any
) -> OrderSubmittedEvent:
    return OrderSubmittedEvent(
        account_id=account_id,
        order_id=order_id,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id=number,
        symbol="000001",
        side="buy",
        quantity=10.0,
        order_type="limit",
        price=100.0,
        **more,
    )


# ── 국내는 고치기 전과 같다: 공개된 길로 보는 칸 ──


class NoRows(OrderTracker):
    """DB 없이 넘겨받은 날짜만 적는 추적기. 열린 스톱지정가 하나를 늘 답한다."""

    def __init__(self) -> None:
        super().__init__(None)  # type: ignore[arg-type]
        self.dates: list[str] = []
        self.since: list[str] = []
        self.before: list[str] = []

    async def open(self, *, submitted_date: str, **_: Any) -> None:
        self.dates.append(submitted_date)

    async def get_open_orders(self, account_id: str) -> Any:
        return [
            SimpleNamespace(
                order_id="o",
                broker_order_id="7",
                submitted_date="20240101",
                order_type="stop_limit",
            )
        ]

    async def get_late_fill_watch(self, account_id: str, terminal_since: str) -> Any:
        self.since.append(terminal_since)
        return []

    async def expire_stale(self, account_id: str, before_date: str) -> int:
        self.before.append(before_date)
        return 0


class Polled:
    """이력의 행마다 체결의 반영과 스톱지정가의 감시가 받은 날짜를 적는 폴."""

    def __init__(self, tracker: NoRows) -> None:
        self.tracker = tracker
        self.asked: list[Any] = []
        self.applied: list[str] = []
        self.watched: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.scheduler = self.fresh()

    def fresh(self) -> FillReconcileScheduler:
        """성공한 폴이 아직 없는 스케줄러."""
        made = FillReconcileScheduler(
            broker=self,  # type: ignore[arg-type]
            order_tracker=self.tracker,
            fill_applier=self,  # type: ignore[arg-type]
            account_id=ACCT,
        )
        made._stop_limit_watch = self  # type: ignore[assignment]
        return made

    held: tuple[Any, ...] = ()

    async def get_order_history(self, from_date: str, to_date: str) -> Any:
        self.asked.append((from_date, to_date))
        return self.rows

    async def apply_cumulative(self, *, submitted_date: str, **_: Any) -> float:
        self.applied.append(submitted_date)
        return 0.0

    def suspects(self, poll: Any) -> list[Any]:
        self.watched.extend(r.date for r in poll.rows)
        return []

    def judge(self, poll: Any, unknown: Any) -> None:
        """판정하지 않는다."""


class TestDomesticIsUnchanged:
    async def test_every_day_of_the_order_and_the_poll(self) -> None:
        """제출일, 조회의 끝, 만료의 기준, 감시 창, 이력의 날짜. 모든 날의 네 시각."""
        tracker = NoRows()
        polled = Polled(tracker)
        wrong, seen, last = [], 0, None
        manual = ManualClock(utc("2023-12-01T00:00"))
        with clock.use_clock(manual):
            for moment in korean_edges():
                at(manual, moment)
                raws = [
                    *(moment.astimezone(_offset(z)).isoformat() for z in ZONED),
                    moment.replace(tzinfo=None).isoformat(),
                    "20260102",
                    "",
                    "not-a-date",
                ]
                polled.rows = [
                    {"order_id": "9", "filled_quantity": 1.0, "timestamp": raw}
                    for raw in raws
                ]
                await tracker.open_submitted(submitted(ACCT, "o", "1"))
                await polled.scheduler._poll_and_apply()
                await polled.fresh()._poll_and_apply()
                today = old_business_date(moment)
                dates = [old_history_date(raw) or today for raw in raws]
                got = (
                    tracker.dates.pop(),
                    polled.asked,
                    tracker.before,
                    tracker.since,
                    polled.applied,
                    polled.watched,
                )
                expected = (
                    today,
                    [("20240101", today)] * 2,
                    [today] * 2,
                    [old_watch_since(today, last), old_watch_since(today, None)],
                    dates * 2,
                    dates * 2,
                )
                if got != expected:
                    wrong.append(moment)
                last = today
                for kept in got[1:]:
                    kept.clear()  # type: ignore[union-attr]
                seen += 1
        assert (wrong, seen) == ([], 5114 * 4)

    @pytest.mark.parametrize("config", [{}, {"day_zone": None}], ids=["none", "seoul"])
    @pytest.mark.parametrize("state", ["waiting", "touched", "partial"])
    async def test_the_end_of_the_day_of_the_fake_broker(
        self, config: dict[str, Any], state: str
    ) -> None:
        """대기, 발동 뒤의 지연, 부분 체결. 접수와 조회가 자정의 앞뒤인 모든 짝."""
        from ante.core.time import account_zone

        config = {k: account_zone(SEOUL) for k in config}
        midnight = utc("2026-01-14T15:00")
        edges = [midnight + away for away in (-DAY, -TICK, 0 * TICK, TICK, DAY)]
        for sent, asked in itertools.combinations_with_replacement(edges, 2):
            manual = ManualClock(sent)
            with clock.use_clock(manual):
                broker = MockBrokerAdapter({**config, "delay_polls": 100})
                broker.set_fill_mode(
                    FillMode.PARTIAL if state == "partial" else FillMode.DELAYED
                )
                broker.set_price("A", 100.0 if state == "waiting" else 120.0)
                number = await broker.place_order(
                    "A", "buy", 10.0, "stop_limit", 111.0, 110.0
                )
                at(manual, asked)
                [found] = await broker.get_order_history()
            assert found["order_id"] == number
            ended = old_business_date(sent) < old_business_date(asked)
            open_as = "partially_filled" if state == "partial" else "pending"
            expected = ("cancelled" if ended else open_as, ended)
            assert (found["status"], found["cancelled"]) == expected, (sent, asked)
            assert found["filled_quantity"] == (5.0 if state == "partial" else 0.0)


def _offset(text: str) -> Any:
    return datetime.fromisoformat(f"2026-01-01T00:00{text}").tzinfo


# ── 어긋난 채 저장된 실전 계좌도 고치기 전과 같다 ──

STORED = {
    "seoul": SEOUL,
    "new-york": NEW_YORK,
    "london": "Europe/London",
    "alias": "ROK",
    "broken": BROKEN,
    "empty": "",
}


def stored_accounts() -> list[Any]:
    made = []
    for name, zone in STORED.items():
        one = live(name)
        one.timezone = zone
        made.append(one)
    return made


WINTER = {"seoul": "15:00", "new-york": "05:00", "london": "00:00"}
SUMMER = {"seoul": "15:00", "new-york": "04:00", "london": "23:00"}


def edge_moments() -> list[datetime]:
    """겨울과 여름의 하루의 한국의 정각과, 세 도시의 자정의 1초 앞뒤."""
    found = []
    for day, midnights in (("2026-01-14", WINTER), ("2026-07-15", SUMMER)):
        start = utc(f"{day}T00:00")
        found += [start + n * HOUR for n in range(24)]
        for text in midnights.values():
            edge = utc(f"{day}T{text}")
            found += [edge - SECOND, edge + SECOND]
    return sorted(set(found))


class OldBook:
    """고치기 전의 산식으로 폴마다의 물음을 셈하는 장부."""

    def __init__(self) -> None:
        self.open: list[str] = []
        self.ended: list[tuple[str, str]] = []
        self.last: str | None = None

    def poll(self, moment: datetime) -> tuple[str, list[tuple[str, str]], str]:
        today = old_business_date(moment)
        since = old_watch_since(today, self.last)
        watched = [day for day, ended in self.ended if ended >= since]
        asked = [(min([*self.open, *watched]), today)]
        text = moment.strftime("%Y-%m-%d %H:%M:%S")
        self.ended += [(day, text) for day in self.open if day < today]
        self.open = [day for day in self.open if day >= today]
        self.last = today
        return since, asked, today


def watch_asked(made: Daemon, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """추적기에 물은 감시 창의 시작을 적는다."""
    asked: list[str] = []
    real = made.tracker.get_late_fill_watch

    async def noted(account_id: str, terminal_since: str) -> Any:
        asked.append(terminal_since)
        return await real(account_id, terminal_since)

    monkeypatch.setattr(made.tracker, "get_late_fill_watch", noted)
    return asked


async def different_cells(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[Any], int]:
    """어긋난 계좌의 표에서 고치기 전의 산식과 다른 칸과, 본 칸의 수."""
    different: list[Any] = []
    seen = 0
    moments = edge_moments()
    manual = ManualClock(moments[0] - HOUR)
    with clock.use_clock(manual):
        async with daemon(path, monkeypatch, *stored_accounts()) as made:
            since = watch_asked(made, monkeypatch)
            old = {name: OldBook() for name in STORED}
            for moment, name in itertools.product(moments, STORED):
                at(manual, moment)
                record = await made.submit(name)
                day = old_business_date(moment)
                old[name].open.append(day)
                since.clear()
                asked = await made.poll(name)
                got = (since[0], asked, made.scheduler(name)._last_success_poll_date)
                cells = zip(
                    (record.submitted_date, *got),
                    (day, *old[name].poll(moment)),
                    strict=True,
                )
                for cell, (mine, theirs) in enumerate(cells):
                    seen += 1
                    if mine != theirs:
                        different.append((name, moment, cell, mine, theirs))
            books = [await made.books(name) for name in STORED]
            for name, book in zip(STORED, books, strict=True):
                seen += 1
                if book != books[0]:
                    different.append((name, "books"))
    return different, seen


SEASONS = {"winter": "2026-01-14", "summer": "2026-07-15"}


class Script:
    """사흘의 폴 대본. 폴마다 물은 날짜와 자금과, 달라진 주문의 행을 글로 적는다.

    폴의 줄은 물은 두 날짜, 가용, 예약, 보유다. 주문의 줄은 상태, 누적 체결, 제출일,
    끝난 시각이다. ``D0`` 은 첫날의 날짜이고 시각은 한국의 일과 시와 분이다.
    """

    def __init__(self, made: Daemon, account_id: str, start: str, dated: bool) -> None:
        self.made, self.account_id, self.dated = made, account_id, dated
        self.midnight = utc(f"{start}T00:00") - 9 * HOUR
        self.orders: dict[str, OrderTrackerRecord] = {}
        self.log: list[str] = []
        self.cells: list[str] = []

    def when(self, text: str) -> datetime:
        day, hour, minute = map(int, text.split(":"))
        return self.midnight + day * DAY + hour * HOUR + minute * SECOND * 60

    def plain(self, text: str) -> str:
        """날짜와 시각을 첫날에서 센 글로 바꾼다."""
        for n in range(-1, 4):
            korean = self.midnight + n * DAY + 12 * HOUR
            text = text.replace(korean.strftime("%Y%m%d"), f"D{n}")
        return text

    async def submit(self, *names: str) -> None:
        for name in names:
            self.orders[name] = await self.made.submit(self.account_id)

    async def poll(self, **filled: float) -> None:
        """그 주문들의 누적 체결을 이력에 싣고 폴한다."""
        broker = self.made.broker(self.account_id)
        broker.rows = []
        for name, quantity in filled.items():
            order = self.orders[name]
            assert order.submitted_at is not None
            sent = datetime.fromisoformat(order.submitted_at)
            stamp = old_business_date(sent) if self.dated else order.submitted_at
            broker.rows.append(row(order, quantity, stamp))
        asked = await self.made.poll(self.account_id)
        book = await self.made.books(self.account_id)
        cells = [
            f"{name} {r['status']} {r['recorded_filled_qty']:g} "
            f"{r['submitted_date']} {self._ended(r['terminal_at'])}"
            for name, r in zip(self.orders, book["order_tracker"], strict=True)
        ]
        available, reserved, _ = book["budget"]
        held = sum(p["quantity"] for p in book["positions"])
        dates = " ".join(map(str, *asked)) if asked else "none"
        self.log.append(
            self.plain(f"{dates} | {available:.0f} {reserved:.0f} {held:g}")
        )
        self.log += [self.plain(cell) for cell in cells if cell not in self.cells]
        self.cells = cells

    def _ended(self, text: str | None) -> str:
        """끝난 시각을 한국의 시와 분으로."""
        if text is None:
            return "-"
        ended = datetime.fromisoformat(text).replace(tzinfo=UTC)
        away = ended - self.midnight
        return f"{away.days}:{away.seconds // 3600}:{away.seconds % 3600 // 60:02d}"


async def play(manual: ManualClock, scripts: list[Script]) -> None:
    """같은 시계 위에서 계좌마다 같은 대본을 돈다."""

    async def step(when: str, run: Any) -> None:
        at(manual, scripts[0].when(when))
        for script in scripts:
            await run(script)

    await step("0:10:00", lambda s: s.submit("full", "part", "gone", "left"))
    await step("0:10:01", lambda s: s.poll())
    filled = {"full": 10.0, "part": 4.0}
    await step("0:10:05", lambda s: s.poll(**filled))
    await step("0:13:01", lambda s: s.poll(**filled))
    await step("0:14:01", lambda s: s.poll(**filled))
    await step("0:23:58", lambda s: s.submit("late"))
    await step("0:23:59", lambda s: s.made.cancel(s.orders["gone"]))
    await step("0:23:59", lambda s: s.poll(**filled))
    filled = {**filled, "gone": 3.0, "late": 2.0}
    await step("1:0:01", lambda s: s.poll(**filled))
    filled["left"] = 1.0
    await step("1:0:02", lambda s: s.poll(**filled))
    await step("1:9:01", lambda s: s.poll(**filled))
    await step("1:14:01", lambda s: s.poll(**filled))
    await step("2:0:01", lambda s: s.poll(**filled))
    await step("2:0:02", lambda s: s.poll(**filled))
    await step("2:10:00", lambda s: s.submit("next"))
    await step("2:10:01", lambda s: s.poll(next=10.0))


THREE_DAYS = """\
D0 D0 | 996000 4000 0
full open 0 D0 -
part open 0 D0 -
gone open 0 D0 -
left open 0 D0 -
D0 D0 | 996000 2600 14
full filled 10 D0 0:10:05
part partially_filled 4 D0 -
D0 D0 | 996000 2600 14
D0 D0 | 996000 2600 14
D0 D0 | 996000 2600 14
gone cancelled 0 D0 0:23:59
late open 0 D0 -
D0 D1 | 997300 800 19
part expired 4 D0 1:0:01
gone cancelled 3 D0 0:23:59
left expired 0 D0 1:0:01
late partially_filled 2 D0 -
D0 D1 | 998000 0 20
left expired 1 D0 1:0:01
late expired 2 D0 1:0:02
D0 D1 | 998000 0 20
D0 D1 | 998000 0 20
D0 D2 | 998000 0 20
none | 998000 0 20
D2 D2 | 997000 0 30
next filled 10 D2 2:10:01
""".splitlines()
"고치기 전의 코드가 남긴 글."


class TestStoredMismatch:
    async def test_no_cell_differs_from_the_old_formula(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """제출일, 감시 창의 시작, 물은 두 날짜, 성공한 폴의 날짜, 끝의 장부."""
        different, seen = await different_cells(tmp_path / "a.db", monkeypatch)
        assert (different, seen) == ([], len(edge_moments()) * 6 * 4 + 6)

    @pytest.mark.parametrize("dated", [True, False], ids=["dates", "moments"])
    @pytest.mark.parametrize("season", list(SEASONS))
    async def test_three_days_of_polls_word_for_word(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        season: str,
        dated: bool,
    ) -> None:
        """전량, 부분 뒤 만료, 취소 뒤 늦은 체결, 자정 직전의 제출, 열린 채 만료."""
        start = SEASONS[season]
        manual = ManualClock(utc(f"{start}T00:00") - HOUR)
        with clock.use_clock(manual):
            async with daemon(
                tmp_path / "a.db", monkeypatch, *stored_accounts()
            ) as made:
                scripts = [Script(made, name, start, dated) for name in STORED]
                await play(manual, scripts)
                books = [await made.books(name) for name in STORED]
        assert scripts[0].log == THREE_DAYS
        assert {s.account_id for s in scripts if s.log != THREE_DAYS} == set()
        assert all(book == books[0] for book in books)
