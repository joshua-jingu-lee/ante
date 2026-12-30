"""주문의 제출일, 체결의 조회, 만료, 감시 창이 계좌의 하루를 쓴다 (#3915).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. 틀과 고치기 전의 산식의 사본은
``_account_day_orders`` 에 있다. 기대의 시각은 UTC 의 글로 적는다.
"""

from __future__ import annotations

import dataclasses
import itertools
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import ante.account.service as service_module
from ante.account.presets import BROKER_PRESETS
from ante.account.timezone import day_zone
from ante.broker.mock import FillMode, MockBrokerAdapter
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from ante.core import time as day_module
from ante.core.database import Database
from ante.trade.order_tracker import OrderTrackerRecord
from tests.conftest import ManualClock
from tests.unit._account_day import (
    ACCT,
    BOT,
    BROKEN,
    NEW_YORK,
    SEOUL,
    load,
    order,
    utc,
)
from tests.unit._account_day_orders import (
    Daemon,
    NoRows,
    Polled,
    Scripted,
    at,
    daemon,
    live,
    old_business_date,
    old_history_date,
    old_watch_since,
    row,
    submitted,
)
from tests.unit.test_account_broker_pairing import KEPT, ROWS

DAY, TICK = timedelta(days=1), timedelta(microseconds=1)
SECOND, HOUR = timedelta(seconds=1), timedelta(hours=1)
FIRST, LAST = date(2024, 1, 1), date(2037, 12, 31)
TRACKER_LOG = "ante.trade.order_tracker"
ZONED = ("+00:00", "+09:00", "-05:00")


def korean_edges() -> list[datetime]:
    """모든 날의 한국의 자정의 바로 앞과 자정과 바로 뒤와 정오."""
    first = datetime(FIRST.year, FIRST.month, FIRST.day, tzinfo=UTC) - 9 * HOUR
    return [
        first + n * DAY + away
        for n in range((LAST - FIRST).days + 1)
        for away in (-TICK, 0 * TICK, TICK, 12 * HOUR)
    ]


# ── 국내는 고치기 전과 같다: 공개된 길로 보는 칸 ──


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
                    {
                        "order_id": "9",
                        "filled_quantity": 1.0,
                        "price": 1.0,
                        "timestamp": raw,
                    }
                    for raw in raws
                ]
                await tracker.open_submitted(submitted(ACCT, "o", "1"))
                await polled.scheduler._poll_and_apply()
                await polled.fresh()._poll_and_apply()
                today = old_business_date(moment)
                single = today if today == NoRows.open_date else ""
                dates = [
                    day for raw in raws if (day := old_history_date(raw) or single)
                ]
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
        config = {k: day_module.account_zone(SEOUL) for k in config}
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
                asked, *apart = await made.poll(name)
                assert all(first == last for first, last in apart)
                got = (since[0], [asked], made.scheduler(name)._last_success_poll_date)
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

    async def test_the_table_sees_a_day_read_from_the_stored_timezone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """대조군: 정의가 저장된 값을 답하면 뉴욕과 런던의 칸만 달라진다."""
        monkeypatch.setattr(
            "ante.account.service.day_zone_of",
            lambda _, stored: day_module.account_zone(stored),
        )
        different, _ = await different_cells(tmp_path / "a.db", monkeypatch)
        assert {name for name, *_ in different} == {"new-york", "london"}
        cells = {cell for _, _, *rest in different for cell in rest[:1]}
        assert cells == {0, 1, 2, 3}

    @pytest.mark.parametrize(
        "key", [key for key in KEPT if ROWS[key][0][0] == "kis-domestic"]
    )
    async def test_every_stored_mismatch_still_gets_its_orders_tracked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
    ) -> None:
        """어긋난 채 저장된 계좌의 표의 줄마다 하루가 있고 제출이 적힌다."""
        given = live()
        given.exchange, given.currency, given.timezone = ROWS[key][0][1:]
        with clock.use_clock(ManualClock(utc("2026-07-15T15:01"))):
            async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
                assert str(made.services.account_service.day_zone(ACCT)) == SEOUL
                assert (await made.submit()).submitted_date == "20260716"
                assert await made.poll() == [("20260716", "20260716")]

    @pytest.mark.parametrize("season", list(SEASONS))
    async def test_a_new_real_market_type_uses_its_own_preset(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, season: str
    ) -> None:
        """임시로 끼운 미국 시장의 타입. 한국 시각으로 저장된 계좌도 뉴욕의 하루다."""
        monkeypatch.setitem(
            BROKER_PRESETS,
            "temp-us",
            dataclasses.replace(
                BROKER_PRESETS["kis-domestic"],
                exchange="US",
                currency="USD",
                timezone=NEW_YORK,
                required_credentials=[],
            ),
        )
        for registry in (service_module._BROKER_REGISTRY, BROKER_REGISTRY):
            monkeypatch.setitem(registry, "temp-us", Scripted)
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.before))
        with clock.use_clock(manual):
            async with daemon(
                tmp_path / "a.db", monkeypatch, live(ACCT, "temp-us", SEOUL)
            ) as made:
                since = watch_asked(made, monkeypatch)
                record = await made.submit()
                assert record.submitted_date == nights.day
                at(manual, utc(nights.after))
                assert await made.poll() == [(nights.day, nights.day)]
                assert since == [nights.watch_first]
                assert await limit_day(made, ACCT) == nights.day
                assert (await made.read(record.order_id)).status == "open"
                at(manual, utc(nights.midnight) - SECOND)
                await made.poll()
                assert (await made.read(record.order_id)).status == "open"
                at(manual, utc(nights.midnight))
                await made.poll()
                assert (await made.read(record.order_id)).status == "expired"


