"""성과 요약·거래 조회의 날짜는 KST 달력 날짜다 (#3134).

스펙: `docs/specs/trade/03-04-performance-tracker.md` 「날짜의 시간대」,
`docs/specs/cli/03-commands.md`의 `ante trade`·`ante strategy`·`ante report` 절.
체결 시각은 UTC로 저장되고(시간대 없는 옛 행은 UTC로 본다), 날짜를 정할 때만
KST로 옮긴다. 실제 SQLite에 고정 시각의 체결을 넣고, 호스트 시간대(``TZ``)를
바꿔 돌려도 결과가 같은지 본다.

하루의 마지막 순간 행은 밀리초 정밀도(``…14:59:59.999``)다. SQLite 날짜 함수는
밀리초로 다루고 3.49.0 전에는 그 아래를 반올림하므로(``.999999`` → 다음 날),
SQL 날짜 함수를 지나는 행은 버전과 무관한 값을 쓴다. 문자열 비교로 경계를 재는
거래 조회의 마이크로초 경계는 ``test_cli_inverted_date_range.py``(#2367)가 잠근다.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import time as _time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from ante.account.service import _CREATE_TABLE_SQL as ACCOUNTS_SCHEMA
from ante.cli.main import cli
from ante.core.database import Database
from ante.member.models import Member, MemberRole, MemberType
from ante.report.feedback import PerformanceFeedback
from ante.strategy.base import StrategyMeta
from ante.strategy.registry import StrategyRegistry
from ante.trade.models import TradeRecord, TradeStatus
from ante.trade.performance import PerformanceTracker
from ante.trade.position import POSITION_SCHEMA
from ante.trade.recorder import TRADE_SCHEMA

KST = timezone(timedelta(hours=9))
ACCT = "test"
BOT = "bot-k"
STRATEGY_NAME = "kst"
STRATEGY_ID = "kst_v1.0.0"
SYMBOL = "000001"


def _kst(y: int, mo: int, d: int, h: int, mi: int = 0) -> str:
    return datetime(y, mo, d, h, mi, tzinfo=KST).astimezone(UTC).isoformat()


def _utc(y: int, mo: int, d: int, h: int, mi: int = 0, s: int = 0, us: int = 0) -> str:
    return datetime(y, mo, d, h, mi, s, us, tzinfo=UTC).isoformat()


# 이름 → (side, 저장값, 실현 손익). naive 두 행은 시간대 없는 옛 저장값(UTC)이다.
_ROWS: dict[str, tuple[str, str, float]] = {
    "a-kst-1127-0830": ("sell", _kst(2026, 11, 27, 8, 30), 10.0),
    "b-kst-1127-2359": ("sell", _utc(2026, 11, 27, 14, 59, 59, 999_000), 20.0),
    "c-kst-1128-0000": ("sell", _utc(2026, 11, 27, 15), -5.0),
    "d-kst-1129-sun-2330": ("sell", _kst(2026, 11, 29, 23, 30), 1.0),
    "e-kst-1130-mon-0830": ("sell", _kst(2026, 11, 30, 8, 30), 2.0),
    "f-kst-1201-0830": ("sell", _kst(2026, 12, 1, 8, 30), 3.0),
    "n1-naive-kst-1127-0830": ("sell", "2026-11-26 23:30:00", 100.0),
    "n2-naive-kst-1127-2330": ("sell", "2026-11-27 14:30:00", 200.0),
}


async def _insert(
    db: Database, trade_id: str, side: str, ts: str, pnl: float, account_id: str = ACCT
) -> None:
    await db.execute(
        """INSERT INTO trades
           (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
            status, timestamp, account_id)
           VALUES (?, ?, ?, ?, ?, 1, 1000, 'filled', ?, ?)""",
        (trade_id, BOT, STRATEGY_ID, SYMBOL, side, ts, account_id),
    )
    if side == "sell":
        await db.execute(
            """INSERT INTO position_history
               (bot_id, symbol, action, quantity, price, pnl, timestamp,
                account_id, trade_id)
               VALUES (?, ?, 'sell', 1, 1000, ?, ?, ?, ?)""",
            (BOT, SYMBOL, pnl, ts, account_id, trade_id),
        )


@pytest.fixture(params=["UTC", "America/New_York", "Asia/Seoul"])
def host_tz(request: pytest.FixtureRequest) -> Iterator[str]:
    saved = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    _time.tzset()
    try:
        yield request.param
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        _time.tzset()


@pytest.fixture
async def db(tmp_path: Path) -> Any:
    database = Database(str(tmp_path / "kst.db"))
    await database.connect()
    await database.execute_script(TRADE_SCHEMA)
    await database.execute_script(POSITION_SCHEMA)
    try:
        yield database
    finally:
        await database.close()


async def _seed_rows(db: Database) -> None:
    for trade_id, (side, ts, pnl) in _ROWS.items():
        await _insert(db, trade_id, side, ts, pnl)


async def test_daily_summary_groups_by_kst_date(db: Database, host_tz: str) -> None:
    await _seed_rows(db)

    days = await PerformanceTracker(db).get_daily_summary()

    assert [(d.date, d.trade_count, d.realized_pnl) for d in days] == [
        ("2026-11-27", 4, pytest.approx(330.0)),
        ("2026-11-28", 1, pytest.approx(-5.0)),
        ("2026-11-29", 1, pytest.approx(1.0)),
        ("2026-11-30", 1, pytest.approx(2.0)),
        ("2026-12-01", 1, pytest.approx(3.0)),
    ]


@pytest.mark.parametrize(
    ("day", "expected"),
    [("2026-11-27", ("2026-11-27", 4)), ("2026-11-28", ("2026-11-28", 1))],
)
async def test_daily_summary_date_filter_is_the_kst_day(
    db: Database, host_tz: str, day: str, expected: tuple[str, int]
) -> None:
    await _seed_rows(db)

    days = await PerformanceTracker(db).get_daily_summary(start_date=day, end_date=day)

    assert [(d.date, d.trade_count) for d in days] == [expected]


async def test_weekly_summary_weeks_start_on_kst_monday(
    db: Database, host_tz: str
) -> None:
    await _seed_rows(db)

    weeks = await PerformanceTracker(db).get_weekly_summary()

    assert [(w.week_start, w.week_end, w.trade_count) for w in weeks] == [
        ("2026-11-23", "2026-11-29", 6),
        ("2026-11-30", "2026-12-06", 2),
    ]


async def test_monthly_summary_months_are_kst(db: Database, host_tz: str) -> None:
    await _seed_rows(db)

    months = await PerformanceTracker(db).get_monthly_summary()

    assert [(m.year, m.month, m.trade_count) for m in months] == [
        (2026, 11, 7),
        (2026, 12, 1),
    ]


async def test_monthly_year_filter_is_the_kst_year(db: Database, host_tz: str) -> None:
    await _insert(db, "g-kst-1231-2330", "sell", _kst(2026, 12, 31, 23, 30), 1.0)
    await _insert(db, "h-kst-0101-0830", "sell", _kst(2027, 1, 1, 8, 30), 2.0)
    tracker = PerformanceTracker(db)

    in_2027 = await tracker.get_monthly_summary(year=2027)
    in_2026 = await tracker.get_monthly_summary(year=2026)

    assert [(m.year, m.month, m.trade_count) for m in in_2027] == [(2027, 1, 1)]
    assert [(m.year, m.month, m.trade_count) for m in in_2026] == [(2026, 12, 1)]


_SAME_KST_DAY: dict[str, tuple[str, str]] = {
    "x-buy-kst-0030": ("buy", _kst(2026, 11, 27, 0, 30)),
    "y-sell-kst-0830": ("sell", _kst(2026, 11, 27, 8, 30)),
    "z-sell-kst-1000": ("sell", _kst(2026, 11, 27, 10)),
    "n1-naive-kst-0830": ("sell", "2026-11-26 23:30:00"),
    "n2-naive-kst-2330": ("sell", "2026-11-27 14:30:00"),
}


async def test_active_days_counts_kst_days(db: Database, host_tz: str) -> None:
    for trade_id, (side, ts) in _SAME_KST_DAY.items():
        await _insert(db, trade_id, side, ts, 1.0)

    metrics = await PerformanceTracker(db).calculate(account_id=ACCT)

    assert metrics.active_days == 1


class _Trades:
    def __init__(self, records: list[TradeRecord]) -> None:
        self._records = records

    async def get_trades(self, **_: Any) -> list[TradeRecord]:
        return list(self._records)


class _Bots:
    def get_bot(self, bot_id: str) -> Any:
        return SimpleNamespace(config=SimpleNamespace(account_id=ACCT))


async def test_equity_curve_dates_are_kst(host_tz: str) -> None:
    records = [
        TradeRecord(
            trade_id=trade_id,
            bot_id=BOT,
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            side=side,
            quantity=1.0,
            price=1000.0,
            status=TradeStatus.FILLED,
            timestamp=datetime.fromisoformat(ts),
            account_id=ACCT,
        )
        for trade_id, (side, ts) in _SAME_KST_DAY.items()
    ]
    feedback = PerformanceFeedback(_Trades(records), _Bots())  # type: ignore[arg-type]

    curve = await feedback.get_equity_curve(BOT, initial_balance=0.0, zone=KST)

    assert curve == [{"date": "2026-11-27", "value": 3000.0}]


# ── CLI 네 명령 ──────────────────────────────────────────────────────────

_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)

_CLI_ROWS: dict[str, str] = {
    "p1-kst-1126-2359": _utc(2026, 11, 26, 14, 59, 59, 999_000),
    "p2-kst-1127-0000": _utc(2026, 11, 26, 15),
    "a-kst-1127-0830": _kst(2026, 11, 27, 8, 30),
    "b-kst-1127-2359": _utc(2026, 11, 27, 14, 59, 59, 999_000),
    "c-kst-1128-0000": _utc(2026, 11, 27, 15),
    "e-kst-1130-mon-0830": _kst(2026, 11, 30, 8, 30),
    "h-kst-0101-0830": _kst(2027, 1, 1, 8, 30),
}


async def _seed_cli_db(path: str) -> None:
    database = Database(path)
    await database.connect()
    try:
        await database.execute_script(TRADE_SCHEMA)
        await database.execute_script(POSITION_SCHEMA)
        await database.execute_script(ACCOUNTS_SCHEMA)
        await database.execute(
            "INSERT INTO accounts (account_id, name, exchange, currency, broker_type)"
            " VALUES (?, 'test', 'TEST', 'KRW', 'test')",
            (ACCT,),
        )
        registry = StrategyRegistry(database)
        await registry.initialize()
        await registry.register(
            Path("kst.py"),
            StrategyMeta(
                name=STRATEGY_NAME,
                version="1.0.0",
                description="d",
                author_name="a",
                author_id="a",
                symbols=[SYMBOL],
                timeframe="1d",
                exchange="KRX",
            ),
        )
        for trade_id, ts in _CLI_ROWS.items():
            await _insert(database, trade_id, "sell", ts, 1.0)
    finally:
        await database.close()


@pytest.fixture
def config_dir(tmp_path: Path) -> str:
    (tmp_path / "db").mkdir()
    asyncio.run(_seed_cli_db(str(tmp_path / "db" / "ante.db")))
    return str(tmp_path)


def _invoke(config_dir: str, *args: str) -> dict[str, Any]:
    def _set_member(ctx: Any) -> None:
        ctx.ensure_object(dict)
        ctx.obj["member"] = _MASTER

    runner = (
        CliRunner(mix_stderr=False)
        if "mix_stderr" in inspect.signature(CliRunner).parameters
        else CliRunner()
    )
    with (
        patch("ante.cli.main.authenticate_member", side_effect=_set_member),
        patch("ante.cli.middleware._run_authenticate"),
    ):
        result = runner.invoke(
            cli, ["--config-dir", config_dir, "--format", "json", *args]
        )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)["data"]


def test_cli_trade_list_same_day_is_the_kst_day(config_dir: str) -> None:
    data = _invoke(
        config_dir, "trade", "list", "--from", "2026-11-27", "--to", "2026-11-27"
    )

    assert sorted(t["trade_id"] for t in data["trades"]) == [
        "a-kst-1127-0830",
        "b-kst-1127-2359",
        "p2-kst-1127-0000",
    ]


def test_cli_report_performance_daily_and_year_are_kst(config_dir: str) -> None:
    daily = _invoke(
        config_dir,
        "report",
        "performance",
        "--start",
        "2026-11-27",
        "--end",
        "2026-11-27",
    )
    monthly = _invoke(
        config_dir, "report", "performance", "--period", "monthly", "--year", "2027"
    )

    assert [(s["date"], s["trade_count"]) for s in daily["summaries"]] == [
        ("2026-11-27", 3)
    ]
    assert [
        (s["year"], s["month"], s["trade_count"]) for s in monthly["summaries"]
    ] == [(2027, 1, 1)]


def test_cli_strategy_summary_weeks_are_kst(config_dir: str) -> None:
    data = _invoke(config_dir, "strategy", "summary", STRATEGY_ID, "--period", "weekly")

    assert [(w["week_start"], w["trade_count"]) for w in data["items"]] == [
        ("2026-11-23", 5),
        ("2026-11-30", 1),
        ("2026-12-28", 1),
    ]


def test_cli_strategy_performance_active_days_are_kst(config_dir: str) -> None:
    data = _invoke(
        config_dir, "strategy", "performance", STRATEGY_NAME, "--account-id", ACCT
    )

    assert data["metrics"]["active_days"] == 5
