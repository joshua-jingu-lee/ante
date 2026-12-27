"""CLI inverted date range(시작일 > 종료일) 거부 매트릭스 (#1597).

오라클 A7 finding(#1597): 4개 read/report 명령 —
``audit list --from-date/--to-date``, ``trade list --from/--to``,
``treasury snapshot --from/--to``, ``report performance --period daily
--start/--end`` — 이 inverted date range를 non-zero가 아니라 exit 0 빈
결과로 처리하던 ingress drift를 닫는다. ``backtest run``
(``ante.cli.commands.backtest.run``)은 이미 거부 중이며, 본 테스트는
공유 헬퍼 ``reject_inverted_date_range``가 나머지 4곳에 동형으로 적용된
결과를 검증한다.

Refs #2412: date-range read family에 5번째 명령
``broker order-history --from/--to``가 추가되었다. 신규 date-range read
표면이 헬퍼 없이 들어오면 #1597이 닫은 drift class가 재개방되므로, 본
매트릭스가 신규 표면까지 함께 lock한다.

검증 축:

- invalid-range(from > to): exit 1 + ``INVALID_DATE_RANGE``, 서비스/async
  경로(``_run``/Database/AuditLogger.query/get_trades/treasury/
  ``_run_performance``) **미호출** mock 단정.
- 회귀(유효): from < to / from == to / 한쪽만 / 둘 다 미지정 → exit 0.
- #1593 회귀: ``report performance --period monthly --start ... --end ...``
  은 여전히 ``CLI_OPTION_CONFLICT`` (period-exclusive 먼저, INVALID_DATE_RANGE
  아님); ``--period daily --year`` 도 ``CLI_OPTION_CONFLICT``.
- 형식 invalid(``2026-13-32``)는 기존 click 표준 경로 보존(미변경).
- JSON + text 두 포맷.

Non-Goals: web audit/treasury sibling 위험(별도 follow-up), 4곳 date
파싱 통합 리팩터, 신규 에러코드 신설.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.account.crypto import encrypt_credentials
from ante.cli.main import cli
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core import clock
from ante.member.models import Member, MemberRole, MemberType
from tests.unit._async_test_utils import asyncio_run_returning

_MOCK_MASTER = Member(
    member_id="test-master",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="Test Master",
    status="active",
    scopes=[],
)


def _make_runner() -> CliRunner:
    """``mix_stderr=False`` runner. click 버전에 따라 fallback."""
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


@pytest.fixture()
def runner() -> CliRunner:
    """인증된 상태의 CliRunner.

    ``authenticate_member``와 ``_run_authenticate``를 모두 patch하여 실제
    DB 접근을 방지한다 (#1404 / ``test_cli_date_validation.py`` 패턴).
    """
    r = _make_runner()
    original_invoke = r.invoke

    def _invoke_with_auth(cli_cmd, args=None, **kwargs):  # noqa: ANN001, ANN202
        def _set_member(ctx):  # noqa: ANN001
            ctx.ensure_object(dict)
            ctx.obj["member"] = _MOCK_MASTER

        with (
            patch("ante.cli.main.authenticate_member", side_effect=_set_member),
            patch("ante.cli.middleware._run_authenticate"),
        ):
            return original_invoke(cli_cmd, args, **kwargs)

    r.invoke = _invoke_with_auth
    return r


def _stdout(result) -> str:
    """mix_stderr 분리 환경에서 stdout만 안전하게 추출."""
    try:
        return result.stdout
    except (ValueError, UnicodeDecodeError):
        return result.output


def _assert_invalid_date_range_json(result) -> None:
    """JSON 포맷 inverted-range 응답 공통 검증."""
    assert result.exit_code == 1
    payload = json.loads(_stdout(result))
    assert payload["status"] == "error"
    assert payload["code"] == "INVALID_DATE_RANGE"


# 각 명령의 invoke args (invalid range: from=2026-02-01 > to=2026-01-01).
_INVALID_CASES = {
    "audit": [
        "audit",
        "list",
        "--from-date",
        "2026-02-01",
        "--to-date",
        "2026-01-01",
    ],
    "trade": [
        "trade",
        "list",
        "--from",
        "2026-02-01",
        "--to",
        "2026-01-01",
    ],
    "treasury": [
        "treasury",
        "snapshot",
        "--from",
        "2026-02-01",
        "--to",
        "2026-01-01",
        "--account",
        "sample-paper",
    ],
    "report": [
        "report",
        "performance",
        "--period",
        "daily",
        "--start",
        "2026-02-01",
        "--end",
        "2026-01-01",
    ],
    # Refs #2412: date-range read family 5번째. ``broker order-history`` 는
    # IPC 우선 + 폴백 구조라 진입점이 ``broker._run`` 이며, invalid-range 는
    # IPC 전송과 ``_get_broker`` 양쪽 이전에 차단되어야 한다.
    "broker": [
        "broker",
        "order-history",
        "--account",
        "sample-paper",
        "--from",
        "2026-02-01",
        "--to",
        "2026-01-01",
    ],
}

# 각 명령의 async/service 진입점 — invalid-range 시 호출되면 안 됨.
_ASYNC_ENTRYPOINTS = {
    "audit": "ante.cli.commands.audit._run",
    "trade": "ante.cli.commands.trade._run",
    "treasury": "ante.cli.commands.treasury._run",
    "report": "ante.cli.commands.report.asyncio.run",
    "broker": "ante.cli.commands.broker._run",
}


class TestInvertedRangeRejectedJson:
    """invalid range(from > to) → exit 1 + INVALID_DATE_RANGE (JSON)."""

    @pytest.mark.parametrize("cmd", list(_INVALID_CASES))
    def test_rejected_json(self, runner, cmd):
        with patch(_ASYNC_ENTRYPOINTS[cmd]) as mock_async:
            result = runner.invoke(cli, ["--format", "json", *_INVALID_CASES[cmd]])
        _assert_invalid_date_range_json(result)
        mock_async.assert_not_called()

    @pytest.mark.parametrize("cmd", list(_INVALID_CASES))
    def test_rejected_text(self, runner, cmd):
        with patch(_ASYNC_ENTRYPOINTS[cmd]) as mock_async:
            result = runner.invoke(cli, _INVALID_CASES[cmd])
        assert result.exit_code == 1
        mock_async.assert_not_called()


class TestInvertedRangeNoServiceTouch:
    """invalid range 시 Database/service 레이어 자체에 도달하지 않는다."""

    def test_audit_no_db_no_logger(self, runner):
        with (
            patch("ante.cli.commands.audit._run") as mock_run,
            patch("ante.core.database.Database") as mock_db,
            patch("ante.audit.AuditLogger") as mock_logger,
        ):
            result = runner.invoke(cli, ["--format", "json", *_INVALID_CASES["audit"]])
        _assert_invalid_date_range_json(result)
        mock_run.assert_not_called()
        mock_db.assert_not_called()
        mock_logger.assert_not_called()

    def test_trade_no_service_no_db(self, runner):
        with (
            patch("ante.cli.commands.trade._run") as mock_run,
            patch("ante.cli.commands.trade._create_trade_service") as mock_svc,
            patch("ante.core.database.Database") as mock_db,
        ):
            result = runner.invoke(cli, ["--format", "json", *_INVALID_CASES["trade"]])
        _assert_invalid_date_range_json(result)
        mock_run.assert_not_called()
        mock_svc.assert_not_called()
        mock_db.assert_not_called()

    def test_treasury_no_service_no_db(self, runner):
        with (
            patch("ante.cli.commands.treasury._run") as mock_run,
            patch("ante.cli.commands.treasury._create_treasury") as mock_svc,
            patch("ante.core.database.Database") as mock_db,
        ):
            result = runner.invoke(
                cli, ["--format", "json", *_INVALID_CASES["treasury"]]
            )
        _assert_invalid_date_range_json(result)
        mock_run.assert_not_called()
        mock_svc.assert_not_called()
        mock_db.assert_not_called()

    def test_report_no_run_performance_no_db(self, runner):
        with (
            patch("ante.cli.commands.report.asyncio.run") as mock_run,
            patch("ante.core.database.Database") as mock_db,
        ):
            result = runner.invoke(cli, ["--format", "json", *_INVALID_CASES["report"]])
        _assert_invalid_date_range_json(result)
        mock_run.assert_not_called()
        mock_db.assert_not_called()


class TestValidRangeRegression:
    """유효 조합은 회귀 없이 통과(서비스 진입 도달 — exit 0)."""

    @pytest.mark.parametrize(
        ("cmd", "args"),
        [
            (
                "audit",
                [
                    "audit",
                    "list",
                    "--from-date",
                    "2026-01-01",
                    "--to-date",
                    "2026-02-01",
                ],
            ),
            (
                "audit",
                [
                    "audit",
                    "list",
                    "--from-date",
                    "2026-01-15",
                    "--to-date",
                    "2026-01-15",
                ],
            ),
            (
                "audit",
                ["audit", "list", "--from-date", "2026-01-01"],
            ),
            (
                "audit",
                ["audit", "list", "--to-date", "2026-02-01"],
            ),
            (
                "audit",
                ["audit", "list"],
            ),
            (
                "trade",
                ["trade", "list", "--from", "2026-01-01", "--to", "2026-02-01"],
            ),
            (
                "trade",
                ["trade", "list", "--from", "2026-01-15", "--to", "2026-01-15"],
            ),
            (
                "trade",
                ["trade", "list", "--from", "2026-01-01"],
            ),
            (
                "trade",
                ["trade", "list"],
            ),
            (
                "report",
                [
                    "report",
                    "performance",
                    "--period",
                    "daily",
                    "--start",
                    "2026-01-01",
                    "--end",
                    "2026-02-01",
                ],
            ),
            (
                "report",
                [
                    "report",
                    "performance",
                    "--period",
                    "daily",
                    "--start",
                    "2026-01-15",
                    "--end",
                    "2026-01-15",
                ],
            ),
            (
                "report",
                ["report", "performance", "--period", "daily", "--start", "2026-01-01"],
            ),
            (
                "report",
                ["report", "performance"],
            ),
        ],
    )
    def test_valid_passes_to_service(self, runner, cmd, args):
        with patch(_ASYNC_ENTRYPOINTS[cmd]) as mock_async:
            mock_async.side_effect = asyncio_run_returning([])
            result = runner.invoke(cli, args)
        assert result.exit_code == 0, _stdout(result)
        mock_async.assert_called_once()

    @pytest.mark.parametrize(
        "args",
        [
            [
                "treasury",
                "snapshot",
                "--from",
                "2026-01-01",
                "--to",
                "2026-02-01",
                "--account",
                "sample-paper",
            ],
            [
                "treasury",
                "snapshot",
                "--from",
                "2026-01-15",
                "--to",
                "2026-01-15",
                "--account",
                "sample-paper",
            ],
            [
                "treasury",
                "snapshot",
                "--from",
                "2026-01-01",
                "--account",
                "sample-paper",
            ],
            ["treasury", "snapshot", "--account", "sample-paper"],
        ],
    )
    def test_treasury_valid_passes_to_service(self, runner, args):
        with patch("ante.cli.commands.treasury._run") as mock_run:
            mock_run.side_effect = asyncio_run_returning(
                {
                    "account_id": "sample-paper",
                    "snapshot_date": "2026-01-15",
                    "total_asset": 1.0,
                    "ante_eval_amount": 1.0,
                    "ante_purchase_amount": 1.0,
                    "unallocated": 0.0,
                }
            )
            result = runner.invoke(cli, ["--format", "json", *args])
        assert result.exit_code == 0, _stdout(result)
        mock_run.assert_called_once()


class TestRegression1593Preserved:
    """#1593 period-exclusive 우선순위/코드 보존(순서 엄수)."""

    def test_monthly_with_start_end_still_conflict(self, runner):
        """monthly + start/end → 여전히 CLI_OPTION_CONFLICT (INVALID_DATE_RANGE 아님).

        inverted(start>end)여도 period-exclusive 검증이 먼저이므로
        CLI_OPTION_CONFLICT로 거부되어야 한다.
        """
        with patch("ante.cli.commands.report.asyncio.run") as mock_run:
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "report",
                    "performance",
                    "--period",
                    "monthly",
                    "--start",
                    "2026-02-01",
                    "--end",
                    "2026-01-01",
                ],
            )
        assert result.exit_code == 1
        payload = json.loads(_stdout(result))
        assert payload["code"] == "CLI_OPTION_CONFLICT"
        assert payload["code"] != "INVALID_DATE_RANGE"
        mock_run.assert_not_called()

    def test_daily_with_year_still_conflict(self, runner):
        with patch("ante.cli.commands.report.asyncio.run") as mock_run:
            result = runner.invoke(
                cli,
                [
                    "--format",
                    "json",
                    "report",
                    "performance",
                    "--period",
                    "daily",
                    "--year",
                    "2026",
                ],
            )
        assert result.exit_code == 1
        payload = json.loads(_stdout(result))
        assert payload["code"] == "CLI_OPTION_CONFLICT"
        mock_run.assert_not_called()


