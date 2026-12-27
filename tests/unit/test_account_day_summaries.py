"""성과의 집계와 거래 목록이 그 거래의 계좌의 하루로 센다 (#3916).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. 틀과 옛 SQL의 사본은
``_account_day_totals`` 에 있다. 기대하는 시간대는 글자로 박는다 — 구현의 함수를 불러
얻으면 정의가 틀려도 초록이다. 거래의 계좌의 행이 다 있는 표에서는 경고가 0이다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import logging
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, timedelta, tzinfo
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import ante.account.timezone as definition
import ante.trade.performance as performance_module
from ante.account.models import Account
from ante.account.presets import BROKER_PRESETS
from ante.account.timezone import day_zone
from ante.core.database import Database, OperationalError
from ante.report.feedback import PerformanceFeedback
from ante.trade.performance import PerformanceTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from tests.unit._account_day import BROKEN, NEW_YORK, SEOUL, account, load
from tests.unit._account_day_totals import (
    AUCKLAND,
    BOTS,
    KST,
    Sale,
    add_account,
    new_summary,
    old_summary,
    opened,
    sell,
    snapshots,
)

MARK = "ACCOUNT_ROW_MISSING_FOR_DAY"
TICK = timedelta(microseconds=1)
PLANTED, OLD_TYPE = "planted-us", "old-type"


@pytest.fixture(autouse=True)
def planted(monkeypatch: pytest.MonkeyPatch) -> None:
    """실제 시장의 타입을 하나 끼운다. 거래소는 ``US``, 시간대는 뉴욕이다."""
    preset = dataclasses.replace(
        BROKER_PRESETS["kis-domestic"],
        exchange="US",
        currency="USD",
        timezone=NEW_YORK,
        required_credentials=[],
    )
    monkeypatch.setitem(BROKER_PRESETS, PLANTED, preset)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    async with opened(tmp_path / "s.db") as made:
        yield made


def warned(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if MARK in r.getMessage()]


def recorder(db: Database) -> TradeRecorder:
    return TradeRecorder(db, PositionHistory(db))


# ── 거래 한 건은 어디서나 같은 날이다 ──

HOLDERS: dict[str, tuple[str, str, bool, str]] = {
    # 이름: (타입, 저장된 시간대, 삭제했나, 기대하는 하루의 시간대)
    "seoul": ("test", SEOUL, False, SEOUL),
    "nyc": ("test", NEW_YORK, False, NEW_YORK),
    "auck": ("mock", AUCKLAND, False, AUCKLAND),
    "nyc-gone": ("test", NEW_YORK, True, NEW_YORK),
    "old-gone": (OLD_TYPE, NEW_YORK, True, NEW_YORK),
    "usa": (PLANTED, SEOUL, False, NEW_YORK),
    "usa-gone": (PLANTED, SEOUL, True, NEW_YORK),
    "kis": ("kis-domestic", NEW_YORK, False, SEOUL),
    "kis-gone": ("kis-domestic", NEW_YORK, True, SEOUL),
}


def moments() -> list[datetime]:
    """세 곳의 자정의 1마이크로초 앞뒤와, 서머타임이 바뀌는 날의 매시."""
    out = []
    for zone in (SEOUL, NEW_YORK, AUCKLAND):
        for day in ("2026-11-27", "2026-11-30", "2027-01-01"):
            midnight = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(zone))
            at = midnight.astimezone(UTC)
            out += [at - TICK, at, at + TICK]
    for day in ("2026-03-08", "2026-11-01", "2026-04-04", "2026-09-26"):
        start = datetime.fromisoformat(day).replace(tzinfo=UTC)
        out += [start + timedelta(hours=n) for n in range(30)]
    return out


def day_in(moment: datetime, zone: str) -> date:
    return moment.astimezone(ZoneInfo(zone)).date()


@pytest.fixture
async def held(db: Database) -> Database:
    for name, (broker_type, zone, deleted, _) in HOLDERS.items():
        await add_account(db, name, broker_type, zone, deleted=deleted)
        await sell(db, [Sale(m.isoformat(), name, float(m.hour)) for m in moments()])
    return db


def expected_days(*names: str) -> Counter[date]:
    return Counter(day_in(m, HOLDERS[name][3]) for name in names for m in moments())


async def daily(db: Database, **given: Any) -> dict[date, int]:
    rows = await PerformanceTracker(db).get_daily_summary(**given)
    return {date.fromisoformat(r.date): r.trade_count for r in rows}


CHOICES = [(name,) for name in HOLDERS] + [tuple(HOLDERS)]


@pytest.mark.parametrize("names", CHOICES, ids=lambda n: n[0] if len(n) == 1 else "all")
class TestOneTradeIsInOneDay:
    async def test_the_summaries(
        self, held: Database, names: tuple[str, ...], caplog: pytest.LogCaptureFixture
    ) -> None:
        one = names[0] if len(names) == 1 else None
        days = expected_days(*names)
        assert await daily(held, account_id=one) == days
        for day in (date(2026, 11, 27), date(2026, 11, 1)):
            text = day.isoformat()
            only = await daily(held, account_id=one, start_date=text, end_date=text)
            assert only == {day: days[day]}
        tracker = PerformanceTracker(held)
        weeks: Counter[date] = Counter()
        months: Counter[tuple[int, int]] = Counter()
        for day, count in days.items():
            weeks[day - timedelta(days=day.weekday())] += count
            months[day.year, day.month] += count
        rows = await tracker.get_weekly_summary(account_id=one)
        assert {date.fromisoformat(r.week_start): r.trade_count for r in rows} == weeks
        for row in rows:
            start, end = map(date.fromisoformat, (row.week_start, row.week_end))
            assert end - start == timedelta(days=6)
        by_month = await tracker.get_monthly_summary(account_id=one)
        assert {(r.year, r.month): r.trade_count for r in by_month} == months
        in_2027 = await tracker.get_monthly_summary(account_id=one, year=2027)
        assert [r.trade_count for r in in_2027] == [months[2027, 1]]
        assert warned(caplog) == []

    async def test_the_trade_list(
        self, held: Database, names: tuple[str, ...], caplog: pytest.LogCaptureFixture
    ) -> None:
        one = names[0] if len(names) == 1 else None
        days = expected_days(*names)
        for day in sorted(days):
            found = await recorder(held).get_trades(
                account_id=one, from_day=day, to_day=day, limit=100_000
            )
            assert len(found) == days[day], day
            for trade in found:
                assert trade.timestamp is not None
                zone = HOLDERS[trade.account_id][3]
                assert day_in(trade.timestamp, zone) == day
        assert warned(caplog) == []


@pytest.mark.parametrize("name", HOLDERS)
async def test_the_active_days_and_the_equity_curve(held: Database, name: str) -> None:
    metrics = await PerformanceTracker(held).calculate(account_id=name)
    assert metrics.active_days == len(expected_days(name))
    feedback = PerformanceFeedback(
        recorder(held),  # type: ignore[arg-type]
        SimpleNamespace(  # type: ignore[arg-type]
            get_bot=lambda _: SimpleNamespace(config=SimpleNamespace(account_id=name))
        ),
    )
    zone = ZoneInfo(HOLDERS[name][3])
    curve = await feedback.get_equity_curve(BOTS[0], zone=zone)
    assert [p["date"] for p in curve] == [
        d.isoformat() for d in sorted(expected_days(name))
    ]


async def test_the_sharpe_ratio_follows_the_days_of_the_account(db: Database) -> None:
    """같은 거래도 하루의 시간대가 다르면 날마다의 손익이 달라 값이 다르다."""
    found = {}
    for name, zone in (("seoul", SEOUL), ("nyc", NEW_YORK)):
        await add_account(db, name, "test", zone)
        first = datetime(2026, 11, 2, 1, tzinfo=UTC)
        await sell(
            db,
            [
                Sale((first + timedelta(hours=5 * n)).isoformat(), name, float(n % 7))
                for n in range(40)
            ],
        )
        metrics = await PerformanceTracker(db).calculate(
            account_id=name, allocated_budgets={BOTS[0]: 1000.0}
        )
        found[name] = metrics.sharpe_ratio
    assert None not in found.values()
    assert found["seoul"] != found["nyc"]


async def test_the_accounts_add_up_to_the_whole(held: Database) -> None:
    whole = Counter(await daily(held))
    apart: Counter[date] = Counter()
    for name in HOLDERS:
        apart += Counter(await daily(held, account_id=name))
    assert apart == whole
    assert whole.total() == len(HOLDERS) * len(moments())


# ── 집계의 하루는 한도의 하루와 같은 정의다 ──

STORED = {
    SEOUL: SEOUL,
    NEW_YORK: NEW_YORK,
    AUCKLAND: AUCKLAND,
    "ROK": SEOUL,
    BROKEN: SEOUL,
}
"저장된 시간대와, 그것을 읽을 때의 하루의 시간대. ROK는 한국 시각의 다른 이름이다."
DEFINED = [
    *(("kis-domestic", stored, SEOUL) for stored in STORED),
    *((PLANTED, stored, NEW_YORK) for stored in STORED),
    *(("test", stored, zone) for stored, zone in STORED.items()),
    *((OLD_TYPE, stored, zone) for stored, zone in STORED.items()),
]


def same_offsets(given: tzinfo, zone: str) -> bool:
    """한 해의 엿새마다의 차이가 같은가. 이름이 다른 같은 시간대도 같다고 본다."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return all(
        moment.astimezone(given).utcoffset()
        == moment.astimezone(ZoneInfo(zone)).utcoffset()
        for moment in (start + timedelta(days=6 * n) for n in range(61))
    )


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
@pytest.mark.parametrize(("broker_type", "stored", "zone"), DEFINED)
async def test_the_totals_and_the_limits_share_the_definition(
    db: Database, broker_type: str, stored: str, zone: str, deleted: bool
) -> None:
    await add_account(db, "a", broker_type, stored, deleted=deleted)
    zones = await definition.StoredDayZones.read(db)
    assert same_offsets(zones.of("a"), zone)
    kept: Account = dataclasses.replace(account(broker_type, stored), account_id="a")
    assert same_offsets(day_zone(kept), zone)