async def limit_day(made: Daemon, account_id: str) -> str:
    """그 계좌의 규칙 엔진이 일일 손실 한도의 분모를 물은 날. 주문은 거부된다."""
    asked: list[str] = []
    treasury = made.treasury(account_id)
    real = treasury.get_prev_day_snapshot

    async def noted(before_date: str) -> Any:
        asked.append(before_date)
        raise RuntimeError("asked")

    treasury.get_prev_day_snapshot = noted
    refused = len(made.refused)
    try:
        asking = dataclasses.replace(order(account_id=account_id), symbol="000002")
        await made.bus.publish(asking)
    finally:
        treasury.get_prev_day_snapshot = real
    del made.refused[refused:]
    [day] = asked
    return day.replace("-", "")


# ── 새 함수 ──


def test_the_new_function_equals_the_old_formula_on_every_day() -> None:
    """저장된 값 여섯의 실전 계좌와 가짜 증권사의 서울의 계좌의 모든 날."""
    zones = {day_zone(one) for one in stored_accounts()}
    zones |= {day_zone(live(ACCT, name, SEOUL)) for name in ("test", "mock")}
    wrong, seen = [], 0
    for moment, zone in itertools.product(korean_edges(), zones):
        if day_module.business_date(moment, zone) != old_business_date(moment):
            wrong.append((moment, zone))
        seen += 1
    assert (wrong, seen) == ([], 5114 * 4 * len(zones))


def test_a_time_without_a_zone_has_no_business_date() -> None:
    with pytest.raises(ValueError):
        day_module.business_date(datetime(2026, 1, 2), day_module.account_zone(SEOUL))


# ── 뉴욕의 계좌 ──


@dataclasses.dataclass(frozen=True)
class Nights:
    """한국의 자정의 5분 앞과 1분 뒤, 현지의 자정, 그 거래일과 감시 창의 시작."""

    before: str
    after: str
    midnight: str
    day: str
    watch_first: str


NIGHTS = {
    "winter": Nights(
        "2026-01-14T14:55",
        "2026-01-14T15:01",
        "2026-01-15T05:00",
        "20260114",
        "2026-01-13 05:00:00",
    ),
    "summer": Nights(
        "2026-07-15T14:55",
        "2026-07-15T15:01",
        "2026-07-16T04:00",
        "20260715",
        "2026-07-14 04:00:00",
    ),
}


def new_york(**broker_config: Any) -> Any:
    return live(ACCT, "mock", NEW_YORK, **broker_config)