class TestFormatInvalidPathPreserved:
    """형식 invalid는 기존 click.BadParameter/UsageError 경로 보존(미변경)."""

    @pytest.mark.parametrize(
        "args",
        [
            ["audit", "list", "--from-date", "2026-13-32", "--to-date", "2026-01-01"],
            ["trade", "list", "--from", "2026-13-32", "--to", "2026-01-01"],
            [
                "treasury",
                "snapshot",
                "--from",
                "2026-13-32",
                "--to",
                "2026-01-01",
                "--account",
                "sample-paper",
            ],
            [
                "report",
                "performance",
                "--period",
                "daily",
                "--start",
                "2026-13-32",
                "--end",
                "2026-01-01",
            ],
        ],
    )
    def test_format_invalid_not_invalid_date_range(self, runner, args):
        """형식 오류는 click 표준 경로 — INVALID_DATE_RANGE가 아니다.

        click ``BadParameter``는 exit 2 + text stderr이며, 본 헬퍼는
        ``validate_iso_date`` 거부 이후 도달하지 않는다.
        """
        result = runner.invoke(cli, args)
        assert result.exit_code != 0
        assert "INVALID_DATE_RANGE" not in result.output


# ──────────────────────────────────────────────────────────────────────────
# #2367: ``trade list --to <날짜>`` end-of-day 경계 (실제 DB seed + recorder
# SQL 실경로). ``--to D`` 가 ``T00:00:00`` (date-only ``fromisoformat``) 으로
# 들어가 당일 장중 거래가 ``timestamp <= ?`` 에서 전부 제외되던 회귀를 닫는다.
#
# 본 클래스는 위 inverted-range 매트릭스의 ``mock service`` 패턴과 달리
# **실제 ``Database`` seed + 실제 ``TradeService.get_trades`` SQL 실경로** 를
# 거친다 (mocked service 금지 — 경계 lexical 비교가 SQL 단계에서 검증돼야
# 한다). ``--config-dir <tmp>`` → ``get_db_path`` → ``<tmp>/db/ante.db`` 를
# 시드 DB 와 동일 경로로 가리키게 해 CLI 가 시드된 DB 를 그대로 읽는다.