async def test_moving_the_timezone_moves_the_trades_but_not_the_snapshots(
    db: Database,
) -> None:
    """고친 앞의 거래도 새 하루로 센다. 실제 시장의 타입은 옮겨 가지 않는다."""
    at = "2026-11-26T23:30:00+00:00"
    await add_account(db, "fake", "test", SEOUL)
    await add_account(db, "real", "kis-domestic", NEW_YORK)
    await sell(db, [Sale(at, "fake"), Sale(at, "real")])
    await snapshots(db, "fake", "2026-11-27")
    accounts = await load(db)
    found = []
    for zones in ((), (("fake", NEW_YORK), ("real", SEOUL))):
        for name, zone in zones:
            await accounts.repair_timezone(name, zone)
        found.append([list(await daily(db, account_id=n)) for n in ("fake", "real")])
    assert found == [
        [[date(2026, 11, 27)], [date(2026, 11, 27)]],
        [[date(2026, 11, 26)], [date(2026, 11, 27)]],
    ]
    kept = await db.fetch_all("SELECT snapshot_date FROM treasury_daily_snapshots")
    assert kept == [{"snapshot_date": "2026-11-27"}]


# ── 국내에서 바뀌는 한 칸: 하루의 마지막 1밀리초 ──

LAST = {
    # 한국의 날: (주의 월요일, 연, 월)
    "2026-11-27": ("2026-11-23", 2026, 11),
    "2026-11-29": ("2026-11-23", 2026, 11),
    "2026-11-30": ("2026-11-30", 2026, 11),
    "2026-12-31": ("2026-12-28", 2026, 12),
}