@pytest.mark.parametrize("season", list(NIGHTS))
class TestNewYork:
    async def test_an_open_order_lives_over_the_korean_midnight(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, season: str
    ) -> None:
        """한국의 자정 뒤에도 열려 있고 예약이 그대로이며 체결이 한 번 붙는다."""
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.before))
        given = new_york(fill_mode="delayed", delay_polls=2)
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
                record = await made.submit()
                assert record.submitted_date == nights.day
                held = made.treasury().get_reservations(BOT)
                assert set(held) == {record.order_id}

                at(manual, utc(nights.after))
                assert await made.poll() == [(nights.day, nights.day)]
                assert (await made.read(record.order_id)).status == "open"
                assert made.treasury().get_reservations(BOT) == held
                old = [old_business_date(utc(t)) for t in (nights.before, nights.after)]
                assert old[0] < old[1], "옛 산식으로는 이 폴에서 만료되고 예약이 풀렸다"

                for _ in range(2):
                    manual.advance(60.0)
                    assert await made.poll() in ([(nights.day, nights.day)], [])
                    books = await made.books()
                    assert [o["status"] for o in books["order_tracker"]] == ["filled"]
                    assert [t["quantity"] for t in books["trades"]] == [10.0]
                    assert [p["quantity"] for p in books["positions"]] == [10.0]
                    assert books["reserved"] == {}

    async def test_the_first_good_poll_after_the_local_midnight_expires(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, season: str
    ) -> None:
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.before))
        given = new_york(fill_mode="delayed", delay_polls=1_000)
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
                record = await made.submit()
                at(manual, utc(nights.midnight) - SECOND)
                assert await made.poll() == [(nights.day, nights.day)]
                assert (await made.read(record.order_id)).status == "open"

                at(manual, utc(nights.midnight))
                made.broker().fail = True
                with pytest.raises(ConnectionError):
                    await made.poll()
                await made.treasury()._release_expired_reservations()
                assert (await made.read(record.order_id)).status == "open"
                assert set(made.treasury().get_reservations(BOT)) == {record.order_id}

                made.broker().fail = False
                manual.advance(60.0)
                [(first, last)] = await made.poll()
                assert (first, last) == (nights.day, next_day(nights.day))
                assert (await made.read(record.order_id)).status == "expired"
                assert made.treasury().get_reservations(BOT) == {}

    @pytest.mark.parametrize("dated", [True, False], ids=["dates", "moments"])
    async def test_a_late_fill_over_the_local_midnight(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        season: str,
        dated: bool,
    ) -> None:
        """현지 자정 30초 앞의 취소. 새 날의 첫 폴만 보고 그 주문에 붙인다."""
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.after))
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, new_york()) as made:
                broker = made.broker()
                broker.rows = []
                record = await made.submit()
                at(manual, utc(nights.midnight) - 30 * SECOND)
                await made.cancel(record)
                at(manual, utc(nights.midnight) + 30 * SECOND)
                assert record.submitted_at is not None
                stamp = record.submitted_date if dated else record.submitted_at
                broker.rows = [row(record, 4.0, stamp)]
                assert len(await made.poll()) == 1
                found = await made.read(record.order_id)
                assert (found.status, found.recorded_filled_qty) == ("cancelled", 4.0)
                assert await made.poll() == []

    async def test_the_same_number_on_two_accounts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, season: str
    ) -> None:
        """서울의 계좌는 한국의 자정에 만료되고 뉴욕의 것은 자기 체결만 받는다."""
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.before))
        given = [live("seoul"), live("york", "mock", NEW_YORK)]
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, *given) as made:
                made.broker("york").rows = []
                orders = {one: await made.submit(one) for one in ("seoul", "york")}
                assert len({o.broker_order_id for o in orders.values()}) == 1
                york = orders["york"]
                assert york.submitted_at is not None
                at(manual, utc(nights.after))
                made.broker("york").rows = [row(york, 10.0, york.submitted_at)]
                for one in orders:
                    await made.poll(one)
                got = {
                    one: await made.read(record.order_id)
                    for one, record in orders.items()
                }
                assert got["seoul"].status == "expired"
                assert got["seoul"].recorded_filled_qty == 0.0
                assert got["york"].status == "filled"
                assert (await made.books("seoul"))["trades"] == []

    @pytest.mark.parametrize("dated", [True, False], ids=["dates", "moments"])
    @pytest.mark.parametrize("rejected", [False, True], ids=["open", "rejected"])
    async def test_the_watch_is_quiet_over_the_korean_midnight(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        season: str,
        rejected: bool,
        dated: bool,
    ) -> None:
        """자정의 앞과 뒤에 낸 스톱지정가. 폴 네 번에 알림은 거부된 한 건뿐이다."""
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.before))
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, new_york()) as made:
                broker = made.broker()
                broker.rows = []
                orders = [await made.submit(order_type="stop_limit", stop_price=99.0)]
                at(manual, utc(nights.after))
                orders.append(await made.submit(order_type="stop_limit", stop_price=98))
                turned = 10.0 if rejected else 0.0
                for record, away in zip(orders, (0.0, turned), strict=True):
                    assert record.submitted_at is not None
                    stamp = record.submitted_date if dated else record.submitted_at
                    broker.rows.append(row(record, 0.0, stamp, rejected_quantity=away))
                caplog.clear()
                for _ in range(4):
                    manual.advance(60.0)
                    assert len(await made.poll()) == 1
        titles = [n.title for n in made.notices]
        expected = "스톱지정가가 증권사에서 거부되거나 취소됨 — 직접 확인 필요"
        assert titles == ([expected] if rejected else [])
        assert [m for m in caplog.messages if "감시 실패" in m] == []

    @pytest.mark.parametrize("config", [{}, {"day_zone": SEOUL}], ids=["plain", "own"])
    async def test_the_stop_limit_of_the_fake_broker_ends_at_the_local_midnight(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        season: str,
        config: dict[str, Any],
    ) -> None:
        """한국의 자정 앞뒤에 낸 둘이 같은 폴에서 끝난다. 설정은 덮지 못한다."""
        nights = NIGHTS[season]
        manual = ManualClock(utc(nights.before))
        given = new_york(default_price=50.0, **config)
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, given) as made:
                orders = [await made.submit(order_type="stop_limit", stop_price=99.0)]
                at(manual, utc(nights.after))
                orders.append(await made.submit(order_type="stop_limit", stop_price=98))

                async def states() -> set[tuple[str, str]]:
                    return {
                        (
                            (await made.broker().get_order_status(o.broker_order_id))[
                                "status"
                            ],
                            (await made.read(o.order_id)).status,
                        )
                        for o in orders
                    }

                for moment in (utc(nights.after), utc(nights.midnight) - SECOND):
                    at(manual, moment)
                    await made.poll()
                    assert await states() == {("pending", "open")}
                at(manual, utc(nights.midnight))
                await made.poll()
                assert await states() == {("cancelled", "expired")}
                assert made.notices == []