async def _seed_trades_db(db_path: str, rows: list[dict]) -> None:
    """실제 ``Database`` 로 ``<tmp>/db/ante.db`` 에 trades 행을 직접 seed.

    ``TradeRecorder``/``PositionHistory`` 의 ``initialize()`` 로 schema 를
    부트스트랩한 뒤, 각 행을 raw SQL 로 INSERT 한다. ``timestamp`` 는
    호출자가 지정한 저장 문자열을 **그대로** 쓴다 (isoformat aware,
    공백 구분 포맷 등 저장 포맷별 lexical 경계를 그대로 검증하기 위함).
    """
    from ante.core.database import Database
    from ante.trade.position import PositionHistory
    from ante.trade.recorder import TradeRecorder

    db = Database(db_path)
    await db.connect()
    try:
        ph = PositionHistory(db)
        await ph.initialize()
        rec = TradeRecorder(db, ph)
        await rec.initialize()
        for row in rows:
            await db.execute(
                "INSERT INTO trades "
                "(trade_id, bot_id, strategy_id, symbol, side, quantity, price, "
                " status, order_type, reason, commission, timestamp, order_id, "
                " account_id, currency, exchange) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["trade_id"],
                    row.get("bot_id", "bot1"),
                    row.get("strategy_id", "s1"),
                    row.get("symbol", "005930"),
                    row.get("side", "buy"),
                    row.get("quantity", 10.0),
                    row.get("price", 50000.0),
                    row.get("status", "filled"),
                    row.get("order_type", "market"),
                    row.get("reason", "seed"),
                    row.get("commission", 0.0),
                    row["timestamp"],
                    row.get("order_id", row["trade_id"]),
                    row.get("account_id", "acc-real"),
                    row.get("currency", "KRW"),
                    row.get("exchange", "KRX"),
                ),
            )
    finally:
        await db.close()


