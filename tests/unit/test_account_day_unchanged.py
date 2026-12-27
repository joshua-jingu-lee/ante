"""집계와 조회의 하루를 옮겨도 국내의 결과는 그대로다 (#3916).

스펙: ``docs/specs/core/core.md`` 「계좌의 하루」. 이 파일의 칸은 고치기 전의 코드에서도
초록이다. 옛 SQL의 사본은 같은 연결에서 돌려 행의 차례와 값의 ``repr`` 을 견준다. 하루의
마지막 1밀리초(``.9995`` 부터)는 SQLite의 빌드에 따라 옛 답이 달라 여기에 넣지 않는다.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ante.account.service import AccountService
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core.database import Database
from ante.trade.performance import PerformanceTracker
from ante.treasury.treasury import Treasury
from tests.unit._account_day import BROKEN, SEOUL
from tests.unit._account_day_totals import (
    BOTS,
    KST,
    STRATEGIES,
    Queries,
    Sale,
    add_account,
    add_mismatched,
    ante,
    new_summary,
    old_day,
    old_sharpe,
    old_summary,
    old_trade_query,
    opened,
    seeded,
    sell,
    snapshots,
)

DAYS = ("2026-11-27", "2026-11-30", "2026-12-01", "2027-01-01", "2028-02-29")
"한국의 자정으로 시작하는 날: 평일, 일요일의 다음 날, 달의 첫날, 해의 첫날, 윤일."
AROUND = (
    timedelta(seconds=-1),
    timedelta(milliseconds=-1),
    timedelta(0),
    timedelta(microseconds=1),
    timedelta(hours=12),
)
PNLS = (0.1, 1e16, -1e16, 0.0, -3.7, None, 0.2, 1e-3, 7.0)
"더하는 차례가 바뀌면 끝자리가 달라지는 값, 0, 음수, 이력 행이 없는 매도."
ACCOUNTS = ("seoul", "rok", "broken", "gone", "norow")
MIDNIGHT = datetime(2026, 11, 26, 15, tzinfo=UTC)
"한국의 11월 27일의 자정."
UNREAD = "2026-11-27 24:61:00"


def stored_forms(moment: datetime) -> list[str]:
    """UTC의 ISO 글과, 시간대 없는 글 둘(초보다 아래가 있으면 그것도 적는다)."""
    bare = moment.replace(tzinfo=None)
    return [moment.isoformat(), bare.isoformat(), bare.isoformat(" ")]


def domestic_sales() -> list[Sale]:
    moments = [
        datetime.fromisoformat(day).replace(tzinfo=KST).astimezone(UTC) + around
        for day, around in itertools.product(DAYS, AROUND)
    ]
    texts = [text for moment in moments for text in stored_forms(moment)]
    return [
        Sale(
            text,
            ACCOUNTS[n % len(ACCOUNTS)],
            PNLS[n % len(PNLS)],
            BOTS[n % len(BOTS)],
            STRATEGIES[n % len(STRATEGIES)],
        )
        for n, text in enumerate(texts * 3)
    ]


async def seed_domestic(db: Database, *, accounts: bool = True) -> None:
    if accounts:
        await add_account(db, "seoul", "test", SEOUL)
        await add_account(db, "rok", "test", "ROK")
        await add_account(db, "broken", "test", BROKEN)
        await add_account(db, "gone", "test", SEOUL, deleted=True)
    await sell(db, domestic_sales())


@pytest.fixture(params=[True, False], ids=["accounts", "no-accounts-table"])
async def domestic(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[Database]:
    async with opened(tmp_path / "d.db", accounts=request.param) as db:
        await seed_domestic(db, accounts=request.param)
        yield db


def filters() -> list[dict[str, Any]]:
    out = []
    for account_id, bot_id, strategy_id in itertools.product(
        (None, *ACCOUNTS), (None, BOTS[0]), (None, STRATEGIES[1])
    ):
        out.append(
            {"account_id": account_id, "bot_id": bot_id, "strategy_id": strategy_id}
        )
    return out


PERIODS = [
    (start, end)
    for start in (None, "2026-11-26", "2026-11-30", "2027-01-01")
    for end in (None, "2026-11-27", "2026-12-31", "2028-02-29")
]


class TestSummariesAreTheOldOnes:
    async def test_daily_and_monthly_and_weekly(self, domestic: Database) -> None:
        seen = 0
        for given in filters():
            for start, end in PERIODS:
                asked = {**given, "start_date": start, "end_date": end}
                old = await old_summary(domestic, "daily", **asked)
                assert await new_summary(domestic, "daily", **asked) == old, asked
                seen += len(old)
            old = await old_summary(domestic, "weekly", **given)
            assert await new_summary(domestic, "weekly", **given) == old, given
            for year in (None, 2026, 2027, 2028, 2031):
                asked = {**given, "year": year}
                old = await old_summary(domestic, "monthly", **asked)
                assert await new_summary(domestic, "monthly", **asked) == old, asked
        assert seen > 500

    async def test_a_time_that_is_empty_or_unreadable(self, domestic: Database) -> None:
        """시각이 없거나 읽을 수 없는 행은 날짜가 없는 묶음 하나다."""
        await sell(
            domestic,
            [Sale(None, "seoul", 0.3), Sale("", "norow", 5.0), Sale(UNREAD, "rok")],
        )
        for kind in ("daily", "weekly"):
            old = await old_summary(domestic, kind)
            assert old[0][0] == "None"
            assert old[0][-2] == "3"
            assert await new_summary(domestic, kind) == old
        for start, end in PERIODS[1:]:
            asked = {"start_date": start, "end_date": end}
            old = await old_summary(domestic, "daily", **asked)
            assert await new_summary(domestic, "daily", **asked) == old

    async def test_a_monthly_summary_of_an_empty_time_still_raises(
        self, domestic: Database
    ) -> None:
        await sell(domestic, [Sale(None)])
        with pytest.raises(TypeError):
            await PerformanceTracker(domestic).get_monthly_summary()


def moments_of(account_id: str, count: int = 40) -> list[Sale]:
    """한국과 뉴욕의 자정의 앞뒤에 낀 매도."""
    first = datetime(2026, 11, 26, 14, 59, 59, tzinfo=UTC)
    return [
        Sale(
            (first + timedelta(hours=7 * n, seconds=n % 3)).isoformat(),
            account_id,
            float((n * 37) % 11 - 5),
        )
        for n in range(count)
    ]


async def seed_mismatched(db: Database) -> list[str]:
    names = await add_mismatched(db)
    for name in names:
        await sell(db, moments_of(name))
        await sell(db, [Sale(None, name)])
    return names


NAMES = [f"{n}-{s}" for n in ("ny", "rok", "broken", "blank") for s in ("live", "gone")]


class TestMismatchedDomesticAccountsAreTheOldOnes:
    async def test_summaries_and_active_days_and_sharpe(self, tmp_path: Path) -> None:
        async with opened(tmp_path / "m.db") as db:
            assert await seed_mismatched(db) == NAMES
            for account_id in (None, *NAMES):
                for start, end in PERIODS:
                    asked = {
                        "account_id": account_id,
                        "start_date": start,
                        "end_date": end,
                    }
                    old = await old_summary(db, "daily", **asked)
                    assert await new_summary(db, "daily", **asked) == old
                given = {"account_id": account_id}
                old = await old_summary(db, "weekly", **given)
                assert await new_summary(db, "weekly", **given) == old
                asked = {**given, "year": 2026}
                old = await old_summary(db, "monthly", **asked)
                assert await new_summary(db, "monthly", **asked) == old
            await db.execute("DELETE FROM trades WHERE timestamp IS NULL")
            for name in NAMES:
                sells = [
                    (datetime.fromisoformat(str(s.at)), s.pnl or 0.0)
                    for s in moments_of(name)
                ]
                metrics = await PerformanceTracker(db).calculate(
                    account_id=name, allocated_budgets={BOTS[0]: 1000.0}
                )
                assert metrics.active_days == len({old_day(at) for at, _ in sells})
                assert metrics.sharpe_ratio is not None
                assert metrics.sharpe_ratio == old_sharpe(sells, 1000.0)

    @pytest.mark.parametrize("account_id", [None, *NAMES])
    def test_the_query_of_the_trade_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account_id: str | None
    ) -> None:
        where = seeded(tmp_path, seed_mismatched)
        same_query(where, Queries(monkeypatch), account_id)

    @pytest.mark.parametrize("account_id", NAMES)
    @pytest.mark.parametrize("manual_clock", [MIDNIGHT], indirect=True)
    def test_the_default_days_of_the_snapshots(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        manual_clock: Any,
        account_id: str,
    ) -> None:
        """한국의 자정이다. 뉴욕은 아직 앞날이다."""
        where = seeded(tmp_path, add_mismatched)
        asked = record_snapshots(monkeypatch)
        chosen = ("--account", account_id)
        for command, given, expected in (
            (("snapshot",), ("--from", "2026-11-27"), ("2026-11-27", "2026-11-27")),
            (("portfolio", "history"), (), ("2026-10-28", "2026-11-27")),
        ):
            result = ante(where, "treasury", *command, *chosen, *given)
            assert result.exit_code == 0, result.output
            assert asked == [expected]
            asked.clear()
        for command in (("snapshot",), ("portfolio", "history")):
            late = ("--from", "2026-11-28")
            result = ante(where, "treasury", *command, *chosen, *late)
            assert (result.exit_code, asked) == (1, [])
            assert json.loads(result.stdout) == {
                "status": "error",
                "code": "INVALID_DATE_RANGE",
                "message": (
                    "시작일(2026-11-28)이(가) 기본 종료일(2026-11-27) 이후입니다."
                ),
            }

    @pytest.mark.parametrize("account_id", [*NAMES, "nowhere"])
    @pytest.mark.parametrize("manual_clock", [MIDNIGHT], indirect=True)
    def test_the_check_of_the_order_history(
        self, tmp_path: Path, manual_clock: Any, account_id: str
    ) -> None:
        """서버가 꺼져 있을 때. 증권사의 어댑터는 가짜다."""
        where = seeded(tmp_path, add_mismatched)
        late = order_history(where, account_id, "--from", "2026-11-28")
        assert late == refused(
            "조회 시작일(2026-11-28)이(가) 기본 조회 종료일(2026-11-27) 이후입니다."
        )
        early = order_history(where, account_id, "--to", "2026-11-19")
        assert early == refused(
            "기본 조회 시작일(2026-11-20)이(가) 조회 종료일(2026-11-19) 이후입니다."
        )
        for option in (("--from", "2026-11-27"), ("--to", "2026-11-20"), ()):
            assert order_history(where, account_id, *option)[::2] == (0, 1)


def refused(message: str) -> tuple[int, str, int]:
    """거부의 (종료 코드, 표준 출력, 증권사를 얻은 수)."""
    body = {"status": "error", "code": "INVALID_DATE_RANGE", "message": message}
    return 1, json.dumps(body) + "\n", 0


def order_history(where: Path, account_id: str, *args: str) -> tuple[int, str, int]:
    adapter = MagicMock()
    adapter.connect = AsyncMock()
    adapter.disconnect = AsyncMock()
    adapter.get_order_history = AsyncMock(return_value=[])
    down = AsyncMock(side_effect=IPCServerNotRunningError("down"))
    with (
        patch("ante.cli.commands.broker._ipc_broker_command", new=down),
        patch.object(
            AccountService, "get_broker", new=AsyncMock(return_value=adapter)
        ) as get_broker,
    ):
        given = ("order-history", "--account", account_id, *args)
        result = ante(where, "broker", *given)
    return result.exit_code, result.stdout, get_broker.await_count


def record_snapshots(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    asked: list[tuple[str, str]] = []

    async def get_snapshots(_: Treasury, start: str, end: str) -> list[Any]:
        asked.append((start, end))
        return []

    monkeypatch.setattr(Treasury, "get_snapshots", get_snapshots)
    return asked


def same_query(where: Path, queries: Queries, account_id: str | None) -> None:
    """``trade list`` 가 낸 SQL과 인자가 옛 것과 글자까지 같다."""
    chosen = ["--account", account_id] if account_id else []
    for start, end in PERIODS:
        args = [*chosen]
        args += ["--from", start] if start else []
        args += ["--to", end] if end else []
        if start and end and start > end:
            continue
        result = ante(where, "trade", "list", *args)
        assert result.exit_code == 0, result.output
        old = old_trade_query(account_id=account_id, start=start, end=end)
        assert queries.of("trades") == [old]


class TestTradeListIsTheOldOne:
    @pytest.mark.parametrize("accounts", [True, False])
    def test_the_query_of_every_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accounts: bool
    ) -> None:
        async def seed(db: Database) -> None:
            await seed_domestic(db, accounts=accounts)

        where = seeded(tmp_path, seed, accounts=accounts)
        queries = Queries(monkeypatch)
        for account_id in (None, *ACCOUNTS):
            same_query(where, queries, account_id)

    def test_the_limit_and_the_order_of_the_same_time(self, tmp_path: Path) -> None:
        """같은 시각의 행의 차례와 ``--limit`` 이 자르는 자리도 옛 SQL과 같다."""
        same = "2026-11-27T03:00:00+00:00"
        later = "2026-11-28T03:00:00+00:00"
        rows = [Sale(same, name) for name in ("seoul", "norow", "gone") * 3]

        async def seed(db: Database) -> None:
            await seed_domestic(db)
            await sell(db, [*rows, *(Sale(later) for _ in range(9))])

        where = seeded(tmp_path, seed)
        for limit in (1, 4, 100):
            args = ("--from", "2026-11-27", "--to", "2026-11-27", "--limit", f"{limit}")
            data = json.loads(ante(where, "trade", "list", *args).stdout)["data"]
            old = old_trade_query(start="2026-11-27", end="2026-11-27", limit=limit)

            async def ask(db: Database, old: Any = old) -> list[str]:
                return [row["trade_id"] for row in await db.fetch_all(*old)]

            assert [t["trade_id"] for t in data["trades"]] == read(where, ask)


def read(where: Path, ask: Any) -> Any:
    out: list[Any] = []

    async def seed(db: Database) -> None:
        out.append(await ask(db))

    seeded(where, seed)
    return out[0]


# ── 날짜의 끝값과 시각이 없는 행 ──

IDS = {
    "old": "00000000-0000-4000-9000-000000000001",
    "new": "00000000-0000-4000-9000-000000000002",
    "none": "00000000-0000-4000-9000-000000000003",
}
OVERFLOW = {
    "status": "error",
    "code": "EXECUTION_ERROR",
    "message": "date value out of range",
}


@pytest.fixture
def edges(tmp_path: Path) -> Path:
    async def seed(db: Database) -> None:
        await add_account(db, "seoul")
        await sell(
            db,
            [
                Sale("2020-01-02T03:04:05+00:00", trade_id=IDS["old"]),
                Sale("2026-11-27T03:00:00+00:00", trade_id=IDS["new"]),
                Sale(None, trade_id=IDS["none"]),
            ],
        )

    return seeded(tmp_path, seed)


@pytest.mark.parametrize("chosen", [(), ("--account", "seoul")], ids=["all", "one"])
class TestTheEdgesOfTheDates:
    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            ((), ["new", "old", "none"]),
            (("--from", "9999-12-31"), []),
            (("--to", "9999-12-31"), ["new", "old"]),
            (("--to", "0001-01-01"), []),
            (("--from", "2000-01-01"), ["new", "old"]),
            (("--from", "2000-01-01", "--to", "9999-12-31"), ["new", "old"]),
            (("--from", "9999-12-31", "--to", "9999-12-31"), []),
            (("--from", "9999-12-30", "--to", "9999-12-30"), []),
        ],
    )
    def test_the_trades(
        self,
        edges: Path,
        chosen: tuple[str, ...],
        args: tuple[str, ...],
        expected: list[str],
    ) -> None:
        result = ante(edges, "trade", "list", *chosen, *args)
        assert result.exit_code == 0, result.output
        trades = json.loads(result.stdout)["data"]["trades"]
        assert [t["trade_id"] for t in trades] == [IDS[name] for name in expected]

    @pytest.mark.parametrize("end", [None, "0001-01-01", "9999-12-31"])
    def test_the_first_day_is_out_of_range(
        self, edges: Path, chosen: tuple[str, ...], end: str | None
    ) -> None:
        """한국의 첫날의 자정은 UTC로 적을 수 없다."""
        args = ["--from", "0001-01-01", *(["--to", end] if end else [])]
        result = ante(edges, "trade", "list", *chosen, *args)
        assert result.exit_code == 1
        assert json.loads(result.stdout) == OVERFLOW


# ── 출력의 바이트 ──


async def seed_output(db: Database) -> None:
    await add_account(db, "seoul", "kis-domestic")
    await add_account(db, "other")
    await sell(
        db,
        [
            Sale("2026-11-27T14:59:59.999+00:00", "seoul", 10.5, trade_id=IDS["old"]),
            Sale("2026-11-27T15:00:00+00:00", "other", -3.25, trade_id=IDS["new"]),
            Sale("2026-12-31 15:00:00", "seoul", None, trade_id=IDS["none"]),
        ],
    )
    await snapshots(db, "seoul", "2026-11-26", "2026-11-27", "2026-11-28")
    await snapshots(db, "other", "2026-11-27")


OUTPUT: dict[tuple[str, ...], tuple[str, str]] = {
    ("report", "performance"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "period": "daily",\n'
            '    "summaries": [\n'
            "      {\n"
            '        "date": "2026-11-27",\n'
            '        "realized_pnl": 10.5,\n'
            '        "trade_count": 1,\n'
            '        "win_rate": 1.0,\n'
            '        "currency": "KRW"\n'
            "      },\n"
            "      {\n"
            '        "date": "2026-11-28",\n'
            '        "realized_pnl": -3.25,\n'
            '        "trade_count": 1,\n'
            '        "win_rate": 0.0,\n'
            '        "currency": "KRW"\n'
            "      },\n"
            "      {\n"
            '        "date": "2027-01-01",\n'
            '        "realized_pnl": 0.0,\n'
            '        "trade_count": 1,\n'
            '        "win_rate": 0.0,\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        (
            "        date | realized_pnl |  trade_count |     win_rate\n"
            "---------------------------------------------------------\n"
            "  2026-11-27 |         10.5 |            1 |          1.0\n"
            "  2026-11-28 |        -3.25 |            1 |          0.0\n"
            "  2027-01-01 |          0.0 |            1 |          0.0\n"
        ),
    ),
    ("report", "performance", "--start", "2026-11-28", "--end", "2027-01-01"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "period": "daily",\n'
            '    "summaries": [\n'
            "      {\n"
            '        "date": "2026-11-28",\n'
            '        "realized_pnl": -3.25,\n'
            '        "trade_count": 1,\n'
            '        "win_rate": 0.0,\n'
            '        "currency": "KRW"\n'
            "      },\n"
            "      {\n"
            '        "date": "2027-01-01",\n'
            '        "realized_pnl": 0.0,\n'
            '        "trade_count": 1,\n'
            '        "win_rate": 0.0,\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        (
            "        date | realized_pnl |  trade_count |     win_rate\n"
            "---------------------------------------------------------\n"
            "  2026-11-28 |        -3.25 |            1 |          0.0\n"
            "  2027-01-01 |          0.0 |            1 |          0.0\n"
        ),
    ),
    ("report", "performance", "--period", "monthly", "--year", "2026"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "period": "monthly",\n'
            '    "summaries": [\n'
            "      {\n"
            '        "year": 2026,\n'
            '        "month": 11,\n'
            '        "realized_pnl": 7.25,\n'
            '        "trade_count": 2,\n'
            '        "win_rate": 0.5,\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        (
            "        year |        month | realized_pnl |  trade_count |     win_"
            "rate\n"
            "--------------------------------------------------------------------"
            "----\n"
            "        2026 |           11 |         7.25 |            2 |         "
            " 0.5\n"
        ),
    ),
    ("trade", "list", "--from", "2026-11-27", "--to", "2026-11-28"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "trades": [\n'
            "      {\n"
            '        "trade_id": "00000000-0000-4000-9000-000000000002",\n'
            '        "bot_id": "bot-1",\n'
            '        "strategy_id": "s1",\n'
            '        "symbol": "000001",\n'
            '        "side": "sell",\n'
            '        "quantity": 1.0,\n'
            '        "price": 1000.0,\n'
            '        "status": "filled",\n'
            '        "timestamp": "2026-11-27 15:00:00+00:00",\n'
            '        "account_id": "other",\n'
            '        "currency": "KRW"\n'
            "      },\n"
            "      {\n"
            '        "trade_id": "00000000-0000-4000-9000-000000000001",\n'
            '        "bot_id": "bot-1",\n'
            '        "strategy_id": "s1",\n'
            '        "symbol": "000001",\n'
            '        "side": "sell",\n'
            '        "quantity": 1.0,\n'
            '        "price": 1000.0,\n'
            '        "status": "filled",\n'
            '        "timestamp": "2026-11-27 14:59:59.999000+00:00",\n'
            '        "account_id": "seoul",\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        (
            "    trade_id |       bot_id |  strategy_id |       symbol |         "
            "side |     quantity |        price |       status\n"
            "--------------------------------------------------------------------"
            "-------------------------------------------------\n"
            "00000000-0000-4000-9000-000000000002 |        bot-1 |           s1 |"
            "       000001 |         sell |          1.0 |       1000.0 |       f"
            "illed\n"
            "00000000-0000-4000-9000-000000000001 |        bot-1 |           s1 |"
            "       000001 |         sell |          1.0 |       1000.0 |       f"
            "illed\n"
        ),
    ),
    ("trade", "list", "--account", "seoul", "--from", "2026-11-28"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "trades": [\n'
            "      {\n"
            '        "trade_id": "00000000-0000-4000-9000-000000000003",\n'
            '        "bot_id": "bot-1",\n'
            '        "strategy_id": "s1",\n'
            '        "symbol": "000001",\n'
            '        "side": "sell",\n'
            '        "quantity": 1.0,\n'
            '        "price": 1000.0,\n'
            '        "status": "filled",\n'
            '        "timestamp": "2026-12-31 15:00:00",\n'
            '        "account_id": "seoul",\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        (
            "    trade_id |       bot_id |  strategy_id |       symbol |         "
            "side |     quantity |        price |       status\n"
            "--------------------------------------------------------------------"
            "-------------------------------------------------\n"
            "00000000-0000-4000-9000-000000000003 |        bot-1 |           s1 |"
            "       000001 |         sell |          1.0 |       1000.0 |       f"
            "illed\n"
        ),
    ),
    ("treasury", "snapshot", "--account", "seoul", "--from", "2026-11-27"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "snapshots": [\n'
            "      {\n"
            '        "account_id": "seoul",\n'
            '        "snapshot_date": "2026-11-27",\n'
            '        "total_asset": 1027.0,\n'
            '        "ante_eval_amount": 0.0,\n'
            '        "ante_purchase_amount": 0.0,\n'
            '        "unallocated": 0.0,\n'
            '        "account_balance": 0.0,\n'
            '        "total_allocated": 0.0,\n'
            '        "bot_count": 0,\n'
            '        "daily_pnl": 10.0,\n'
            '        "daily_return": 0.0,\n'
            '        "net_trade_amount": 0.0,\n'
            '        "unrealized_pnl": 0.0,\n'
            '        "created_at": "2026-01-01 00:00:00"\n'
            "      }\n"
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        (
            "일별 자산 스냅샷 (2026-11-27 ~ 2026-11-27)\n"
            "            날짜            총 자산           당일 손익        수익률\n"
            "  --------------------------------------------------------\n"
            "    2026-11-27           1,027 +            10 +     0.00%\n"
        ),
    ),
    ("treasury", "portfolio", "history", "--from", "2026-11-27"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "data": [\n'
            "      {\n"
            '        "date": "2026-11-27",\n'
            '        "total_asset": 2054.0,\n'
            '        "daily_pnl": 20.0,\n'
            '        "daily_return": 0.009737098344693282,\n'
            '        "unrealized_pnl": 0.0,\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ],\n"
            '    "start_date": "2026-11-27",\n'
            '    "end_date": "2026-11-27"\n'
            "  }\n"
            "}\n"
        ),
        (
            "        date |  total_asset |    daily_pnl | daily_return\n"
            "---------------------------------------------------------\n"
            "  2026-11-27 |       2054.0 |         20.0 | 0.009737098344693282\n"
        ),
    ),
    ("treasury", "portfolio", "history", "--account", "seoul"): (
        (
            "{\n"
            '  "status": "ok",\n'
            '  "message": "",\n'
            '  "data": {\n'
            '    "data": [\n'
            "      {\n"
            '        "date": "2026-11-26",\n'
            '        "total_asset": 1026.0,\n'
            '        "daily_pnl": 10.0,\n'
            '        "daily_return": 0.009746588693957114,\n'
            '        "unrealized_pnl": 0.0,\n'
            '        "currency": "KRW"\n'
            "      },\n"
            "      {\n"
            '        "date": "2026-11-27",\n'
            '        "total_asset": 1027.0,\n'
            '        "daily_pnl": 10.0,\n'
            '        "daily_return": 0.009737098344693282,\n'
            '        "unrealized_pnl": 0.0,\n'
            '        "currency": "KRW"\n'
            "      }\n"
            "    ],\n"
            '    "start_date": "2026-10-28",\n'
            '    "end_date": "2026-11-27"\n'
            "  }\n"
            "}\n"
        ),
        (
            "        date |  total_asset |    daily_pnl | daily_return\n"
            "---------------------------------------------------------\n"
            "  2026-11-26 |       1026.0 |         10.0 | 0.009746588693957114\n"
            "  2026-11-27 |       1027.0 |         10.0 | 0.009737098344693282\n"
        ),
    ),
}
"고치기 전의 코드에서 얻은 (JSON, text). 행의 ``currency`` 는 #3920이 더했다."


@pytest.mark.parametrize("args", OUTPUT, ids=" ".join)
@pytest.mark.parametrize("manual_clock", [MIDNIGHT], indirect=True)
def test_the_bytes_of_the_output(
    tmp_path: Path, manual_clock: Any, args: tuple[str, ...]
) -> None:
    where = seeded(tmp_path, seed_output)
    for mode, expected in zip(("json", "text"), OUTPUT[args], strict=True):
        result = ante(where, *args, mode=mode)
        assert (result.exit_code, result.stdout, result.stderr) == (0, expected, "")