def next_day(text: str) -> str:
    return (date.fromisoformat(text) + DAY).strftime("%Y%m%d")


@pytest.mark.parametrize(
    ("midnight", "first", "second"),
    [
        ("2026-03-08 05:00:00", "2026-03-07 05:00:00", "2026-03-08 05:00:00"),
        ("2026-03-09 04:00:00", "2026-03-08 05:00:00", "2026-03-09 04:00:00"),
        ("2026-03-10 04:00:00", "2026-03-09 04:00:00", "2026-03-10 04:00:00"),
        ("2026-11-01 04:00:00", "2026-10-31 04:00:00", "2026-11-01 04:00:00"),
        ("2026-11-02 05:00:00", "2026-11-01 04:00:00", "2026-11-02 05:00:00"),
        ("2026-11-03 05:00:00", "2026-11-02 05:00:00", "2026-11-03 05:00:00"),
    ],
)
async def test_the_days_around_a_clock_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    midnight: str,
    first: str,
    second: str,
) -> None:
    """만료의 경계와 감시 창의 시작이 현지의 자정이다. 창은 그 시각을 품는다."""
    start, edge = utc(first), utc(midnight)
    manual = ManualClock(start - 2 * HOUR)
    with clock.use_clock(manual):
        async with daemon(tmp_path / "a.db", monkeypatch, new_york()) as made:
            made.broker().rows = []
            gone, left = [await made.submit() for _ in range(2)]
            at(manual, start - SECOND)
            await made.cancel(gone)
            at(manual, start)
            seen = await made.submit()
            await made.cancel(seen)
            since = watch_asked(made, monkeypatch)
            today = await made.submit()
            assert today.submitted_date == next_day(left.submitted_date)
            at(manual, edge - SECOND)
            await made.poll()
            assert (await made.read(left.order_id)).status == "expired"
            assert (await made.read(today.order_id)).status == "open"
            since.clear()
            at(manual, edge)
            fresh = await made.submit()
            watched = await made.tracker.get_late_fill_watch(ACCT, first)
            since.clear()
            await made.poll()
            await made.poll()
            assert since == [first, second]
            assert (await made.read(today.order_id)).status == "expired"
            assert (await made.read(fresh.order_id)).status == "open"
    found = {r.order_id for r in watched}
    assert (gone.order_id in found, seen.order_id in found) == (False, True)