async def _seed_adjustment_via_recorder(db_path: str, *, account_id: str) -> str:
    """실제 ``TradeRecorder.save_adjustment()`` 로 보정 행 1건을 생성하고 날짜 반환.

    #2371: 보정 행 timestamp 가 ``save_trade`` 와 동일한 UTC-aware isoformat 으로
    저장됨을 CLI 실경로로 검증하기 위해, raw INSERT 가 아니라 실제 서비스 메서드를
    경유한다. wall-clock 비결정(KST 자정 경계)은 호출자가 **저장된 timestamp 의
    KST 날짜를 읽어** 동일 날짜로 조회하므로 제거된다(#3134: ``trade list`` 의
    날짜 인자는 KST 달력 날짜). 저장 시각의 KST 날짜(``YYYY-MM-DD``)를 반환한다.
    """
    from ante.core.database import Database
    from ante.trade.position import PositionHistory
    from ante.trade.recorder import TradeRecorder

    db = Database(db_path)
    await db.connect()
    try:
        ph = PositionHistory(db)
        await ph.initialize()
        rec = TradeRecorder(db, ph)
        await rec.initialize()
        await rec.save_adjustment(
            bot_id="bot1",
            symbol="005930",
            old_quantity=10.0,
            new_quantity=15.0,
            reason="broker mismatch",
            account_id=account_id,
        )
        row = await db.fetch_one(
            "SELECT timestamp FROM trades WHERE status = 'adjusted'"
        )
        assert row is not None
        ts: str = row["timestamp"]
        # 저장 시각(UTC)의 KST 달력 날짜 — trade list 날짜 인자와 같은 뜻.
        kst = timezone(timedelta(hours=9))
        return datetime.fromisoformat(ts).astimezone(kst).date().isoformat()
    finally:
        await db.close()


