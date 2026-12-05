"""`report list`의 `--limit`·`--offset`과 같은 시각 정렬 — 실제 `ReportStore`·임시 DB.

스펙: `docs/specs/cli/03-commands.md`의 `report list` 줄,
`docs/specs/report-store/report-store.md`의 `list_reports`(같은 시각은 저장 순서).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner, Result

from ante.cli.main import cli
from ante.core.database import Database
from ante.member.models import Member, MemberRole, MemberType
from ante.report.models import ReportStatus, StrategyReport
from ante.report.store import ReportStore

_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)

_BASE = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
_COUNT = 25


def _report_id(i: int) -> str:
    """저장 순서와 report_id 순서(오름·내림)가 어긋나게 섞은 id."""
    return f"rpt-{(i * 7) % _COUNT:02d}"


def _report(i: int, *, submitted_at: datetime, status: ReportStatus) -> StrategyReport:
    return StrategyReport(
        report_id=_report_id(i),
        strategy_name=f"s{i:02d}",
        strategy_version="1.0.0",
        strategy_path=f"strategies/s{i:02d}.py",
        status=status,
        submitted_at=submitted_at,
        submitted_by="agent",
        backtest_period="2025-01 ~ 2025-12",
        total_return_pct=1.0,
        total_trades=1,
        sharpe_ratio=1.0,
        max_drawdown_pct=-1.0,
        win_rate=0.5,
        summary="요약",
        rationale="근거",
        risks="위험",
        recommendations="권고",
        detail_json="{}",
    )


def _seed(db_path: Path, reports: list[StrategyReport]) -> None:
    async def _run() -> None:
        db = Database(str(db_path))
        await db.connect()
        try:
            store = ReportStore(db)
            await store.initialize()
            for r in reports:
                await store.submit(r)
        finally:
            await db.close()

    asyncio.run(_run())


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    config_dir = tmp_path / "config"
    home = tmp_path / "home"
    config_dir.mkdir()
    home.mkdir()
    return {"ANTE_CONFIG_DIR": str(config_dir), "HOME": str(home)}


@pytest.fixture(autouse=True)
def _bypass_auth():
    with patch(
        "ante.cli.main.authenticate_member",
        side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
    ):
        yield


def _invoke(env: dict[str, str], args: list[str], *, json_mode: bool) -> Result:
    full = ["--format", "json", *args] if json_mode else args
    return CliRunner().invoke(cli, full, env=env)


def _names(env: dict[str, str], db_path: Path, *extra: str) -> list[str]:
    result = _invoke(
        env, ["report", "list", "--db-path", str(db_path), *extra], json_mode=True
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    return [row["strategy"] for row in payload["data"]["reports"]]


@pytest.fixture
def distinct_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "reports.db"
    _seed(
        db_path,
        [
            _report(
                i,
                submitted_at=_BASE + timedelta(minutes=i),
                status=ReportStatus.SUBMITTED,
            )
            for i in range(_COUNT)
        ],
    )
    return db_path


@pytest.fixture
def same_time_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "same.db"
    _seed(
        db_path,
        [
            _report(i, submitted_at=_BASE, status=ReportStatus.SUBMITTED)
            for i in range(_COUNT)
        ],
    )
    return db_path


_NEWEST_FIRST = [f"s{i:02d}" for i in reversed(range(_COUNT))]
_INSERTION_ORDER = [f"s{i:02d}" for i in range(_COUNT)]


class TestReportListPagination:
    def test_default_is_newest_twenty(self, env, distinct_db) -> None:
        assert _names(env, distinct_db) == _NEWEST_FIRST[:20]

    def test_offset_reaches_oldest_five(self, env, distinct_db) -> None:
        assert _names(env, distinct_db, "--offset", "20") == _NEWEST_FIRST[20:]

    def test_limit_and_offset_window(self, env, distinct_db) -> None:
        got = _names(env, distinct_db, "--limit", "5", "--offset", "18")
        assert got == _NEWEST_FIRST[18:23]

    def test_limit_two_hundred_returns_all(self, env, distinct_db) -> None:
        assert _names(env, distinct_db, "--limit", "200") == _NEWEST_FIRST

    def test_explicit_defaults_equal_no_options(self, env, distinct_db) -> None:
        args = ["report", "list", "--db-path", str(distinct_db)]
        for json_mode in (True, False):
            bare = _invoke(env, args, json_mode=json_mode)
            explicit = _invoke(
                env, [*args, "--limit", "20", "--offset", "0"], json_mode=json_mode
            )
            assert bare.exit_code == 0, bare.output
            assert bare.output == explicit.output

    def test_status_filter_combines_with_offset(self, env, tmp_path) -> None:
        db_path = tmp_path / "mixed.db"
        reports = [
            _report(
                i,
                submitted_at=_BASE + timedelta(minutes=i),
                status=ReportStatus.SUBMITTED if i % 2 == 0 else ReportStatus.ADOPTED,
            )
            for i in range(_COUNT)
        ]
        _seed(db_path, reports)
        submitted_newest = [f"s{i:02d}" for i in reversed(range(0, _COUNT, 2))]
        got = _names(
            env, db_path, "--status", "submitted", "--limit", "4", "--offset", "10"
        )
        assert got == submitted_newest[10:14]

    def test_text_table_follows_offset(self, env, distinct_db) -> None:
        result = _invoke(
            env,
            ["report", "list", "--db-path", str(distinct_db), "--offset", "20"],
            json_mode=False,
        )
        assert result.exit_code == 0, result.output
        shown = [n for n in _INSERTION_ORDER if f" {n} " in f" {result.output} "]
        assert shown == ["s00", "s01", "s02", "s03", "s04"]
        positions = [result.output.index(n) for n in _NEWEST_FIRST[20:]]
        assert positions == sorted(positions)


class TestReportListSameTimeOrder:
    def test_default_same_time_is_insertion_order(self, env, same_time_db) -> None:
        assert _names(env, same_time_db) == _INSERTION_ORDER[:20]

    def test_pages_have_no_gap_or_duplicate(self, env, same_time_db) -> None:
        collected: list[str] = []
        for offset in range(0, _COUNT, 7):
            collected += _names(
                env, same_time_db, "--limit", "7", "--offset", str(offset)
            )
        whole = _names(env, same_time_db, "--limit", "200")
        assert collected == whole == _INSERTION_ORDER


_OUT_OF_RANGE = [["--limit", "0"], ["--limit", "201"], ["--offset", "-1"]]


class TestReportListRangeMatchesAudit:
    @pytest.mark.parametrize("bad", _OUT_OF_RANGE)
    def test_json_rejection_same_as_audit(self, env, tmp_path, bad) -> None:
        db_path = str(tmp_path / "unused.db")
        report = _invoke(
            env, ["report", "list", "--db-path", db_path, *bad], json_mode=True
        )
        audit = _invoke(env, ["audit", "list", *bad], json_mode=True)
        assert report.exit_code == audit.exit_code == 1, report.output
        report_body = json.loads(report.output)
        audit_body = json.loads(audit.output)
        assert report_body["code"] == audit_body["code"] == "CLI_USAGE_ERROR"
        assert report_body["message"] == audit_body["message"]
        assert "Invalid value" in report_body["message"]
        assert not Path(db_path).exists()

    @pytest.mark.parametrize("bad", _OUT_OF_RANGE)
    def test_text_rejection_same_as_audit(self, env, tmp_path, bad) -> None:
        db_path = str(tmp_path / "unused.db")
        report = _invoke(
            env, ["report", "list", "--db-path", db_path, *bad], json_mode=False
        )
        audit = _invoke(env, ["audit", "list", *bad], json_mode=False)
        assert report.exit_code == audit.exit_code == 2, report.output
        report_error = report.output.splitlines()[-1]
        assert report_error == audit.output.splitlines()[-1]
        assert "Invalid value" in report_error