# ── 조립: 추적기와 스케줄러와 한도가 같은 하루를 쓴다 ──


MIXED = {
    "fits": ("kis-domestic", SEOUL, SEOUL),
    "stored-abroad": ("kis-domestic", NEW_YORK, SEOUL),
    "fake-seoul": ("mock", SEOUL, SEOUL),
    "fake-york": ("mock", NEW_YORK, NEW_YORK),
    "fake-broken": ("mock", BROKEN, SEOUL),
}


class TestAssembly:
    @pytest.mark.parametrize("order_of", [1, -1], ids=["as-is", "reversed"])
    async def test_every_account_of_one_daemon_keeps_its_own_day(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order_of: int
    ) -> None:
        """제출일, 물은 오늘, 한도의 날, 가짜 증권사의 하루가 계좌마다 하나다."""
        names = list(MIXED)[::order_of]
        given = [live(name, *MIXED[name][:2], fill_mode="delayed") for name in names]
        moments = edge_moments()
        manual = ManualClock(moments[0] - HOUR)
        wrong, seen = [], 0
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, *given) as made:
                for moment, name in itertools.product(moments, names):
                    at(manual, moment)
                    record = await made.submit(name)
                    (_, asked), *apart = await made.poll(name)
                    assert all(first == last for first, last in apart)
                    limit = await limit_day(made, name)
                    today = moment.astimezone(ZoneInfo(MIXED[name][2]))
                    expected = today.strftime("%Y%m%d")
                    if {record.submitted_date, asked, limit} != {expected}:
                        wrong.append((name, moment, record.submitted_date, asked))
                    seen += 1
        assert (wrong, seen) == ([], len(moments) * len(MIXED))

    async def test_the_two_ways_of_a_submit_write_the_same_day(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """구독자로 온 제출과, 발행 도중 끊겨 게이트웨이가 마저 적은 제출."""
        given = [live("seoul"), live("york", "mock", NEW_YORK)]
        edges = ("2026-01-14T15:00", "2026-01-15T05:00")
        moments = [
            utc(t) + away for t in edges for away in (-SECOND, 0 * SECOND, SECOND)
        ]
        manual = ManualClock(moments[0])
        days: dict[str, list[str]] = {"seoul": [], "york": []}
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, *given) as made:
                for moment, name in itertools.product(moments, days):
                    at(manual, moment)
                    base = f"{name}-{moment:%d%H%M%S}"
                    await made.bus.publish(submitted(name, f"{base}-a", f"{base}-a"))
                    await made.gateway._track_cancelled_submit(
                        submitted(name, f"{base}-b", f"{base}-b")
                    )
                    both = [await made.read(f"{base}-{way}") for way in "ab"]
                    [day] = {r.submitted_date for r in both}
                    days[name].append(day)
        assert days == {
            "seoul": ["20260114"] + ["20260115"] * 5,
            "york": ["20260114"] * 4 + ["20260115"] * 2,
        }

    @pytest.mark.parametrize("way", ["subscriber", "gateway"])
    @pytest.mark.parametrize(
        "stamp", [None, datetime(2020, 1, 1)], ids=["none", "no-zone"]
    )
    @pytest.mark.parametrize("name", ["seoul", "york"])
    async def test_an_unreadable_time_is_still_tracked_with_the_day_of_now(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        name: str,
        stamp: datetime | None,
        way: str,
    ) -> None:
        """제출의 두 길. 경고 한 줄을 남기고, 뒤의 폴에서 체결되고 제 날에 만료된다."""
        given = [live("seoul"), live("york", "mock", NEW_YORK)]
        now = utc("2026-01-14T15:01")
        day, midnight = {
            "seoul": (old_business_date(now), "2026-01-15T15:00"),
            "york": ("20260114", "2026-01-15T05:00"),
        }[name]
        manual = ManualClock(now)
        with clock.use_clock(manual):
            async with daemon(tmp_path / "a.db", monkeypatch, *given) as made:
                broker = made.broker(name)
                broker.rows = []
                event = submitted(name, "t-1", "77", timestamp=stamp)
                caplog.clear()
                if way == "subscriber":
                    await made.bus.publish(event)
                else:
                    await made.gateway._track_cancelled_submit(event)
                warned = [r for r in caplog.records if r.name == TRACKER_LOG]
                assert [r.levelname for r in warned] == ["WARNING"]
                [record] = await made.tracker.get_open_orders(name)
                assert (record.order_id, record.submitted_date) == ("t-1", day)
                assert record.submitted_at == now.isoformat()

                broker.rows = [row(record, 4.0, record.submitted_at)]
                at(manual, utc(midnight) - SECOND)
                assert await made.poll(name) == [(day, day)]
                found = await made.read("t-1")
                assert (found.status, found.recorded_filled_qty) == (
                    "partially_filled",
                    4.0,
                )
                at(manual, utc(midnight))
                await made.poll(name)
                assert (await made.read("t-1")).status == "expired"

    async def test_an_account_not_in_memory_is_still_tracked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """하루를 얻지 못한 주문은 UTC의 날짜로 남는다. 한국은 이미 15일이다."""
        with clock.use_clock(ManualClock(utc("2026-01-14T15:01"))):
            async with daemon(tmp_path / "a.db", monkeypatch, live()) as made:
                caplog.clear()
                await made.bus.publish(submitted("ghost", "g-1", "1"))
                assert (await made.read("g-1")).submitted_date == "20260114"
        [line] = [r for r in caplog.records if r.name == "ante.trade.order_tracker"]
        assert (line.levelname, line.args) == ("ERROR", ("g-1", "ghost"))