def _trade_list_ids(runner, tmp_path, *cli_args: str) -> list[str]:
    """``trade list --format json`` 을 실제 시드 DB 에 대해 실행, trade_id 집합 반환.

    ``--config-dir <tmp_path>`` 로 시드 DB(``<tmp_path>/db/ante.db``) 를
    가리키고, 실제 ``TradeService.get_trades`` SQL 경로를 거친다 (mock 없음).
    CliRunner 가 동기 경계에서 내부적으로 ``asyncio.run`` 을 호출하므로 본
    헬퍼는 await 없이 동기로 호출된다.
    """
    result = runner.invoke(
        cli,
        [
            "--config-dir",
            str(tmp_path),
            "--format",
            "json",
            "trade",
            "list",
            "--limit",
            "50",
            *cli_args,
        ],
    )
    assert result.exit_code == 0, _stdout(result)
    payload = json.loads(_stdout(result))["data"]
    trades = payload.get("trades", [])
    return [t["trade_id"] for t in trades]


@pytest.fixture
def _seed_db_path(tmp_path):
    """``<tmp_path>/db/ante.db`` 경로 (디렉토리 보장)."""
    db_dir = tmp_path / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return str(db_dir / "ante.db")


class TestTradeListToEndOfDayBoundary:
    """#2367·#3134: ``--to D`` 가 KST 당일 끝(``D 14:59:59.999999+00:00``) 포함."""

    def test_same_day_intraday_isoformat_row_returned(
        self, runner, tmp_path, _seed_db_path
    ):
        """isoformat 장중 행(``2026-06-12T04:43:53+00:00``)이 동일-날짜 범위에 포함.

        수정 전(main): ``--to 2026-06-12`` → ``T00:00:00`` 상한 → 장중 행이
        ``timestamp <= ?`` 에서 제외돼 **빈 결과(RED)**. 수정 후: end-of-day
        상한으로 포함(GREEN).
        """
        asyncio.run(
            _seed_trades_db(
                _seed_db_path,
                [
                    {
                        "trade_id": "11111111-1111-1111-1111-111111111111",
                        "timestamp": "2026-06-12T04:43:53+00:00",
                    }
                ],
            )
        )
        ids = _trade_list_ids(
            runner, tmp_path, "--from", "2026-06-12", "--to", "2026-06-12"
        )
        assert ids == ["11111111-1111-1111-1111-111111111111"], (
            f"동일-날짜 범위에 장중 isoformat 행이 포함돼야 한다. ids={ids}"
        )

    def test_end_of_day_boundary_row_included(self, runner, tmp_path, _seed_db_path):
        """KST 당일 마지막 순간 ``14:59:59.999999+00:00`` 행 포함 (#3134).

        ``--to`` 상한이 KST ``23:59:59.999999`` 를 UTC로 바꾼
        ``14:59:59.999999+00:00`` 여야 동일 포맷의 KST 당일 마지막 microsecond
        행이 equal 포함된다. 상한이 naive 이거나 KST로 바꾸지 않은 값이면
        lexical 비교가 어긋난다 — 본 케이스가 그 회귀를 고정한다.
        """
        asyncio.run(
            _seed_trades_db(
                _seed_db_path,
                [
                    {
                        "trade_id": "22222222-2222-2222-2222-222222222222",
                        "timestamp": "2026-06-12T14:59:59.999999+00:00",
                    }
                ],
            )
        )
        ids = _trade_list_ids(
            runner, tmp_path, "--from", "2026-06-12", "--to", "2026-06-12"
        )
        assert ids == ["22222222-2222-2222-2222-222222222222"], (
            f"당일 end-of-day microsecond 경계 행이 포함돼야 한다. ids={ids}"
        )

    def test_next_day_midnight_row_excluded(self, runner, tmp_path, _seed_db_path):
        """KST 다음날 자정(``2026-06-12T15:00:00+00:00``)은 ``--to 2026-06-12`` 제외."""
        asyncio.run(
            _seed_trades_db(
                _seed_db_path,
                [
                    {
                        "trade_id": "33333333-3333-3333-3333-333333333333",
                        "timestamp": "2026-06-12T10:00:00+00:00",
                    },
                    {
                        "trade_id": "44444444-4444-4444-4444-444444444444",
                        "timestamp": "2026-06-12T15:00:00+00:00",
                    },
                ],
            )
        )
        ids = _trade_list_ids(
            runner, tmp_path, "--from", "2026-06-12", "--to", "2026-06-12"
        )
        assert ids == ["33333333-3333-3333-3333-333333333333"], (
            f"다음날 자정 행은 제외, 당일 행만 포함돼야 한다. ids={ids}"
        )

    def test_adjustment_row_included_in_to_only_query(
        self, runner, tmp_path, _seed_db_path
    ):
        """#2371: 실 ``save_adjustment()`` 보정 행이 ``--to D``(from 미지정)에 포함.

        보정 행은 ``save_trade`` 와 동일한 UTC-aware isoformat 으로 저장된다.
        wall-clock 비결정(UTC 자정 경계)은 **저장된 timestamp 의 날짜를 읽어**
        그 날짜로 ``--to`` 상한(``...T23:59:59.999999+00:00``)을 지정해 제거한다.
        """
        adj_date = asyncio.run(
            _seed_adjustment_via_recorder(_seed_db_path, account_id="acc-real")
        )
        ids = _trade_list_ids(runner, tmp_path, "--to", adj_date)
        assert len(ids) == 1, (
            f"보정 행이 --to {adj_date} 쿼리에 포함돼야 한다. ids={ids}"
        )

    def test_adjustment_row_included_when_from_specified(
        self, runner, tmp_path, _seed_db_path
    ):
        """#2371: 실 ``save_adjustment()`` 보정 행이 ``--from D`` 당일 경계에 포함.

        #2370 의 known-limitation(공백 포맷 행이 ``--from`` 당일 ``T00:00:00``
        하한에서 lexical 제외)을 해소한다. 보정 행이 isoformat UTC 로 저장되므로
        당일 ``--from``/``--to`` 동일 날짜 조회에 포함된다(**main RED**: 공백 포맷이라
        제외). wall-clock 비결정은 저장 날짜를 읽어 동일 날짜로 조회해 제거한다.
        """
        adj_date = asyncio.run(
            _seed_adjustment_via_recorder(_seed_db_path, account_id="acc-real")
        )
        ids = _trade_list_ids(runner, tmp_path, "--from", adj_date, "--to", adj_date)
        assert len(ids) == 1, (
            f"보정 행이 --from/--to {adj_date} 당일 경계에 포함돼야 한다. ids={ids}"
        )

    def test_from_keeps_naive_midnight_row(self, runner, tmp_path, _seed_db_path):
        """tz 없이 저장된 당일 자정 행은 ``--from D`` 하한(KST D 00:00, aware)에 든다.

        하한은 ``D-1T15:00:00+00:00`` 이라 lexical 비교에서 이 행이 그보다 크다.
        """
        asyncio.run(
            _seed_trades_db(
                _seed_db_path,
                [
                    {
                        "trade_id": "99999999-9999-9999-9999-999999999999",
                        "timestamp": "2026-06-12T00:00:00",
                    }
                ],
            )
        )
        ids = _trade_list_ids(runner, tmp_path, "--from", "2026-06-12")
        assert ids == ["99999999-9999-9999-9999-999999999999"], ids

    def test_from_only_returns_same_day_intraday(self, runner, tmp_path, _seed_db_path):
        """``--from`` 만 지정 시 당일 장중 isoformat 행 반환(기존 동작 보존)."""
        asyncio.run(
            _seed_trades_db(
                _seed_db_path,
                [
                    {
                        "trade_id": "77777777-7777-7777-7777-777777777777",
                        "timestamp": "2026-06-12T04:43:53+00:00",
                    }
                ],
            )
        )
        ids = _trade_list_ids(runner, tmp_path, "--from", "2026-06-12")
        assert ids == ["77777777-7777-7777-7777-777777777777"], (
            f"--from-only 는 당일 장중 행을 반환해야 한다. ids={ids}"
        )

    def test_to_next_day_includes_same_day_intraday(
        self, runner, tmp_path, _seed_db_path
    ):
        """``--to`` 를 다음날로 밀면 당일 장중 행 포함(기존 동작 보존)."""
        asyncio.run(
            _seed_trades_db(
                _seed_db_path,
                [
                    {
                        "trade_id": "88888888-8888-8888-8888-888888888888",
                        "timestamp": "2026-06-12T04:43:53+00:00",
                    }
                ],
            )
        )
        ids = _trade_list_ids(
            runner, tmp_path, "--from", "2026-06-12", "--to", "2026-06-13"
        )
        assert ids == ["88888888-8888-8888-8888-888888888888"], (
            f"--to 다음날 범위에 당일 장중 행이 포함돼야 한다. ids={ids}"
        )