@pytest.mark.parametrize("fraction", ["9994", "9995", "999999"])
@pytest.mark.parametrize("day", LAST)
async def test_the_last_millisecond_stays_in_its_day(
    db: Database, day: str, fraction: str
) -> None:
    local = datetime.fromisoformat(f"{day}T23:59:59.{fraction:0<6}")
    at = local.replace(tzinfo=KST).astimezone(UTC).isoformat()
    await add_account(db, "seoul")
    await sell(db, [Sale(at)])
    monday, year, month = LAST[day]
    tracker = PerformanceTracker(db)
    assert [r.date for r in await tracker.get_daily_summary()] == [day]
    assert [r.week_start for r in await tracker.get_weekly_summary()] == [monday]
    [found] = await tracker.get_monthly_summary(year=year)
    assert (found.year, found.month) == (year, month)
    day_of = date.fromisoformat(day)
    assert len(await recorder(db).get_trades(from_day=day_of, to_day=day_of)) == 1
    noon = (local - timedelta(hours=12)).replace(tzinfo=KST).astimezone(UTC)
    await sell(db, [Sale(noon.isoformat())])
    assert (await tracker.calculate(account_id="seoul")).active_days == 1
    old = {row[0] for row in await old_summary(db, "daily", end_date=day)}
    assert old <= {repr(day)}


