"""계좌의 통화와 거래소와 하루를 답할 수 없으면 모른다고 드러난다 (#3953).

스펙: ``docs/specs/core/core.md`` 의 「계좌의 하루」, ``docs/specs/trade/
03-01-trade-record.md`` 의 ``currency``, ``docs/specs/rule-engine/
07-rule-engine-core.md`` 의 에러 처리, ``docs/specs/account/02-design-decisions.md``.
국내의 전후 비교는 ``test_domestic_unchanged.py`` 다. ``temp-us`` 는 임시로 끼운 미국
시장의 타입이다.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.account.presets as presets
import ante.account.service as service_module
import ante.core.time as time_module
import ante.main as main_module
from ante.account.errors import AccountNotFoundError
from ante.account.models import Account, TradingMode
from ante.account.readiness import ReadinessFlag
from ante.account.timezone import StoredDayZones, day_zone, validate_iana_timezone
from ante.bot.config import BotConfig
from ante.bot.context_factory import StrategyContextFactory
from ante.broker.registry import BROKER_REGISTRY
from ante.broker.stop_limit_watch import (
    Finding,
    FindingKind,
    HistoryRow,
    notification,
)
from ante.config import Config, DynamicConfigService
from ante.core import clock
from ante.core.database import Database, OperationalError
from ante.core.time import (
    UnreadableTimezoneError,
    account_zone,
    market_zone,
    read_zone,
    zone_data_is_broken,
)
from ante.eventbus import EventBus
from ante.eventbus.events import (
    ExternalSignalEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
)
from ante.instrument import InstrumentService
from ante.rule.base import RuleResult
from tests.conftest import ManualClock
from tests.unit._account_day import ACCT, BOT, NEW_YORK, SEOUL, load, store, utc
from tests.unit._account_day_orders import (
    Daemon,
    Scripted,
    at,
    daemon,
    live,
    row,
    submitted,
)
from tests.unit._account_day_totals import (
    Sale,
    add_account,
    ante,
    opened,
    seeded,
    sell,
    snapshots,
)
from tests.unit._domestic_flow import (
    BROKEN_FORMS,
    LONDON,
    MISSING,
    OPENING,
    WHOLE,
    domestic,
    forget_zones,
    request,
    settle_flow,
    zone_files,
)
from tests.unit._rule_verdict_rig import (
    MODIFY,
    MODIFY_ERROR,
    NEW,
    NEW_ERROR,
    Bench,
    bench,
)
from tests.unit.test_trade_currency import SEVEN, applied, write

UNREADABLE = "ACCOUNT_TIMEZONE_UNREADABLE"
TREASURY, BROKER = "Treasury 잔고 동기화 실패", "Broker 연결 실패"


@pytest.fixture(autouse=True)
def temp_us(monkeypatch: pytest.MonkeyPatch) -> None:
    """임시로 끼운 미국 시장의 타입."""
    preset = dataclasses.replace(
        presets.BROKER_PRESETS["kis-domestic"],
        exchange="US",
        currency="USD",
        timezone=NEW_YORK,
        required_credentials=[],
        default_rule_types=(),
    )
    monkeypatch.setitem(presets.BROKER_PRESETS, "temp-us", preset)
    service_module._register_brokers()
    for registry in (service_module._BROKER_REGISTRY, BROKER_REGISTRY):
        monkeypatch.setitem(registry, "temp-us", Scripted)


def stored(account_id: str, broker_type: str, *, on: bool = False) -> Account:
    """저장할 계좌. ``on`` 이면 실전이다."""
    given = live(account_id, broker_type)
    given.trading_mode = TradingMode.LIVE if on else TradingMode.VIRTUAL
    given.trading_hours_end = "23:59"
    if broker_type in ("test", "mock"):
        given.exchange = "TEST"
    if broker_type == "temp-us":
        given.exchange, given.currency, given.timezone = "US", "USD", NEW_YORK
    return given


# ── P1: 모르는 계좌는 국내의 값이 되지 않고 체결은 반영된다 ──

MARKETS = {
    "kis-domestic": ("KRX", "KRW"),
    "test": ("TEST", "KRW"),
    "mock": ("TEST", "KRW"),
    "temp-us": ("US", "USD"),
}
CARRIED = "AMEX"
"이벤트와 추적 기록이 싣는 거래소. 어느 시장의 것과도 다르다."


@pytest.fixture
async def restarted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Daemon]:
    """타입마다 있는 계좌와 삭제된 계좌를 둔 DB로 다시 띄운 서버."""
    path = tmp_path / "a.db"
    db = Database(str(path))
    await db.connect()
    try:
        await load(db)
        for kind in MARKETS:
            for state in ("here", "gone"):
                await store(db, stored(f"{kind}-{state}", kind))
        await db.execute(
            "UPDATE accounts SET status = 'deleted' WHERE account_id LIKE '%-gone'"
        )
    finally:
        await db.close()
    with clock.use_clock(ManualClock(OPENING)):
        async with daemon(path, monkeypatch) as made:
            yield made


CELLS = [f"{kind}-{state}" for kind in MARKETS for state in ("here", "gone")]


def market_of(name: str) -> tuple[str, str]:
    return MARKETS.get(name.rpartition("-")[0], ("XXXX", "XXX"))


@pytest.mark.parametrize("kind", SEVEN)
async def test_a_row_says_the_market_of_its_account_or_that_it_is_unknown(
    restarted: Daemon, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """저장된 칸이 아니라 조회로 다시 읽은 값이다. 장부는 어느 계좌에서나 같다."""
    recorder, books = restarted.services.trade_recorder, {}
    for name in (*CELLS, "ghost"):
        caplog.clear()
        await write(restarted, kind, name, CARRIED)
        [got] = await recorder.get_trades(account_id=name)
        exchange, currency = market_of(name)
        carried = exchange if kind == "adjustment" else CARRIED
        assert (got.exchange, got.currency) == (carried, currency), name
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert bool(errors) == (name == "ghost"), name
        book = await applied(restarted, name)
        book["trades"] = [quantity for quantity, _ in book["trades"]]
        for payload in book["waiting"]:
            # 가상 체결의 번호는 주문 ID의 앞 여덟 자다
            payload.pop("broker_order_id")
        db = restarted.services.db
        for table in ("fill_outbox", "trades"):
            await db.execute(f"DELETE FROM {table}")
        books[name] = json.dumps(book).replace(name, "")
    assert len(set(books.values())) == 1


@pytest.mark.parametrize("name", CELLS)
async def test_a_deleted_account_keeps_its_day(restarted: Daemon, name: str) -> None:
    accounts = restarted.services.account_service
    zone = NEW_YORK if name.startswith("temp-us") else SEOUL
    assert str(accounts.day_zone(name)) == zone
    assert accounts.market(name) == market_of(name)


async def test_an_unknown_account_is_refused_by_the_account_service(
    restarted: Daemon,
) -> None:
    for ask in ("market", "day_zone"):
        with pytest.raises(AccountNotFoundError):
            getattr(restarted.services.account_service, ask)("ghost")


async def test_a_changed_timezone_is_not_hidden_by_what_was_read(
    tmp_path: Path,
) -> None:
    """고친 뒤에도, 그 뒤에 지운 뒤에도 새 하루다."""
    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        await load(db)
        await store(db, stored("mock-1", "mock"))
        accounts = await load(db)
        assert str(accounts.day_zone("mock-1")) == SEOUL
        await accounts.repair_timezone("mock-1", LONDON)
        assert str(accounts.day_zone("mock-1")) == LONDON
        await db.execute_script("CREATE TABLE IF NOT EXISTS bots (account_id, status)")
        await accounts.delete("mock-1", deleted_by="t")
        assert accounts.get_sync("mock-1") is None
        assert str(accounts.day_zone("mock-1")) == LONDON
    finally:
        await db.close()


async def test_an_account_read_from_the_db_is_remembered(tmp_path: Path) -> None:
    """띄운 뒤에 생긴 행도 한 번 읽으면 답한다."""
    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        accounts = await load(db)
        await store(db, stored("late", "temp-us"))
        with pytest.raises(AccountNotFoundError):
            accounts.market("late")
        await accounts.get("late")
        assert accounts.market("late") == ("US", "USD")
    finally:
        await db.close()


async def test_an_order_without_a_day_is_tracked_with_the_utc_date(
    restarted: Daemon, caplog: pytest.LogCaptureFixture
) -> None:
    """한국은 이미 다음 날인 때다."""
    moment = utc("2026-07-15T16:00")
    for name, date in (("ghost", "20260715"), ("kis-domestic-gone", "20260716")):
        caplog.clear()
        await restarted.bus.publish(
            submitted(name, f"{name}-1", "77", timestamp=moment)
        )
        assert (await restarted.read(f"{name}-1")).submitted_date == date
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert bool(errors) == (name == "ghost")


async def test_an_order_of_an_unreadable_market_is_tracked_with_the_utc_date(
    restarted: Daemon, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """뉴욕은 아직 앞날이다. 하루를 읽지 못해도 추적 기록은 남는다."""
    moment = utc("2026-07-15T02:00")
    with zone_files(tmp_path / "zones", {NEW_YORK: MISSING}):
        await restarted.bus.publish(
            submitted("temp-us-here", "u-1", "77", timestamp=moment)
        )
    assert (await restarted.read("u-1")).submitted_date == "20260715"
    assert [r.levelno for r in caplog.records if "제출일" in r.getMessage()] == [
        logging.ERROR
    ]


async def test_an_account_is_remembered_when_it_is_deleted(tmp_path: Path) -> None:
    """지우기 전에 하루도 시장도 묻지 않았다."""
    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        await load(db)
        await store(db, stored("usa-1", "temp-us"))
        await db.execute_script("CREATE TABLE IF NOT EXISTS bots (account_id, status)")
        accounts = await load(db)
        await accounts.delete("usa-1", deleted_by="t")
        assert accounts.market("usa-1") == ("US", "USD")
        assert str(accounts.day_zone("usa-1")) == NEW_YORK
    finally:
        await db.close()


async def test_a_virtual_fill_without_an_exchange_is_refused(
    restarted: Daemon,
) -> None:
    from tests.unit.test_trade_currency import virtual_fill

    with pytest.raises(ValueError, match="exchange"):
        await virtual_fill(restarted, "test-here", "")
    assert (await applied(restarted, "test-here"))["trades"] == []


# ── P2: 계좌를 다시 읽지 못하면 거부 ──


async def _event(made: Bench, lane: str, side: str) -> Any:
    if lane == MODIFY:
        await made.rest(side)
        return made.modify
    return lambda: made.request(side)


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_a_failed_read_of_the_account_at_any_turn_is_a_refusal(
    tmp_path: Path, lane: str, side: str
) -> None:
    async with bench(tmp_path / "ledger.db") as made:
        event = await _event(made, lane, side)
        made.reset()
        made.rule(RuleResult.PASS)
        good = await made.publish(event())
        assert good.reasons == [] and made.scripted.seen
        turns = made.accounts.asked
        assert turns == 2
        for turn in range(1, turns + 1):
            made.reset()
            rule = made.rule(RuleResult.PASS)
            made.accounts.fail_from = turn
            seen = await made.publish(event())
            expected = {1: "account_status_unavailable"}.get(
                turn, NEW_ERROR if lane == NEW else MODIFY_ERROR
            )
            assert seen.outcome == (0, 0, [expected]), turn
            assert rule.seen == []


@pytest.mark.parametrize("given", [True, False])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_without_an_account_service_the_given_account_is_judged(
    tmp_path: Path, lane: str, given: bool
) -> None:
    """받은 계좌도 없으면 판정하지 않는다."""
    async with bench(tmp_path / "ledger.db") as made:
        event = await _event(made, lane, "sell")
        made.reset()
        rule = made.rule(RuleResult.PASS)
        made.engine._account_service = None
        made.desk.account.trading_hours_start = "09:07"
        made.engine._account = made.desk.account if given else None
        seen = await made.publish(event())
        if given:
            assert [c.trading_hours_start for c in rule.seen] == ["09:07"]
        else:
            assert rule.seen == [] and seen.validated == 0
            assert seen.sent == 0 and len(seen.reasons) == 1


# ── P3: 시간대의 파일의 모든 꼴 ──

MOMENTS = tuple(utc(f"2026-{month:02d}-15T12:00") for month in (1, 7))


def _offsets(name: str) -> list[timedelta | None]:
    zone = read_zone(name)
    return [moment.astimezone(zone).utcoffset() for moment in MOMENTS]


def test_every_cut_of_a_zone_file_is_the_whole_zone_or_the_named_error(
    tmp_path: Path,
) -> None:
    """뉴욕의 파일을 바이트마다 자른다. 온전하지 않은 것은 모두 정한 예외다."""
    whole = WHOLE[NEW_YORK]
    with zone_files(tmp_path, {}):
        for size in range(len(whole)):
            (tmp_path / NEW_YORK).write_bytes(whole[:size])
            forget_zones()
            with pytest.raises(UnreadableTimezoneError):
                market_zone(NEW_YORK)


def test_a_changed_header_is_the_whole_zone_or_the_named_error(tmp_path: Path) -> None:
    whole, read = WHOLE[NEW_YORK], 0
    with zone_files(tmp_path, {}):
        real = _offsets(NEW_YORK)
        for index in range(20):
            for value in (0, 1, 49, 50, 51, 127, 255):
                (tmp_path / NEW_YORK).write_bytes(
                    whole[:index] + bytes([value]) + whole[index + 1 :]
                )
                forget_zones()
                try:
                    found = _offsets(NEW_YORK)
                except UnreadableTimezoneError:
                    continue
                read += 1
                assert found == real
    assert read


@pytest.mark.parametrize("form", list(BROKEN_FORMS))
def test_seoul_always_has_an_answer(tmp_path: Path, form: str) -> None:
    with zone_files(tmp_path, {SEOUL: BROKEN_FORMS[form]}):
        zone = market_zone(SEOUL)
        assert {m.astimezone(zone).utcoffset() for m in MOMENTS} == {timedelta(hours=9)}
        with pytest.raises(ValueError, match="invalid IANA"):
            validate_iana_timezone(SEOUL)
        # 다른 시장은 그 시장의 파일만 본다
        assert str(market_zone(NEW_YORK)) == NEW_YORK


@pytest.mark.parametrize("form", list(BROKEN_FORMS))
def test_only_a_fake_broker_falls_back_to_korea(tmp_path: Path, form: str) -> None:
    """저장된 ``America/New_York`` 을 읽지 못할 때 타입마다의 하루다."""
    broken = WHOLE[NEW_YORK] if BROKEN_FORMS[form] else b""
    bad = BROKEN_FORMS[form] if isinstance(BROKEN_FORMS[form], str) else broken[:60]
    with zone_files(tmp_path, {NEW_YORK: bad}):
        for kind in ("test", "mock", "an-old-type"):
            given = stored("a", kind)
            given.timezone = NEW_YORK
            assert MOMENTS[0].astimezone(day_zone(given)).utcoffset() == timedelta(
                hours=9
            )
        with pytest.raises(UnreadableTimezoneError):
            day_zone(stored("a", "temp-us"))


def test_a_read_zone_is_kept_and_a_failure_is_not(tmp_path: Path) -> None:
    with zone_files(tmp_path, {NEW_YORK: MISSING}):
        with pytest.raises(UnreadableTimezoneError):
            market_zone(NEW_YORK)
        (tmp_path / NEW_YORK).write_bytes(WHOLE[NEW_YORK])
        kept = market_zone(NEW_YORK)
        (tmp_path / NEW_YORK).unlink()
        time_module.ZoneInfo.clear_cache()
        assert market_zone(NEW_YORK) is kept


@pytest.mark.parametrize("kind", ["mock", "kis-domestic", "temp-us"])
@pytest.mark.parametrize("form", list(BROKEN_FORMS))
async def test_a_good_name_with_broken_data_is_not_told_to_be_repaired(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, form: str, kind: str
) -> None:
    given = stored("acc-1", kind)
    if kind == "mock":
        given.timezone = LONDON
    # 자료가 있는 호스트에서 파일만 없는 이름은 프리셋의 것만 옳은 이름으로 안다
    known = kind != "mock" or form != MISSING
    with zone_files(tmp_path / "zones", {given.timezone: BROKEN_FORMS[form]}):
        (tmp_path / "zones" / "UTC").write_bytes(WHOLE[LONDON])
        said = await _boot_warning(tmp_path / "a.db", given, caplog)
    assert ("tzdata" in said, "repair-timezone" in said) == (known, not known)


@pytest.mark.parametrize("name", ["Mars/Olympus", "../etc/passwd", "zones"])
async def test_an_unknown_name_is_told_to_be_repaired(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    given = stored("acc-1", "mock")
    given.timezone = name
    said = await _boot_warning(tmp_path / "a.db", given, caplog)
    assert "repair-timezone acc-1" in said and "tzdata" not in said


ODD = {
    "empty": "",
    "nul": "x\0y",
    "long": "a" * 300,
    "long inside": "Asia/" + "b" * 300,
    "very long": "a/" * 5000,
    "absolute": "/etc/passwd",
    "parent": "../x",
    "directory": "Europe",
    "under a file": "Europe/London/x",
    "blank": " Asia/Seoul",
    "korean": "한국",
    "unreadable directory": LONDON,
    "bytes": b"\xff/\x00",
}
"저장될 수 있는 글. 마지막은 손댄 DB의 것이다."
BOOTED = ("mock", "kis-domestic", "an-old-type")


@pytest.mark.parametrize("host", ["system", "denied", "all denied", "no utc"])
@pytest.mark.parametrize("odd", list(ODD))
async def test_no_stored_timezone_stops_the_boot(
    tmp_path: Path, odd: str, host: str
) -> None:
    """어떤 글이 저장돼 있어도 서버는 계좌를 읽고 하루를 답한다."""
    zones = tmp_path / "zones"
    closed = {"denied": zones / "Europe", "all denied": zones}.get(host)
    with contextlib.ExitStack() as held:
        if host != "system":
            held.enter_context(zone_files(zones, {}))
            (zones / "UTC").write_bytes(b"" if host == "no utc" else WHOLE[LONDON])
        if closed is not None:
            held.callback(closed.chmod, 0o755)
            closed.chmod(0)
        assert zone_data_is_broken(ODD[odd]) in (True, False)
        db = Database(str(tmp_path / "a.db"))
        await db.connect()
        try:
            await load(db)
            for kind in BOOTED:
                given = stored(kind, kind)
                given.timezone = ODD[odd]
                await store(db, given)
            accounts = await load(db)
            for kind in BOOTED:
                assert accounts.get_sync(kind) is not None
                assert MOMENTS[0].astimezone(accounts.day_zone(kind))
        finally:
            await db.close()


@pytest.mark.parametrize("form", list(BROKEN_FORMS))
def test_which_broken_files_are_warned_when_the_day_is_asked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, form: str
) -> None:
    """나머지 꼴의 경고는 계좌를 읽을 때의 것뿐이다."""
    with zone_files(tmp_path, {LONDON: BROKEN_FORMS[form]}):
        for _ in range(2):
            account_zone(LONDON)
    warned = {"denied", "cut in the second header", "cut before the footer"}
    assert len(caplog.records) == (form in warned)


async def test_limit_a_directory_that_cannot_be_seen_is_told_to_be_repaired(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """옳은 이름이지만 볼 수 없어 모르는 이름과 가르지 못한다. 전과 같은 권고다."""
    given = stored("acc-1", "mock")
    given.timezone = LONDON
    closed = tmp_path / "zones" / "Europe"
    with zone_files(tmp_path / "zones", {}):
        (tmp_path / "zones" / "UTC").write_bytes(WHOLE[LONDON])
        closed.chmod(0)
        try:
            assert zone_data_is_broken(LONDON) is False
            said = await _boot_warning(tmp_path / "a.db", given, caplog)
        finally:
            closed.chmod(0o755)
    assert "repair-timezone acc-1" in said and "tzdata" not in said


@pytest.mark.parametrize("status", ["active", "deleted"])
@pytest.mark.parametrize("column", ["timezone", "exchange", "currency", "broker_type"])
async def test_limit_a_row_that_is_not_utf8_stops_the_boot(
    tmp_path: Path, column: str, status: str
) -> None:
    """손상된 DB의 한계다. 삭제된 행도 살아 있는 행과 같이 선다."""
    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        await load(db)
        await store(db, stored("acc-1", "test"))
        await db.execute(
            f"UPDATE accounts SET status = ?, {column} = CAST(X'FF41' AS TEXT)",
            (status,),
        )
        with pytest.raises(OperationalError, match="UTF-8"):
            await load(db)
    finally:
        await db.close()


async def test_a_host_without_any_data_blames_the_data(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    given = stored("acc-1", "mock")
    given.timezone = LONDON
    with zone_files(tmp_path / "zones", dict.fromkeys(WHOLE, MISSING)):
        said = await _boot_warning(tmp_path / "a.db", given, caplog)
    assert "tzdata" in said and "repair-timezone" not in said


async def _boot_warning(
    path: Path, given: Account, caplog: pytest.LogCaptureFixture
) -> str:
    """그 계좌를 읽으며 남긴 시간대의 경고 한 줄."""
    db = Database(str(path))
    await db.connect()
    try:
        await load(db)
        await store(db, given)
        caplog.clear()
        assert (await load(db)).get_sync("acc-1").timezone_invalid
    finally:
        await db.close()
    [said] = [m for m in caplog.messages if "LEGACY: " in m]
    return said


# ── P4: 읽지 못하는 계좌만 멈춘다 ──


@asynccontextmanager
async def server(
    path: Path, monkeypatch: pytest.MonkeyPatch, *given: Account
) -> AsyncIterator[Daemon]:
    """``main`` 의 조립으로 ``_init_gateway`` 까지 띄운다. 자가 회복은 손으로 돌린다."""
    monkeypatch.setattr(service_module, "VIRTUAL_ONLY_BROKER_TYPES", frozenset())
    for kind in ("kis-domestic", "mock"):
        monkeypatch.setitem(service_module._BROKER_REGISTRY, kind, Scripted)
    monkeypatch.setattr(main_module, "_start_readiness_self_healing", lambda *_: None)
    db = Database(str(path))
    await db.connect()
    s = main_module.Services(
        config=Config(static={}, secrets={}, config_dir=path.parent),
        db=db,
        eventbus=EventBus(),
        instrument_service=InstrumentService(db),
    )
    notices: list[NotificationEvent] = []
    s.eventbus.subscribe(NotificationEvent, notices.append)
    try:
        await load(db)
        for one in given:
            await store(db, one)
        await s.instrument_service.initialize()
        s.dynamic_config = DynamicConfigService(db, s.eventbus)
        await s.dynamic_config.initialize()
        await main_module._init_account(s)
        await main_module._init_trading(s)
        await main_module._init_gateway(s)
        s.virtual_executor.register_bot(BOT)
        # 봇의 행이 없는 주문을 막는 관문은 이 테스트의 것이 아니다
        s.api_gateway._bot_gate = None
        made = Daemon(s, s.api_gateway)
        made.notices = notices
        for one in given:
            treasury = made.treasury(one.account_id)
            treasury.set_bot_status_checker(lambda _: "stopped")
            await treasury.set_account_balance(1_000_000.0)
            await treasury.allocate(BOT, 1_000_000.0)
        yield made
    finally:
        await _close(s)


async def _close(s: Any) -> None:
    for held in (s.daily_report_schedulers, s.fill_schedulers, s.reconcile_schedulers):
        for one in list(held.values()):
            await one.stop()
    if s.fill_outbox_publisher is not None:
        await s.fill_outbox_publisher.stop()
    if s.treasury_manager is not None:
        for treasury in s.treasury_manager.list_all():
            await treasury.stop_sync()
    if s.bot_manager is not None:
        await s.bot_manager.stop_all()
    await s.db.close()


def titles(made: Daemon, account_id: str) -> list[str]:
    return [
        n.title for n in made.notices if n.level == "error" and account_id in n.message
    ]


async def order(made: Daemon, number: int, account_id: str) -> list[str]:
    """새 매수 하나의 거부의 사유들."""
    made.refused.clear()
    await made.bus.publish(request(number, "buy", 1.0, account_id=account_id))
    return [getattr(e, "reason", "") or e.error_message for e in made.refused]


@pytest.mark.parametrize("on", [False, True], ids=["virtual", "live"])
async def test_an_unreadable_account_stops_alone_and_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    zones = tmp_path / "zones"
    home, away = stored("home", "kis-domestic", on=True), stored("away", "temp-us")
    away.trading_mode = TradingMode.LIVE if on else TradingMode.VIRTUAL
    flag = ReadinessFlag.BROKER if on else ReadinessFlag.TREASURY_SYNC
    title = BROKER if on else TREASURY
    with (
        clock.use_clock(ManualClock(OPENING)),
        zone_files(zones, {NEW_YORK: MISSING}),
    ):
        async with server(tmp_path / "a.db", monkeypatch, home, away) as made:
            s = made.services
            ready = s.runtime_readiness
            assert not ready.is_ready("away", flag)
            assert titles(made, "away").count(title) == 1
            assert titles(made, "home") == []
            assert set(s.daily_report_schedulers) == {"home"}
            [reason] = await order(made, 1, "away")
            assert reason.startswith("account_not_ready") and flag.value in reason

            assert await order(made, 2, "home") == []
            record = await made.read(str(request(2, "buy").event_id))
            made.broker("home").rows = [row(record, 1.0, record.submitted_date)]
            await made.scheduler("home")._poll_and_apply()
            assert (await made.read(record.order_id)).status == "filled"
            resting = await made.submit("home")
            await made.cancel(resting)
            await s.account_service.suspend("home", reason="t", suspended_by="t")

            for attempt in (2, 3):
                assert not await main_module._self_healing_recover_account(
                    s, s.account_service.get_sync("away")
                )
                assert titles(made, "away").count(title) == (1 if on else attempt)
            (zones / NEW_YORK).write_bytes(WHOLE[NEW_YORK])
            kept = []
            for _ in range(2):
                assert await main_module._self_healing_recover_account(
                    s, s.account_service.get_sync("away")
                )
                assert set(s.daily_report_schedulers) == {"home", "away"}
                kept.append(s.daily_report_schedulers["away"])
            assert kept[0] is kept[1]
            assert await order(made, 3, "away") == []


async def test_an_account_of_an_unreadable_market_cannot_be_made(
    tmp_path: Path,
) -> None:
    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        accounts = await load(db)
        with zone_files(tmp_path / "zones", {NEW_YORK: BROKEN_FORMS["empty"]}):
            with pytest.raises(ValueError, match="invalid IANA"):
                await accounts.create(stored("usa-1", "temp-us"))
        assert await db.fetch_all("SELECT * FROM accounts") == []
    finally:
        await db.close()


async def test_a_recovery_during_the_shutdown_leaves_no_report_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """보고의 스케줄러를 멈추는 동안 자가 회복이 새로 만들 틈이 없다."""
    with clock.use_clock(ManualClock(OPENING)):
        path = tmp_path / "a.db"
        async with server(path, monkeypatch, stored("home", "test")) as made:
            s = made.services
            s.config.static = {}
            stopping, every = asyncio.Event(), []
            first = s.daily_report_schedulers["home"]
            stop = first.stop

            async def slow_stop() -> None:
                stopping.set()
                for _ in range(5):
                    await asyncio.sleep(0)
                await stop()

            first.stop = slow_stop
            real = main_module._start_daily_report

            async def heal() -> None:
                await stopping.wait()
                for name in ("a", "b"):
                    given = stored(name, "test")
                    await real(s, given)
                    every.append(s.daily_report_schedulers.get(name))

            s.readiness_self_healing_task = asyncio.create_task(heal())
            await asyncio.sleep(0)
            try:
                await main_module._shutdown(s)
                assert stopping.is_set()
                assert every == [] and s.daily_report_schedulers == {}
            finally:
                for one in every:
                    if one is not None:
                        await one.stop()


async def test_the_boot_and_the_recovery_together_make_one_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ante.trade.daily_report import DailyReportScheduler

    started: list[Any] = []
    real = DailyReportScheduler.start

    async def slow_start(self: Any) -> None:
        started.append(self)
        await asyncio.sleep(0)
        await real(self)

    with clock.use_clock(ManualClock(OPENING)):
        path = tmp_path / "a.db"
        async with server(path, monkeypatch, stored("home", "test")) as made:
            s = made.services
            await s.daily_report_schedulers.pop("home").stop()
            monkeypatch.setattr(DailyReportScheduler, "start", slow_start)
            given = s.account_service.get_sync("home")
            try:
                await asyncio.gather(
                    main_module._start_daily_report(s, given),
                    main_module._init_daily_report_scheduler(s),
                    main_module._start_daily_report(s, given),
                )
                assert started == [s.daily_report_schedulers["home"]]
            finally:
                for one in started:
                    await one.stop()


async def test_a_report_that_cannot_start_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from ante.trade.daily_report import DailyReportScheduler

    async def broken(self: Any) -> None:
        raise RuntimeError("cannot start")

    with clock.use_clock(ManualClock(OPENING)):
        async with server(
            tmp_path / "a.db", monkeypatch, stored("home", "test")
        ) as made:
            s = made.services
            await s.daily_report_schedulers.pop("home").stop()
            monkeypatch.setattr(DailyReportScheduler, "start", broken)
            await main_module._start_daily_report(s, stored("home", "test"))
            assert s.daily_report_schedulers == {}
    assert "DailyReportScheduler 시작 실패" in caplog.text


# ── P4: 조회 ──

AT = "2026-07-14T03:00:00+00:00"
"한국은 14일이고 뉴욕은 13일이다."
LISTS = {
    "trade list": ("trade", "list", "--from", "2026-07-01", "--to", "2026-07-31"),
    "report daily": ("report", "performance", "--period", "daily"),
    "report monthly": ("report", "performance", "--period", "monthly"),
    "summary daily": ("strategy", "summary", "s1", "--period", "daily"),
    "summary weekly": ("strategy", "summary", "s1", "--period", "weekly"),
    "summary monthly": ("strategy", "summary", "s1", "--period", "monthly"),
}


async def _two_markets(db: Database) -> None:
    from ante.strategy import StrategyRegistry

    await add_account(db, "seoul", "test")
    await add_account(db, "usa", "temp-us", NEW_YORK)
    await add_account(db, "idle", "temp-us", NEW_YORK)
    await sell(
        db,
        [
            Sale(AT, "seoul", bot_id="b-seoul", strategy_id="s1"),
            Sale(AT, "usa", bot_id="b-usa", strategy_id="s2"),
        ],
    )
    for name in ("seoul", "usa"):
        await snapshots(db, name, "2026-07-13", "2026-07-14")
    registry = StrategyRegistry(db=db)
    await registry.initialize()
    for one in ("s1", "s2"):
        await db.execute(
            "INSERT INTO strategies (strategy_id, name, version, filepath, status, "
            "registered_at) VALUES (?, ?, '1', 'x.py', 'registered', ?)",
            (one, one, AT),
        )


def _told(where: Path, *args: str, mode: str = "json") -> tuple[int, str]:
    result = ante(where, *args, mode=mode)
    return result.exit_code, result.stdout


NARROWED = [
    ("trade list", ("--account", "seoul")),
    ("trade list", ("--bot", "b-seoul")),
    ("trade list", ("--strategy", "s1")),
    ("trade list", ("--account", "idle")),
    ("report daily", ("--account", "seoul")),
    ("report daily", ("--bot-id", "b-seoul")),
    ("report monthly", ("--account", "seoul")),
    ("summary daily", ()),
    ("summary weekly", ()),
    ("summary monthly", ()),
]


def test_a_query_without_the_unreadable_account_is_the_same(tmp_path: Path) -> None:
    where = seeded(tmp_path, _two_markets)
    asked = [(*LISTS[name], *more) for name, more in NARROWED]
    asked.append(("strategy", "performance", "s1", "--account-id", "seoul"))
    asked.append(("treasury", "portfolio", "history", "--account", "seoul"))
    asked.append(("trade", "list"))
    with zone_files(tmp_path / "zones", {}):
        whole = [_told(where, *args) for args in asked]
    assert {code for code, _ in whole} == {0}, whole
    with zone_files(tmp_path / "zones", {NEW_YORK: MISSING}):
        assert [_told(where, *args) for args in asked] == whole


WITH_USA = [
    LISTS["trade list"],
    (*LISTS["trade list"], "--account", "usa"),
    LISTS["report daily"],
    LISTS["report monthly"],
    # 그 기간에 거래가 없어도 드는 계좌다. 날짜를 뺀 조건으로 정한다
    (*LISTS["report daily"], "--start", "2030-01-01"),
    ("trade", "list", "--from", "2030-01-01", "--account", "usa"),
    ("strategy", "summary", "s2", "--period", "weekly"),
    ("strategy", "performance", "s2", "--account-id", "usa"),
    ("treasury", "portfolio", "history", "--account", "usa"),
    ("treasury", "portfolio", "history"),
    ("treasury", "snapshot", "--from", "2026-07-01", "--account", "usa"),
]


@pytest.mark.parametrize("args", WITH_USA, ids=" ".join)
def test_a_query_with_the_unreadable_account_ends_with_its_code(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    where = seeded(tmp_path, _two_markets)
    with zone_files(tmp_path / "zones", {}):
        assert _told(where, *args)[0] == 0
    with zone_files(tmp_path / "zones", {NEW_YORK: MISSING}):
        code, out = _told(where, *args)
        found = json.loads(out)
        assert (code, found["status"], found["code"]) == (1, "error", UNREADABLE)
        assert "usa" in found["message"]
        text = ante(where, *args, mode="text")
        assert (text.exit_code, text.stdout) == (1, "")
        assert f"Error: {UNREADABLE}: " in text.stderr


async def test_one_sided_order_history_asks_the_day_of_the_account(
    restarted: Daemon,
) -> None:
    """있는 계좌는 답하고, 읽지 못하면 그 코드고, 없으면 ``ACCOUNT_NOT_FOUND`` 다."""
    from ante.contracts.helpers import ipc_error_payload
    from ante.ipc.registry import _handle_broker_order_history
    from ante.ipc.requests import BrokerOrderHistoryRequest

    accounts = restarted.services.account_service
    service: Any = SimpleNamespace(account=accounts)

    async def code(name: str) -> str:
        asked = BrokerOrderHistoryRequest.model_validate(
            {"account_id": name, "from_date": "2099-01-01"}
        )
        with pytest.raises(Exception) as raised:  # noqa: PT011
            await _handle_broker_order_history(service, asked, "t")
        return ipc_error_payload(raised.value)["code"]

    assert await code("temp-us-here") == "INVALID_DATE_RANGE"
    assert await code("kis-domestic-here") == "INVALID_DATE_RANGE"
    assert await code("ghost") == "ACCOUNT_NOT_FOUND"
    time_module._zones.pop(NEW_YORK, None)
    time_module.ZoneInfo.clear_cache()
    before = time_module.ZoneInfo
    try:

        def unreadable(name: str) -> Any:
            raise OSError(name)

        time_module.ZoneInfo = unreadable  # type: ignore[assignment,misc]
        assert await code("temp-us-here") == UNREADABLE
    finally:
        time_module.ZoneInfo = before  # type: ignore[misc]


async def test_the_zones_of_the_db_name_only_what_is_asked(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "a.db"))
    await db.connect()
    try:
        await load(db)
        await _two_markets_accounts(db)
        with zone_files(tmp_path / "zones", {NEW_YORK: MISSING}):
            zones = await StoredDayZones.read(db)
            assert zones.known == ["seoul"]
            assert str(zones.of("seoul")) == SEOUL
            with pytest.raises(UnreadableTimezoneError, match="usa"):
                zones.of("usa")
    finally:
        await db.close()


async def test_every_filter_of_the_trades_narrows_the_accounts_asked(
    tmp_path: Path,
) -> None:
    """거르는 조건마다, 읽지 못하는 계좌의 거래가 걸러지면 예외가 없다."""
    from ante.trade.models import TradeStatus
    from ante.trade.position import PositionHistory
    from ante.trade.recorder import TradeRecorder

    day, moment = utc(AT).date(), utc(AT)
    out: dict[str, Any] = {
        "account_id": "seoul",
        "bot_id": "b-seoul",
        "strategy_id": "s1",
        "symbol": "000002",
        "status": TradeStatus.REJECTED,
        "from_date": moment + timedelta(seconds=1),
        "to_date": moment - timedelta(seconds=1),
    }
    where = tmp_path / "db"
    where.mkdir()
    async with opened(where / "ante.db") as db:
        await _two_markets(db)
        recorder = TradeRecorder(db, PositionHistory(db))
        with zone_files(tmp_path / "zones", {NEW_YORK: MISSING}):
            for name, value in out.items():
                await recorder.get_trades(**{name: value}, from_day=day)
            kept = {"bot_id": "b-usa", "strategy_id": "s2", "symbol": "000001"}
            kept |= {"status": TradeStatus.FILLED, "from_date": moment}
            kept |= {"to_date": moment, "account_id": "usa"}
            for given in ({}, kept, *({k: v} for k, v in kept.items())):
                with pytest.raises(UnreadableTimezoneError):
                    await recorder.get_trades(**given, from_day=day)


async def _two_markets_accounts(db: Database) -> None:
    await add_account(db, "seoul", "test")
    await add_account(db, "usa", "temp-us", NEW_YORK)


# ── P5: ``tzdata`` 만으로 읽힌다 ──


def test_the_package_alone_is_enough() -> None:
    pytest.importorskip("tzdata")
    asked = "from ante.core.time import market_zone as z; print(z('America/New_York'))"
    done = subprocess.run(
        [sys.executable, "-c", asked],
        env={**os.environ, "PYTHONTZPATH": ""},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, f"{NEW_YORK}\n"), done.stderr


# ── P7: 뜬 뒤에 자료가 사라져도 돈다. 해외의 실전은 회복 뒤 체결이 먼저다 ──


async def test_a_running_live_account_keeps_polling_without_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_domestic_unchanged import before

    zones, manual = tmp_path / "zones", ManualClock(OPENING)

    def vanish() -> None:
        (zones / SEOUL).unlink()
        time_module.ZoneInfo.clear_cache()

    with clock.use_clock(manual), zone_files(zones, {}):
        async with daemon(tmp_path / "a.db", monkeypatch, domestic("kis-live")) as made:
            assert await settle_flow(made, manual, vanish) == before()["settle"]


async def test_the_first_poll_after_the_recovery_fills_before_it_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """읽지 못한 채 하루가 지난 미국의 실전 계좌다. 도는 동안에는 폴이 이어진다."""
    zones, manual = tmp_path / "zones", ManualClock(utc("2026-07-15T15:00"))
    path, usa = tmp_path / "a.db", stored(ACCT, "temp-us", on=True)
    with clock.use_clock(manual), zone_files(zones, {}):
        async with server(path, monkeypatch, usa) as made:
            filled, resting = await made.submit(), await made.submit()
            (zones / NEW_YORK).unlink()
            time_module.ZoneInfo.clear_cache()
            await made.scheduler()._poll_and_apply()
            assert (await made.read(filled.order_id)).status == "open"
        forget_zones()
        at(manual, utc("2026-07-16T15:00"))
        Scripted.started_with = [row(filled, 10.0, filled.submitted_date)]
        try:
            async with server(path, monkeypatch) as made:
                s = made.services
                assert not s.runtime_readiness.is_ready(ACCT, ReadinessFlag.BROKER)
                assert (await made.read(filled.order_id)).status == "open"
                failed: list[Any] = []
                made.bus.subscribe(OrderCancelFailedEvent, failed.append)
                await made.bus.publish(
                    OrderCancelEvent(
                        account_id=ACCT, order_id=resting.order_id, bot_id=BOT
                    )
                )
                # 취소도 회복까지 미뤄진다. 주문은 열린 채다
                assert [e.order_id for e in failed] == [resting.order_id]
                assert (await made.read(resting.order_id)).status == "open"
                (zones / NEW_YORK).write_bytes(WHOLE[NEW_YORK])
                assert await main_module._self_healing_recover_account(
                    s, s.account_service.get_sync(ACCT)
                )
                assert (await made.read(filled.order_id)).status == "filled"
                assert (await made.read(resting.order_id)).status == "expired"
        finally:
            Scripted.started_with = []


# ── 거래소를 넘기는 자리 ──


@pytest.mark.parametrize(
    ("name", "exchange"),
    [("temp-us-here", "US"), ("kis-domestic-here", "KRX"), ("test-here", "KRX")],
)
async def test_a_bot_reads_the_bars_of_its_market(
    restarted: Daemon, name: str, exchange: str
) -> None:
    factory = StrategyContextFactory(
        data_provider=SimpleNamespace(),  # type: ignore[arg-type]
        account_service=restarted.services.account_service,
    )
    config = BotConfig(bot_id=BOT, strategy_id="s1", account_id=name)
    assert factory._bar_exchange(config) == exchange
    config.account_id = "ghost"
    assert factory._bar_exchange(config) == "XXXX"


async def test_an_external_signal_carries_the_exchange_of_its_bot() -> None:
    from ante.bot.signal_channel import SignalChannel

    bus, seen = EventBus(), []
    bus.subscribe(ExternalSignalEvent, seen.append)
    bot: Any = SimpleNamespace(
        bot_id=BOT, exchange="US", config=SimpleNamespace(account_id=ACCT)
    )
    channel = SignalChannel(bot, bus, SimpleNamespace(), sink=lambda _: None)  # type: ignore[arg-type]
    await channel._handle_signal({"symbol": "AAPL", "side": "buy"})
    assert [event.exchange for event in seen] == ["US"]


@pytest.mark.parametrize("kind", [FindingKind.MISSING, FindingKind.UNKNOWN_FILL])
def test_the_watch_names_a_symbol_in_the_exchange_of_its_order(
    kind: FindingKind,
) -> None:
    """알림의 종목의 자리마다 주문의 거래소를 넘긴다."""
    order = SimpleNamespace(
        account_id=ACCT,
        bot_id=BOT,
        broker_order_id="1",
        side="buy",
        symbol="000001",
        ordered_qty=1.0,
        stop_price=1.0,
        exchange="US",
    )
    history = HistoryRow.from_item(
        {"order_id": "2", "symbol": "000001", "side": "buy"}, "20260715"
    )
    asked: list[Any] = []

    def label(symbol: str, exchange: str | None) -> str:
        asked.append((symbol, exchange))
        return symbol

    notification(Finding(kind, (order,), history), label)  # type: ignore[arg-type]
    places = 2 if kind is FindingKind.UNKNOWN_FILL else 1
    assert asked == [("000001", "US")] * places


async def test_the_poll_names_a_symbol_in_the_given_exchange(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """같은 코드의 국내의 이름이 있어도 붙지 않는다. 옛 행의 빈 거래소는 국내다."""
    from ante.instrument.models import Instrument

    with clock.use_clock(ManualClock(OPENING)):
        async with daemon(tmp_path / "a.db", monkeypatch, live()) as made:
            await made.services.instrument_service.bulk_upsert(
                [Instrument(symbol="000001", exchange="KRX", name="국내")]
            )
            say = made.scheduler()._symbol_label
            assert say("000001", "US") == "`000001`"
            assert say("000001", "KRX") == say("000001", None) == "`000001` (국내)"


async def test_the_product_names_the_domestic_symbols_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """제품의 대사 셋과 텔레그램이 계좌 서비스를 받아 국내의 종목명이 그대로다."""
    from ante.instrument.models import Instrument
    from ante.notification.telegram_receiver import TelegramCommandReceiver

    with clock.use_clock(ManualClock(OPENING)):
        async with daemon(
            tmp_path / "a.db", monkeypatch, stored("home", "kis-domestic")
        ) as made:
            s = made.services
            await s.instrument_service.bulk_upsert(
                [Instrument(symbol="005930", exchange="KRX", name="삼성전자")]
            )
            reconciler = main_module._build_reconciler(s)
            assert reconciler._symbol_label("home", "005930") == "`005930` (삼성전자)"
            assert reconciler._symbol_label("ghost", "005930") == "`005930`"
            receiver = TelegramCommandReceiver(
                adapter=SimpleNamespace(),  # type: ignore[arg-type]
                allowed_user_ids=[1],
                account_service=s.account_service,
                instrument_service=s.instrument_service,
            )
            for name, said in (("home", "005930 (삼성전자)"), ("ghost", "005930")):
                bot = SimpleNamespace(config=SimpleNamespace(account_id=name))
                assert await receiver._format_held_symbols(bot, ["005930"]) == said