class _FixedClock:
    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self, tz: tzinfo | None) -> datetime:
        return self._at.astimezone(tz or UTC)

    def monotonic(self) -> float:
        return 1000.0


_NOON_0615 = datetime(2026, 6, 15, 12, tzinfo=timezone(timedelta(hours=9)))


async def _seed_account(db_path: str) -> None:
    """한국 시각의 계좌 하나와 스냅샷 하나."""
    from ante.account.service import _CREATE_TABLE_SQL
    from ante.core.database import Database
    from ante.eventbus import EventBus
    from ante.treasury.treasury import Treasury

    db = Database(db_path)
    await db.connect()
    try:
        await db.execute_script(_CREATE_TABLE_SQL)
        await db.execute(
            "INSERT INTO accounts (account_id, name, exchange, currency, broker_type,"
            " credentials) VALUES ('sample-paper', 's', 'TEST', 'KRW', 'test', ?)",
            (encrypt_credentials({}),),
        )
        await Treasury(db, EventBus(), account_id="sample-paper").initialize()
        await db.execute(
            "INSERT INTO treasury_daily_snapshots (account_id, snapshot_date)"
            " VALUES ('sample-paper', '2026-06-14')"
        )
    finally:
        await db.close()


@pytest.fixture
def _account_db(tmp_path, _seed_db_path):
    asyncio.run(_seed_account(_seed_db_path))
    return tmp_path