# ── 시간대 없는 옛 글 ──


async def test_an_old_text_without_a_zone_is_compared_as_letters(db: Database) -> None:
    """요약은 11월 27일로 세지만 ``trade list`` 에는 v005가 옮긴 뒤에야 나온다."""
    await add_account(db, "seoul")
    await sell(db, [Sale("2026-11-26 23:30:00")])
    day = date(2026, 11, 27)
    assert await daily(db) == {day: 1}
    assert await recorder(db).get_trades(from_day=day) == []
    await import_module("ante.db.versions.v005_trades_timestamp_isoformat").migrate(db)
    assert await daily(db) == {day: 1}
    assert len(await recorder(db).get_trades(from_day=day, to_day=day)) == 1


# ── 계좌의 행이 없는 거래 ──

LOST = Sale("2026-11-26T15:00:00+00:00", "lost")
SUMMARIES = ("daily", "weekly", "monthly")


@pytest.mark.parametrize("table", [True, False], ids=["no-row", "no-table"])
@pytest.mark.parametrize("kind", SUMMARIES)
async def test_a_missing_account_is_korean_and_says_so_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, table: bool, kind: str
) -> None:
    async with opened(tmp_path / "l.db", accounts=table) as db:
        if table:
            await add_account(db, "nyc", "test", NEW_YORK)
        await sell(db, [LOST, LOST, dataclasses.replace(LOST, account_id="")])
        assert await new_summary(db, kind) == await old_summary(db, kind)
        [line] = warned(caplog)
        assert "'', 'lost'" in line
        assert "nyc" not in line


