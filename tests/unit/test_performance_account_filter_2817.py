"""기간 요약·거래 목록의 선택 옵션 ``--account`` (#2817).

두 계좌의 체결이 섞인 임시 DB로 ``report performance``·``trade list``·
``strategy summary``를 부른다. 옵션이 없으면 모든 계좌를 합치고(지금과 같다),
``--account``를 주면 그 계좌만, 없는 계좌는 빈 결과, 형식이 틀린 값은 형제
명령(``bot list --account``)과 같은 검증 오류다. 주·월 요약 함수의 계좌 조건도
추적기 단위로 확인한다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner, Result

from ante.cli.main import cli
from ante.core.database import Database
from ante.member.models import Member, MemberRole, MemberType
from ante.strategy.registry import STRATEGY_REGISTRY_SCHEMA
from ante.trade.performance import PerformanceTracker
from ante.trade.position import POSITION_SCHEMA
from ante.trade.recorder import TRADE_SCHEMA

_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)

_ROW_KEYS = [
    "trade_id",
    "bot_id",
    "strategy_id",
    "symbol",
    "side",
    "quantity",
    "price",
    "status",
    "timestamp",
    "account_id",
    "currency",
]

_SELLS: list[tuple[str, str, str, float, str]] = [
    ("t-a1", "bot-a", "acc-a", 10_000.0, "2026-03-10T01:00:00+00:00"),
    ("t-a2", "bot-a", "acc-a", -2_000.0, "2026-04-15T01:00:00+00:00"),
    ("t-b1", "bot-b", "acc-b", 5_000.0, "2026-03-10T02:00:00+00:00"),
]


async def _seed(db_path: str) -> None:
    db = Database(db_path)
    await db.connect()
    try:
        await db.execute_script(TRADE_SCHEMA)
        await db.execute_script(POSITION_SCHEMA)
        await db.execute_script(STRATEGY_REGISTRY_SCHEMA)
        await db.execute(
            """INSERT INTO strategies
               (strategy_id, name, version, filepath, registered_at)
               VALUES ('strat-1', 'strat', '1', 'strat.py',
                       '2026-03-01T00:00:00+00:00')"""
        )
        for trade_id, bot_id, account_id, pnl, ts in _SELLS:
            await db.execute(
                """INSERT INTO trades
                   (trade_id, bot_id, strategy_id, symbol, side, quantity, price,
                    status, timestamp, account_id)
                   VALUES (?, ?, 'strat-1', '005930', 'sell', 10, 70000,
                           'filled', ?, ?)""",
                (trade_id, bot_id, ts, account_id),
            )
            await db.execute(
                """INSERT INTO position_history
                   (bot_id, symbol, action, quantity, price, pnl, timestamp,
                    account_id, trade_id)
                   VALUES (?, '005930', 'sell', 10, 70000, ?, ?, ?, ?)""",
                (bot_id, pnl, ts, account_id, trade_id),
            )
    finally:
        await db.close()


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path / "config"))
    path = str(tmp_path / "ante.db")
    asyncio.run(_seed(path))
    return path


@pytest.fixture
def invoke(db_path: str) -> Any:
    def _invoke(*args: str) -> Result:
        def _set_member(ctx: Any) -> None:
            ctx.obj = ctx.obj or {}
            ctx.obj["member"] = _MASTER

        with (
            patch("ante.cli.main.authenticate_member", side_effect=_set_member),
            patch("ante.cli.main.get_db_path", return_value=db_path),
        ):
            return CliRunner().invoke(cli, list(args))

    return _invoke


def _data(result: Result) -> Any:
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "ok"
    return payload["data"]


def _report(invoke: Any, *args: str) -> Any:
    return _data(invoke("--format", "json", "report", "performance", *args))


def _trades(invoke: Any, *args: str) -> Any:
    return _data(invoke("--format", "json", "trade", "list", *args))


def _summary(invoke: Any, period: str, *args: str) -> Any:
    return _data(
        invoke(
            "--format",
            "json",
            "strategy",
            "summary",
            "strat-1",
            "--period",
            period,
            *args,
        )
    )


def _pnl_by(rows: list[dict[str, Any]], key: str) -> dict[Any, tuple[float, int]]:
    return {r[key]: (r["realized_pnl"], r["trade_count"]) for r in rows}


class TestReportPerformance:
    def test_no_option_sums_every_account(self, invoke: Any) -> None:
        data = _report(invoke)
        assert list(data) == ["period", "summaries"]
        assert _pnl_by(data["summaries"], "date") == {
            "2026-03-10": (15_000.0, 2),
            "2026-04-15": (-2_000.0, 1),
        }

    def test_account_narrows_daily(self, invoke: Any) -> None:
        data = _report(invoke, "--account", "acc-b")
        assert list(data) == ["period", "summaries"]
        assert _pnl_by(data["summaries"], "date") == {"2026-03-10": (5_000.0, 1)}

    def test_account_with_daily_range(self, invoke: Any) -> None:
        data = _report(
            invoke, "--account", "acc-a", "--start", "2026-04-01", "--end", "2026-04-30"
        )
        assert _pnl_by(data["summaries"], "date") == {"2026-04-15": (-2_000.0, 1)}

    def test_account_narrows_monthly(self, invoke: Any) -> None:
        data = _report(invoke, "--period", "monthly", "--account", "acc-a")
        got = {(r["year"], r["month"]): r["realized_pnl"] for r in data["summaries"]}
        assert got == {(2026, 3): 10_000.0, (2026, 4): -2_000.0}

    def test_account_with_monthly_year(self, invoke: Any) -> None:
        data = _report(
            invoke, "--period", "monthly", "--year", "2026", "--account", "acc-b"
        )
        got = {(r["year"], r["month"]): r["realized_pnl"] for r in data["summaries"]}
        assert got == {(2026, 3): 5_000.0}

    def test_monthly_no_option_sums_every_account(self, invoke: Any) -> None:
        data = _report(invoke, "--period", "monthly")
        got = {(r["year"], r["month"]): r["realized_pnl"] for r in data["summaries"]}
        assert got == {(2026, 3): 15_000.0, (2026, 4): -2_000.0}

    def test_unknown_account_is_empty_with_existing_keys(self, invoke: Any) -> None:
        for period in ("daily", "monthly"):
            data = _report(invoke, "--period", period, "--account", "acc-none")
            assert data == {
                "message": "집계 데이터가 없습니다.",
                "period": period,
                "summaries": [],
            }

    def test_bot_and_other_account_is_empty(self, invoke: Any) -> None:
        data = _report(invoke, "--bot-id", "bot-a", "--account", "acc-b")
        assert data["summaries"] == []

    def test_text_output_has_no_account_column(self, invoke: Any) -> None:
        plain = invoke("report", "performance")
        narrowed = invoke("report", "performance", "--account", "acc-a")
        assert plain.exit_code == 0 and narrowed.exit_code == 0
        assert "account" not in plain.output
        assert plain.output.splitlines()[0] == narrowed.output.splitlines()[0]


class TestTradeList:
    def test_no_option_lists_every_account_and_new_keys_follow_the_old(
        self, invoke: Any
    ) -> None:
        data = _trades(invoke)
        assert list(data) == ["trades"]
        assert all(list(row) == _ROW_KEYS for row in data["trades"])
        assert sorted((r["trade_id"], r["account_id"]) for r in data["trades"]) == [
            ("t-a1", "acc-a"),
            ("t-a2", "acc-a"),
            ("t-b1", "acc-b"),
        ]

    def test_account_narrows(self, invoke: Any) -> None:
        data = _trades(invoke, "--account", "acc-a")
        assert sorted(r["trade_id"] for r in data["trades"]) == ["t-a1", "t-a2"]

    def test_account_with_date_range(self, invoke: Any) -> None:
        data = _trades(
            invoke, "--account", "acc-a", "--from", "2026-03-01", "--to", "2026-03-31"
        )
        assert [r["trade_id"] for r in data["trades"]] == ["t-a1"]

    def test_unknown_account_is_empty_with_existing_keys(self, invoke: Any) -> None:
        assert _trades(invoke, "--account", "acc-none") == {
            "message": "거래 내역 없음",
            "trades": [],
        }

    def test_bot_and_other_account_is_empty(self, invoke: Any) -> None:
        data = _trades(invoke, "--bot", "bot-a", "--account", "acc-b")
        assert data["trades"] == []

    def test_text_output_has_no_account_column(self, invoke: Any) -> None:
        result = invoke("trade", "list")
        assert result.exit_code == 0
        assert "account" not in result.output
        assert "acc-a" not in result.output


class TestStrategySummary:
    @pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
    def test_no_option_sums_every_account(self, invoke: Any, period: str) -> None:
        items = _summary(invoke, period)["items"]
        assert sum(i["realized_pnl"] for i in items) == 13_000.0
        assert sum(i["trade_count"] for i in items) == 3

    @pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
    def test_account_narrows(self, invoke: Any, period: str) -> None:
        data = _summary(invoke, period, "--account", "acc-b")
        assert list(data) == ["strategy_id", "period", "items"]
        assert [(i["realized_pnl"], i["trade_count"]) for i in data["items"]] == [
            (5_000.0, 1)
        ]

    @pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
    def test_unknown_account_is_empty_with_existing_keys(
        self, invoke: Any, period: str
    ) -> None:
        assert _summary(invoke, period, "--account", "acc-none") == {
            "strategy_id": "strat-1",
            "period": period,
            "items": [],
        }


class TestInvalidAccountMatchesSibling:
    @pytest.mark.parametrize("value", ["default", "", "bad id!"])
    @pytest.mark.parametrize(
        "command",
        [
            ("report", "performance"),
            ("trade", "list"),
            ("strategy", "summary", "strat-1", "--period", "daily"),
        ],
    )
    def test_same_error_as_bot_list(
        self, invoke: Any, command: tuple[str, ...], value: str
    ) -> None:
        sibling = invoke("--format", "json", "bot", "list", "--account", value)
        result = invoke("--format", "json", *command, "--account", value)
        sibling_payload = json.loads(sibling.output)
        payload = json.loads(result.output)
        assert sibling_payload["code"] == "VALIDATION_ERROR"
        assert payload["code"] == sibling_payload["code"]
        assert result.exit_code == sibling.exit_code


class TestTrackerAccountFilter:
    async def _tracker(self, db_path: str) -> tuple[Database, PerformanceTracker]:
        db = Database(db_path)
        await db.connect()
        return db, PerformanceTracker(db)

    async def test_weekly_account_filter(self, db_path: str) -> None:
        db, tracker = await self._tracker(db_path)
        try:
            every = await tracker.get_weekly_summary()
            only_b = await tracker.get_weekly_summary(account_id="acc-b")
            none = await tracker.get_weekly_summary(account_id="acc-none")
        finally:
            await db.close()
        assert sum(w.trade_count for w in every) == 3
        assert [(w.realized_pnl, w.trade_count) for w in only_b] == [(5_000.0, 1)]
        assert none == []

    async def test_monthly_account_filter(self, db_path: str) -> None:
        db, tracker = await self._tracker(db_path)
        try:
            every = await tracker.get_monthly_summary()
            only_a = await tracker.get_monthly_summary(account_id="acc-a", year=2026)
            mixed = await tracker.get_monthly_summary(
                bot_id="bot-b", account_id="acc-a"
            )
        finally:
            await db.close()
        assert [(m.month, m.realized_pnl) for m in every] == [
            (3, 15_000.0),
            (4, -2_000.0),
        ]
        assert [(m.month, m.realized_pnl) for m in only_a] == [
            (3, 10_000.0),
            (4, -2_000.0),
        ]
        assert mixed == []