class TestEffectiveRangeAfterDefaults:
    """#2875: 기본값을 채운 뒤의 실효 구간이 뒤집히면 INVALID_DATE_RANGE.

    #3916: 오늘은 그 계좌의 하루라 실제 DB와 실제 Treasury 위에서 시계만 고정한다.
    """

    @pytest.fixture(autouse=True)
    def _fixed_noon(self):
        with clock.use_clock(_FixedClock(_NOON_0615)):
            yield

    @pytest.fixture
    def asked(self, monkeypatch):
        """읽은 기간. 실제로 읽는다."""
        from ante.treasury.treasury import Treasury

        periods = []
        real = Treasury.get_snapshots

        async def get_snapshots(self, start, end):
            periods.append((start, end))
            return await real(self, start, end)

        monkeypatch.setattr(Treasury, "get_snapshots", get_snapshots)
        return periods

    @staticmethod
    def _invoke(runner, where, args):
        options = ["--config-dir", str(where), "--format", "json"]
        return runner.invoke(cli, [*options, *args, "--account", "sample-paper"])

    @pytest.mark.parametrize(
        "args",
        [
            ["treasury", "snapshot", "--from", "2026-06-16"],
            ["treasury", "snapshot", "--to", "1999-12-31"],
            ["treasury", "portfolio", "history", "--from", "2026-06-16"],
            ["treasury", "portfolio", "history", "--to", "2026-05-15"],
        ],
    )
    def test_one_sided_inverted_rejected(self, runner, _account_db, asked, args):
        """오늘이 필요 없는 ``snapshot --to`` 는 실행 앞에서 거부한다."""
        from ante.cli.commands import treasury

        with patch.object(treasury, "_run", side_effect=treasury._run) as mock_run:
            result = self._invoke(runner, _account_db, args)
        _assert_invalid_date_range_json(result)
        assert asked == []
        assert mock_run.call_count == (0 if "1999-12-31" in args else 1)

    @pytest.mark.parametrize(
        ("args", "period"),
        [
            (
                ["treasury", "snapshot", "--from", "2026-06-15"],
                ("2026-06-15", "2026-06-15"),
            ),
            (
                ["treasury", "snapshot", "--to", "2000-01-01"],
                ("2000-01-01", "2000-01-01"),
            ),
            (
                ["treasury", "portfolio", "history", "--from", "2026-06-15"],
                ("2026-06-15", "2026-06-15"),
            ),
            (
                ["treasury", "portfolio", "history", "--to", "2026-05-16"],
                ("2026-05-16", "2026-05-16"),
            ),
        ],
    )
    def test_one_sided_boundary_passes(self, runner, _account_db, asked, args, period):
        result = self._invoke(runner, _account_db, args)
        assert result.exit_code == 0, _stdout(result)
        assert asked == [period]

    def test_message_labels_defaulted_side(self, runner, _account_db):
        result = self._invoke(
            runner, _account_db, ["treasury", "snapshot", "--to", "1999-12-31"]
        )
        payload = json.loads(_stdout(result))
        assert payload["message"] == (
            "기본 시작일(2000-01-01)이(가) 종료일(1999-12-31) 이후입니다."
        )

    def test_snapshot_without_dates_skips_effective_check(
        self, runner, _account_db, asked
    ):
        with patch("ante.cli.commands.treasury._latest_today") as mock_today:
            result = self._invoke(runner, _account_db, ["treasury", "snapshot"])
        assert result.exit_code == 0, _stdout(result)
        assert json.loads(_stdout(result))["data"]["snapshot_date"] == "2026-06-14"
        assert asked == []
        mock_today.assert_not_called()

    def test_snapshot_query_uses_checked_today(self, runner, _account_db, asked):
        """검사와 조회가 같은 「오늘」 값 하나를 쓴다."""
        from ante.cli.commands import treasury

        with patch.object(
            treasury, "_latest_today", side_effect=treasury._latest_today
        ) as mock_today:
            result = self._invoke(
                runner, _account_db, ["treasury", "snapshot", "--from", "2026-06-01"]
            )
        assert result.exit_code == 0, _stdout(result)
        assert asked == [("2026-06-01", "2026-06-15")]
        assert mock_today.call_count == 1