async def test_the_metrics_say_so_too(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await sell(db, [LOST])
    assert (await PerformanceTracker(db).calculate(account_id="lost")).active_days == 1
    assert len(warned(caplog)) == 1


async def test_the_trade_list_names_only_the_accounts_it_returns(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await sell(db, [LOST, Sale("2020-01-01T00:00:00+00:00", "older")])
    day = date(2026, 11, 27)
    assert len(await recorder(db).get_trades(from_day=day)) == 1
    [line] = warned(caplog)
    assert "'lost'" in line and "older" not in line
    caplog.clear()
    assert await recorder(db).get_trades(from_day=day + timedelta(days=1)) == []
    assert len(await recorder(db).get_trades()) == 2
    assert warned(caplog) == []


async def test_another_database_error_of_the_accounts_is_raised(
    db: Database,
) -> None:
    await db.execute("ALTER TABLE accounts RENAME COLUMN broker_type TO kind")
    await sell(db, [LOST])
    with pytest.raises(OperationalError, match="no such column"):
        await PerformanceTracker(db).get_daily_summary()


@pytest.mark.parametrize("kind", SUMMARIES)
async def test_an_error_while_finding_the_zone_is_not_an_empty_day(
    db: Database, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """빈 목록으로도 날짜가 없는 묶음으로도 접히지 않는다."""

    def broken(self: Any, account_id: str) -> tzinfo:
        raise ValueError(account_id)

    await add_account(db, "seoul")
    await sell(db, [Sale("2026-11-27T00:00:00+00:00")])
    monkeypatch.setattr(definition.StoredDayZones, "of", broken)
    with pytest.raises(OperationalError, match="user-defined function"):
        await new_summary(db, kind)


# ── 질의와 함께 넘기는 함수 ──


def one(value: Any) -> dict[str, Any]:
    return {"given": (0, lambda: value)}


ASK = "SELECT given() AS v"


@pytest.fixture(params=["shared", "read-only", "immutable"])
async def reading(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[Database]:
    """성공한 조회가 하나 있는 연결. ``StoredDayZones.read`` 가 늘 앞에 선다."""
    path = tmp_path / "f.db"
    async with opened(path) as made:
        if request.param == "shared":
            await made.fetch_one("SELECT 1")
            yield made
            return
    db = Database(str(path), read_only=True)
    if request.param == "read-only":
        await db.connect()
    else:
        db._reader = await db._open_ro_conn(immutable=True)
    try:
        await db.fetch_one("SELECT 1")
        yield db
    finally:
        await db.close()


class TestFunctionsGivenWithAQuery:
    """뗀 뒤의 이름을 부르면 오류이고(문구는 파이썬의 것) 준 함수는 불리지 않는다."""

    async def test_it_is_there_only_for_the_query(self, reading: Database) -> None:
        calls: list[int] = []
        given = {"given": (0, lambda: calls.append(1) or 7)}
        assert await reading.fetch_all(ASK, functions=given) == [{"v": 7}]
        for sql in (ASK, "SELECT given() AS again"):
            with pytest.raises(OperationalError, match="function"):
                await reading.fetch_all(sql)
        assert calls == [1]

    async def test_it_is_taken_away_after_a_failure(self, reading: Database) -> None:
        calls: list[int] = []

        def failing() -> int:
            calls.append(1)
            raise ValueError("broken")

        with pytest.raises(OperationalError, match="no such table"):
            await reading.fetch_all("SELECT given() FROM absent", functions=one(7))
        with pytest.raises(OperationalError, match="user-defined function"):
            await reading.fetch_all(ASK, functions={"given": (0, failing)})
        with pytest.raises(OperationalError, match="function"):
            await reading.fetch_all(ASK)
        assert calls == [1]
        assert await reading.fetch_all("SELECT 1 AS v") == [{"v": 1}]
        assert await reading.fetch_all(ASK, functions=one(8)) == [{"v": 8}]

    async def test_queries_together_do_not_mix(self, reading: Database) -> None:
        asked = (reading.fetch_all(ASK, functions=one(n)) for n in range(50))
        found = await asyncio.wait_for(asyncio.gather(*asked), 30)
        assert found == [[{"v": n}] for n in range(50)]


@pytest.mark.parametrize(
    "stored", [None, "", "junk", "2026-13-01T00:00:00", "9999-12-31T20:00:00+00:00"]
)
async def test_an_unreadable_time_has_no_day(db: Database, stored: str | None) -> None:
    await add_account(db, "seoul")
    await sell(db, [Sale(stored)])
    [row] = await PerformanceTracker(db).get_daily_summary()
    assert (row.date, row.trade_count) == (None, 1)


# ── 비용 ──


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """날짜를 셈한 횟수."""
    calls = [0]
    real = performance_module.stored_date

    def stored_date(moment: datetime, zone: tzinfo) -> date:
        calls[0] += 1
        return real(moment, zone)

    monkeypatch.setattr(performance_module, "stored_date", stored_date)
    yield calls


async def test_the_function_is_called_at_most_four_times_a_row(
    db: Database, counted: list[int]
) -> None:
    """묶음마다 한 번 더 불릴 수 있어 날짜의 수를 매도의 수보다 훨씬 적게 둔다."""
    count, first = 2000, datetime(2026, 11, 2, tzinfo=UTC)
    await add_account(db, "seoul")
    await sell(
        db,
        (Sale((first + timedelta(minutes=5 * n)).isoformat()) for n in range(count)),
    )
    tracker = PerformanceTracker(db)
    for ask in (
        tracker.get_daily_summary(start_date="2026-11-01", end_date="2026-12-31"),
        tracker.get_weekly_summary(),
        tracker.get_monthly_summary(year=2026),
    ):
        counted[0] = 0
        assert sum(r.trade_count for r in await ask) == count
        assert count <= counted[0] <= 4 * count


# ── 정의의 모양 ──


def test_the_definition_takes_the_stored_values() -> None:
    for broker_type, stored in itertools.product(("test", PLANTED), STORED):
        given = definition.day_zone_of(broker_type, stored)
        assert given == day_zone(account(broker_type, stored))


@pytest.fixture(autouse=True)
def _heard(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="ante.account.timezone")
