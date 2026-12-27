"""집계와 조회의 하루의 테스트가 함께 쓰는 틀 (#3916).

``OLD_*`` 와 ``old_*`` 는 고치기 전의 SQL과 산식을 글자 그대로 옮긴 사본이다(고정된
아홉 시간의 차이). DB는 실제 SQLite이고 CLI는 인증만 가짜다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import itertools
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner, Result

from ante.account.service import _CREATE_TABLE_SQL as ACCOUNTS_SCHEMA
from ante.cli.main import cli
from ante.core.database import Database
from ante.core.sharpe import daily_sharpe_ratio
from ante.eventbus import EventBus
from ante.member.models import Member, MemberRole, MemberType
from ante.trade.performance import PerformanceTracker
from ante.trade.position import POSITION_SCHEMA
from ante.trade.recorder import TRADE_SCHEMA
from ante.treasury.treasury import Treasury
from tests.unit._account_day import BROKEN, NEW_YORK, SEOUL, account, store

AUCKLAND = "Pacific/Auckland"
KST = timezone(timedelta(hours=9))
BOTS, STRATEGIES = ("bot-1", "bot-2"), ("s1", "s2", "s3")

# ── 고치기 전의 SQL ──

_OLD_JOIN = """LEFT JOIN position_history ph
                ON ph.trade_id = CAST(t.trade_id AS TEXT)
                AND ph.action = 'sell'"""
_OLD_TOTALS = """COALESCE(SUM(ph.pnl), 0.0) AS realized_pnl,
                COUNT(*) AS trade_count,
                SUM(CASE WHEN ph.pnl > 0 THEN 1 ELSE 0 END) AS win_count"""
OLD_SQL = {
    "daily": f"""
            SELECT
                date(t.timestamp, '+9 hours') AS trade_date,
                {_OLD_TOTALS}
            FROM trades t
            {_OLD_JOIN}
            WHERE {{where}}
            GROUP BY trade_date
            ORDER BY trade_date ASC
        """,
    "weekly": f"""
            SELECT
                date(t.timestamp, '+9 hours', 'weekday 0', '-6 days') AS week_start,
                date(t.timestamp, '+9 hours', 'weekday 0') AS week_end,
                {_OLD_TOTALS}
            FROM trades t
            {_OLD_JOIN}
            WHERE {{where}}
            GROUP BY week_start
            ORDER BY week_start ASC
        """,
    "monthly": f"""
            SELECT
                CAST(strftime('%Y', t.timestamp, '+9 hours') AS INTEGER) AS yr,
                CAST(strftime('%m', t.timestamp, '+9 hours') AS INTEGER) AS mo,
                {_OLD_TOTALS}
            FROM trades t
            {_OLD_JOIN}
            WHERE {{where}}
            GROUP BY yr, mo
            ORDER BY yr ASC, mo ASC
        """,
}


async def old_summary(db: Database, kind: str, **given: Any) -> list[tuple[str, ...]]:
    """옛 SQL의 행. 칸마다 값의 ``repr`` 이다."""
    conditions, params = ["t.status = ?", "t.side = 'sell'"], ["filled"]
    for column in ("bot_id", "account_id", "strategy_id"):
        if given.get(column):
            conditions.append(f"t.{column} = ?")
            params.append(given[column])
    if given.get("start_date"):
        conditions.append("date(t.timestamp, '+9 hours') >= ?")
        params.append(given["start_date"])
    if given.get("end_date"):
        conditions.append("date(t.timestamp, '+9 hours') <= ?")
        params.append(given["end_date"])
    if given.get("year"):
        conditions.append("strftime('%Y', t.timestamp, '+9 hours') = ?")
        params.append(str(given["year"]))
    sql = OLD_SQL[kind].format(where=" AND ".join(conditions))
    out = []
    for row in await db.fetch_all(sql, tuple(params)):
        *days, pnl, count, wins = row.values()
        out.append(tuple(map(repr, (*days, float(pnl), count, wins / count))))
    return out


async def new_summary(db: Database, kind: str, **given: Any) -> list[tuple[str, ...]]:
    """지금의 요약의 행을 같은 꼴로. 옛 SQL에 없던 통화는 뺀다."""
    tracker = PerformanceTracker(db)
    rows = await getattr(tracker, f"get_{kind}_summary")(**given)
    out = []
    for row in rows:
        values = dataclasses.asdict(row)
        values.pop("currency", None)
        tail = [values.pop(k) for k in ("realized_pnl", "trade_count", "win_rate")]
        out.append(tuple(map(repr, (*values.values(), *tail))))
    return out


def old_day(moment: datetime) -> date:
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return aware.astimezone(KST).date()


def old_from(day: str) -> str:
    start = datetime.combine(date.fromisoformat(day), time.min, tzinfo=KST)
    return start.astimezone(UTC).isoformat()


def old_to(day: str) -> str:
    end = datetime.combine(date.fromisoformat(day), time.max, tzinfo=KST)
    return end.astimezone(UTC).isoformat()


def old_sharpe(sells: list[tuple[datetime, float]], capital: float) -> float | None:
    """매도만 있는 거래의 샤프 비율."""
    by_day: dict[date, float] = {}
    for moment, pnl in sells:
        day = old_day(moment)
        by_day[day] = by_day.get(day, 0.0) + pnl
    equities, cumulative = [capital], 0.0
    day, last = min(by_day), max(by_day)
    while day <= last:
        if day.weekday() < 5 or day in by_day:
            cumulative += by_day.get(day, 0.0)
            equities.append(capital + cumulative)
        day += timedelta(days=1)
    return daily_sharpe_ratio(equities)


def old_trade_query(
    *,
    account_id: str | None = None,
    bot_id: str | None = None,
    strategy_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    limit: int = 50,
) -> tuple[str, tuple[Any, ...]]:
    """``trade list`` 가 내던 SQL과 인자."""
    conditions = [
        "account_id IS NOT NULL AND account_id != '' AND account_id NOT IN (?)"
    ]
    params: list[Any] = ["default"]
    for column, value in (
        ("account_id", account_id),
        ("bot_id", bot_id),
        ("strategy_id", strategy_id),
    ):
        if value:
            conditions.append(f"{column} = ?")
            params.append(value)
    if start:
        conditions.append("timestamp >= ?")
        params.append(old_from(start))
    if end:
        conditions.append("timestamp <= ?")
        params.append(old_to(end))
    where = " AND ".join(conditions)
    sql = f"""SELECT * FROM trades
                    WHERE {where}
                    ORDER BY timestamp DESC
                    LIMIT ? OFFSET ?"""
    return sql, (*params, limit, 0)


# ── 저장 ──


@asynccontextmanager
async def opened(path: Path, *, accounts: bool = True) -> AsyncIterator[Database]:
    db = Database(str(path))
    await db.connect()
    try:
        for schema in (TRADE_SCHEMA, POSITION_SCHEMA):
            await db.execute_script(schema)
        if accounts:
            await db.execute_script(ACCOUNTS_SCHEMA)
        yield db
    finally:
        await db.close()


async def add_account(
    db: Database,
    account_id: str,
    broker_type: str = "test",
    zone: str = SEOUL,
    *,
    deleted: bool = False,
) -> None:
    given = account("test" if broker_type == "test" else broker_type, zone)
    await store(db, dataclasses.replace(given, account_id=account_id))
    if deleted:
        await db.execute(
            "UPDATE accounts SET status = 'deleted' WHERE account_id = ?", (account_id,)
        )


@dataclasses.dataclass(frozen=True)
class Sale:
    """매도 하나. ``pnl`` 이 없으면 이력 행을 넣지 않는다."""

    at: str | None
    account_id: str = "seoul"
    pnl: float | None = 1.0
    bot_id: str = BOTS[0]
    strategy_id: str = STRATEGIES[0]
    trade_id: str = ""


_numbers = itertools.count(1)


async def sell(db: Database, sales: Iterable[Sale]) -> None:
    """한 트랜잭션으로 넣는다."""
    async with db.transaction():
        for sale in sales:
            trade_id = sale.trade_id or f"00000000-0000-4000-8000-{next(_numbers):012d}"
            await db.execute(
                "INSERT INTO trades (trade_id, bot_id, strategy_id, symbol, side, "
                "quantity, price, status, timestamp, account_id) "
                "VALUES (?, ?, ?, '000001', 'sell', 1, 1000, 'filled', ?, ?)",
                (trade_id, sale.bot_id, sale.strategy_id, sale.at, sale.account_id),
            )
            if sale.pnl is not None:
                await db.execute(
                    "INSERT INTO position_history (bot_id, symbol, action, quantity, "
                    "price, pnl, timestamp, account_id, trade_id) "
                    "VALUES (?, '000001', 'sell', 1, 1000, ?, ?, ?, ?)",
                    (sale.bot_id, sale.pnl, sale.at, sale.account_id, trade_id),
                )


async def snapshots(db: Database, account_id: str, *days: str) -> None:
    """날짜마다 스냅샷 하나. 총 자산은 날짜의 일(日)로 가른다."""
    await Treasury(db, EventBus(), account_id=account_id).initialize()
    for day in days:
        await db.execute(
            "INSERT INTO treasury_daily_snapshots "
            "(account_id, snapshot_date, total_asset, daily_pnl, created_at) "
            "VALUES (?, ?, ?, 10.0, '2026-01-01 00:00:00')",
            (account_id, day, 1000.0 + int(day[-2:])),
        )


# ── CLI ──

MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)


def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "db").mkdir(exist_ok=True)
    return tmp_path


def seeded(tmp_path: Path, seed: Any, **options: Any) -> Path:
    """설정 디렉터리를 만들고 ``seed(db)`` 로 그 DB를 채운다."""

    async def _run() -> None:
        async with opened(config_dir(tmp_path) / "db" / "ante.db", **options) as db:
            await seed(db)

    asyncio.run(_run())
    return tmp_path


def ante(where: Path, *args: str, mode: str = "json") -> Result:
    """CLI 하나를 이 프로세스에서 부른다. 표준 출력과 표준 오류를 나눈다."""

    def _set_member(ctx: Any) -> None:
        ctx.ensure_object(dict)
        ctx.obj["member"] = MASTER

    split = "mix_stderr" in inspect.signature(CliRunner).parameters
    runner = CliRunner(mix_stderr=False) if split else CliRunner()
    with (
        patch("ante.cli.main.authenticate_member", side_effect=_set_member),
        patch("ante.cli.middleware._run_authenticate"),
    ):
        return runner.invoke(cli, ["--config-dir", str(where), "--format", mode, *args])


class Queries:
    """실제 조회를 지나며 넘어간 SQL과 인자를 적는다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[tuple[str, tuple[Any, ...]]] = []
        real = Database.fetch_all

        async def fetch_all(
            db: Database, sql: str, params: tuple[Any, ...] = (), **more: Any
        ) -> list[dict[str, Any]]:
            self.asked.append((sql, params))
            return await real(db, sql, params, **more)

        monkeypatch.setattr(Database, "fetch_all", fetch_all)

    def of(self, table: str) -> list[tuple[str, tuple[Any, ...]]]:
        """그 표를 읽은 것만 꺼내고 비운다."""
        found = [q for q in self.asked if f"FROM {table}\n" in q[0]]
        self.asked.clear()
        return found


MISMATCHED = {
    "ny": NEW_YORK,
    "rok": "ROK",
    "broken": BROKEN,
    "blank": "",
}
"어긋난 채 저장된 국내 계좌의 이름과 시간대."


async def add_mismatched(db: Database) -> list[str]:
    """시간대 넷을 도는 계좌와 삭제한 계좌로 하나씩."""
    names = []
    for (name, zone), deleted in itertools.product(MISMATCHED.items(), (False, True)):
        account_id = f"{name}-{'gone' if deleted else 'live'}"
        await add_account(db, account_id, "kis-domestic", zone, deleted=deleted)
        names.append(account_id)
    return names