# ── 시간대를 고친 계좌 ──


async def after_a_restart(
    path: Path, monkeypatch: pytest.MonkeyPatch, *, repair: bool
) -> list[Any]:
    """뉴욕으로 저장된 국내 계좌에 주문을 남기고 닫은 뒤, 다시 띄워 폴마다 적는다."""
    given = live()
    given.timezone = NEW_YORK
    manual = ManualClock(utc("2026-01-14T14:50"))
    log: list[Any] = []
    with clock.use_clock(manual):
        async with daemon(path, monkeypatch, given) as made:
            part, gone, left = [await made.submit() for _ in range(3)]
            assert part.submitted_at is not None and gone.submitted_at is not None
            made.broker().rows = [row(part, 4.0, part.submitted_at)]
            await made.poll()
            await made.cancel(gone)
            log.append(await made.books())
        if repair:
            db = Database(str(path))
            await db.connect()
            try:
                await (await load(db)).repair_timezone(ACCT, SEOUL)
            finally:
                await db.close()
        rows = [row(part, 6.0, part.submitted_at), row(gone, 3.0, gone.submitted_at)]
        monkeypatch.setattr(Scripted, "started_with", rows)
        manual.advance(60.0)
        async with daemon(path, monkeypatch) as made:
            stored = (await made.services.account_service.get(ACCT)).timezone
            assert stored == (SEOUL if repair else NEW_YORK)
            assert (await made.read(left.order_id)).submitted_date == "20260114"
            for text in ("14:59:59", "15:00", "15:01", "15:02"):
                at(manual, utc(f"2026-01-14T{text}"))
                log.append((await made.poll(), await made.books()))
            fresh = await made.submit()
            log.append(fresh.submitted_date)
    return log


async def test_repairing_the_timezone_keeps_the_days_of_the_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """남은 제출일, 그 뒤의 체결, 만료되는 폴이 고치지 않은 계좌와 같다."""
    kept = await after_a_restart(tmp_path / "a.db", monkeypatch, repair=False)
    repaired = await after_a_restart(tmp_path / "b.db", monkeypatch, repair=True)
    assert repaired == kept
    states = [
        [(o["status"], o["recorded_filled_qty"]) for o in books["order_tracker"]]
        for _, books in repaired[1:-1]
    ]
    alive = [("partially_filled", 6.0), ("cancelled", 3.0), ("open", 0.0)]
    ended = [("expired", 6.0), ("cancelled", 3.0), ("expired", 0.0)]
    assert states == [alive, ended, ended, ended]
    assert {o["submitted_date"] for o in repaired[-2][1]["order_tracker"]} == {
        "20260114"
    }
    assert repaired[-1] == "20260115"