_BROKER_HISTORY = ["broker", "order-history", "--account", "sample-paper"]


class TestBrokerOrderHistoryEffectiveRange:
    """#3057: 빈 쪽을 기본 구간으로 채운 실효 구간이 뒤집히면 INVALID_DATE_RANGE."""

    @pytest.fixture(autouse=True)
    def _kst_2026_06_11(self):
        noon = datetime(2026, 6, 11, 12, tzinfo=timezone(timedelta(hours=9)))
        with clock.use_clock(_FixedClock(noon)):
            yield

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            pytest.param(
                ["--from", "2026-06-12"],
                "조회 시작일(2026-06-12)이(가) "
                "기본 조회 종료일(2026-06-11) 이후입니다.",
                id="from-only-future",
            ),
            pytest.param(
                ["--to", "2026-06-03"],
                "기본 조회 시작일(2026-06-04)이(가) "
                "조회 종료일(2026-06-03) 이후입니다.",
                id="to-only-before-default-start",
            ),
        ],
    )
    def test_one_sided_inverted_rejected_by_the_server(self, runner, args, message):
        """#3916: 계좌를 쥔 서버가 거부한다. 출력은 CLI가 거부하던 때와 같다."""
        from tests.unit.ipc.test_broker_commands import _Harness

        harness = _Harness()

        async def send(_client, command, sent, actor):
            return await harness.send(command, sent, actor=actor)

        with patch("ante.cli.commands.ipc_helpers.IPCClient.send", new=send):
            result = runner.invoke(cli, ["--format", "json", *_BROKER_HISTORY, *args])
        said = {"status": "error", "code": "INVALID_DATE_RANGE", "message": message}
        assert result.exit_code == 1
        assert _stdout(result) == json.dumps(said) + "\n"
        harness.account.get_broker.assert_not_awaited()

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["--from", "2026-06-12"], id="from-only-future"),
            pytest.param(["--to", "2026-06-03"], id="to-only-before-default-start"),
        ],
    )
    def test_one_sided_inverted_rejected_before_direct_fallback(
        self, runner, _account_db, args
    ):
        """#3916: 계좌를 읽은 뒤, 증권사에 연결하기 전에 거부한다."""
        with (
            patch(
                "ante.cli.commands.broker._ipc_broker_command",
                new=AsyncMock(side_effect=IPCServerNotRunningError("down")),
            ),
            patch(
                "ante.account.service.AccountService.get_broker", new=AsyncMock()
            ) as mock_get_broker,
        ):
            options = ["--config-dir", str(_account_db), "--format", "json"]
            result = runner.invoke(cli, [*options, *_BROKER_HISTORY, *args])
        _assert_invalid_date_range_json(result)
        mock_get_broker.assert_not_awaited()

    @pytest.mark.parametrize(
        ("args", "extra"),
        [
            pytest.param(
                ["--from", "2026-06-11"], {"from_date": "2026-06-11"}, id="from-today"
            ),
            pytest.param(
                ["--to", "2026-06-04"],
                {"to_date": "2026-06-04"},
                id="to-default-start",
            ),
        ],
    )
    def test_one_sided_boundary_passes_user_values_only(self, runner, args, extra):
        with patch(
            "ante.cli.commands.broker._ipc_broker_command",
            new=AsyncMock(return_value={"orders": []}),
        ) as mock_ipc:
            result = runner.invoke(cli, ["--format", "json", *_BROKER_HISTORY, *args])
        assert result.exit_code == 0, _stdout(result)
        mock_ipc.assert_awaited_once()
        assert mock_ipc.await_args.kwargs == {"extra": extra}

    @pytest.mark.parametrize(
        ("args", "passed"),
        [
            pytest.param(["--from", "2026-06-11"], ("20260611", None), id="from-today"),
            pytest.param(
                ["--to", "2026-06-04"], (None, "20260604"), id="to-default-start"
            ),
        ],
    )
    def test_one_sided_boundary_reaches_direct_fallback(self, runner, args, passed):
        adapter = MagicMock()
        adapter.get_order_history = AsyncMock(return_value=[])

        @asynccontextmanager
        async def _fake_direct(*_a, **_k):
            yield adapter, None

        with (
            patch(
                "ante.cli.commands.broker._ipc_broker_command",
                new=AsyncMock(side_effect=IPCServerNotRunningError("down")),
            ),
            patch("ante.cli.commands.broker._direct_broker", side_effect=_fake_direct),
        ):
            result = runner.invoke(cli, ["--format", "json", *_BROKER_HISTORY, *args])
        assert result.exit_code == 0, _stdout(result)
        adapter.get_order_history.assert_awaited_once_with(*passed)
