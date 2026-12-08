"""Report Store 모듈 단위 테스트."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.core.database import Database
from ante.report.feedback import PerformanceFeedback
from ante.report.models import ReportStatus, StrategyReport
from ante.report.store import ReportStore
from ante.trade.models import (
    PerformanceMetrics,
    PositionSnapshot,
)

# ── Fixtures ─────────────────────────────────────────


@pytest.fixture
async def db(tmp_path):
    """테스트용 SQLite DB (Refs #1897: 명시적 close 로 aiosqlite 누수 차단)."""
    db = Database(str(tmp_path / "test.db"))
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture
async def store(db):
    s = ReportStore(db)
    await s.initialize()
    return s


def _make_report(
    *,
    report_id: str = "rpt-001",
    strategy_name: str = "momentum_breakout",
    strategy_version: str = "1.0.0",
    status: ReportStatus = ReportStatus.SUBMITTED,
) -> StrategyReport:
    return StrategyReport(
        report_id=report_id,
        strategy_name=strategy_name,
        strategy_version=strategy_version,
        strategy_path="strategies/momentum_breakout.py",
        status=status,
        submitted_at=datetime.now(UTC),
        submitted_by="agent",
        backtest_period="2024-01 ~ 2026-03",
        total_return_pct=15.3,
        total_trades=42,
        sharpe_ratio=1.2,
        max_drawdown_pct=-8.5,
        win_rate=0.58,
        summary="20일 이동평균 돌파 매매 전략",
        rationale="모멘텀 효과를 활용한 추세 추종",
        risks="횡보장에서 잦은 손절 발생 가능",
        recommendations="변동성 높은 종목에 적용 권장",
        detail_json='{"equity_curve": [100, 105, 110]}',
    )


async def _review_row(db: Database) -> dict:
    row = await db.fetch_one(
        "SELECT status, user_notes, reviewed_at FROM reports WHERE report_id = ?",
        ("rpt-001",),
    )
    assert row is not None
    return dict(row)


# ── ReportStore ──────────────────────────────────────


class TestReportStore:
    async def test_submit_and_get(self, store):
        """리포트 제출 및 조회."""
        report = _make_report()
        rid = await store.submit(report)
        assert rid == "rpt-001"

        fetched = await store.get("rpt-001")
        assert fetched is not None
        assert fetched.strategy_name == "momentum_breakout"
        assert fetched.total_return_pct == pytest.approx(15.3)
        assert fetched.sharpe_ratio == pytest.approx(1.2)
        assert fetched.win_rate == pytest.approx(0.58)

    async def test_get_nonexistent(self, store):
        """존재하지 않는 리포트 조회 시 None."""
        assert await store.get("nonexistent") is None

    async def test_list_reports(self, store):
        """리포트 목록 조회."""
        await store.submit(_make_report(report_id="rpt-001"))
        await store.submit(_make_report(report_id="rpt-002"))
        await store.submit(
            _make_report(
                report_id="rpt-003",
                strategy_name="mean_reversion",
            )
        )

        all_reports = await store.list_reports()
        assert len(all_reports) == 3

    async def test_list_reports_filter_strategy(self, store):
        """전략명으로 필터."""
        await store.submit(_make_report(report_id="rpt-001"))
        await store.submit(
            _make_report(
                report_id="rpt-002",
                strategy_name="mean_reversion",
            )
        )

        filtered = await store.list_reports(strategy_name="momentum_breakout")
        assert len(filtered) == 1
        assert filtered[0].report_id == "rpt-001"

    async def test_list_reports_filter_status(self, store):
        """상태로 필터."""
        await store.submit(_make_report(report_id="rpt-001"))
        await store.submit(
            _make_report(
                report_id="rpt-002",
                status=ReportStatus.ADOPTED,
            )
        )

        submitted = await store.list_reports(status=ReportStatus.SUBMITTED)
        assert len(submitted) == 1

    async def test_list_reports_pagination(self, store):
        """페이지네이션."""
        for i in range(5):
            await store.submit(_make_report(report_id=f"rpt-{i:03d}"))

        page1 = await store.list_reports(limit=2, offset=0)
        page2 = await store.list_reports(limit=2, offset=2)
        assert len(page1) == 2
        assert len(page2) == 2

    async def test_list_reports_same_time_follows_insertion_order(self, store):
        """같은 submitted_at은 저장 순서로 나오고 페이지 경계에서 중복·누락이 없다."""
        same_time = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
        ids = [f"rpt-{(i * 7) % 12:02d}" for i in range(12)]
        for rid in ids:
            report = _make_report(report_id=rid)
            report.submitted_at = same_time
            await store.submit(report)

        pages = [
            await store.list_reports(limit=5, offset=offset) for offset in (0, 5, 10)
        ]
        collected = [r.report_id for page in pages for r in page]
        assert collected == ids

    async def test_update_status(self, store):
        """리포트 상태 변경."""
        await store.submit(_make_report())

        await store.update_status(
            "rpt-001",
            ReportStatus.ADOPTED,
            user_notes="실전 적용 결정",
        )

        report = await store.get("rpt-001")
        assert report is not None
        assert report.status == ReportStatus.ADOPTED
        assert report.user_notes == "실전 적용 결정"
        assert report.reviewed_at is not None

    async def test_update_status_archived_no_reviewed_at(self, store):
        """보관 상태로 변경 시 reviewed_at 미설정."""
        await store.submit(_make_report())

        await store.update_status("rpt-001", ReportStatus.ARCHIVED)

        report = await store.get("rpt-001")
        assert report is not None
        assert report.status == ReportStatus.ARCHIVED
        assert report.reviewed_at is None

    @pytest.mark.parametrize(
        "target",
        [ReportStatus.ARCHIVED, ReportStatus.DRAFT, ReportStatus.SUBMITTED],
    )
    async def test_update_status_outside_review_keeps_review_record(
        self, store, db, target
    ):
        """검토 상태가 아닌 곳으로 가도 검토 시각과 메모가 남는다 (#2900)."""
        await store.submit(_make_report())
        await store.update_status("rpt-001", ReportStatus.REVIEWED, user_notes="검토")
        before = await _review_row(db)

        await store.update_status("rpt-001", target)

        assert await _review_row(db) == {
            "status": target.value,
            "user_notes": "검토",
            "reviewed_at": before["reviewed_at"],
        }
        assert before["reviewed_at"] is not None

    async def test_update_status_archived_with_notes_writes_notes(self, store, db):
        """보관에 메모 인자를 주면 그 메모를 쓰고 검토 시각은 남는다 (#2900)."""
        await store.submit(_make_report())
        await store.update_status("rpt-001", ReportStatus.REVIEWED, user_notes="검토")
        before = await _review_row(db)

        await store.update_status(
            "rpt-001", ReportStatus.ARCHIVED, user_notes="보관 사유"
        )

        assert await _review_row(db) == {
            "status": "archived",
            "user_notes": "보관 사유",
            "reviewed_at": before["reviewed_at"],
        }

    @pytest.mark.parametrize(
        "manual_clock",
        [datetime(2026, 12, 6, 7, 45, 55, 123456, tzinfo=UTC)],
        indirect=True,
    )
    async def test_archive_after_adopt_keeps_adopt_reviewed_at(
        self, store, db, manual_clock
    ):
        """채택 때 쓴 검토 시각이 보관 뒤에도 남는다 (#2900)."""
        await store.submit(_make_report())
        await store.update_status("rpt-001", ReportStatus.ADOPTED)

        await store.update_status("rpt-001", ReportStatus.ARCHIVED)

        assert await _review_row(db) == {
            "status": "archived",
            "user_notes": "",
            "reviewed_at": "2026-12-06T07:45:55.123456+00:00",
        }

    @pytest.mark.parametrize(
        "target",
        [ReportStatus.REVIEWED, ReportStatus.ADOPTED, ReportStatus.REJECTED],
    )
    @pytest.mark.parametrize(
        "manual_clock",
        [datetime(2026, 12, 7, 1, 2, 3, 456789, tzinfo=UTC)],
        indirect=True,
    )
    async def test_update_status_to_review_without_notes_clears_notes(
        self, store, db, manual_clock, target
    ):
        """검토 상태로 가면 메모 생략 시 빈 문자열, 시각은 지금 UTC다 (#2900)."""
        await store.submit(_make_report())
        await db.execute(
            "UPDATE reports SET user_notes = ?, reviewed_at = ? WHERE report_id = ?",
            ("이전", "2026-01-01T00:00:00+00:00", "rpt-001"),
        )

        await store.update_status("rpt-001", target)

        assert await _review_row(db) == {
            "status": target.value,
            "user_notes": "",
            "reviewed_at": "2026-12-07T01:02:03.456789+00:00",
        }

    @pytest.mark.parametrize(
        "manual_clock",
        [datetime(2026, 12, 6, 7, 45, 55, 123456, tzinfo=UTC)],
        indirect=True,
    )
    async def test_update_status_writes_reviewed_at_in_utc(
        self, store, db, manual_clock
    ):
        """새 검토 시각은 submitted_at과 같은 꼴의 UTC 문자열로 저장된다 (#2791)."""
        await store.submit(_make_report())

        await store.update_status("rpt-001", ReportStatus.ADOPTED)

        row = await db.fetch_one(
            "SELECT reviewed_at FROM reports WHERE report_id = ?", ("rpt-001",)
        )
        assert row is not None
        assert row["reviewed_at"] == "2026-12-06T07:45:55.123456+00:00"
        report = await store.get("rpt-001")
        assert report is not None
        assert report.reviewed_at == datetime(
            2026, 12, 6, 7, 45, 55, 123456, tzinfo=UTC
        )
        assert report.reviewed_at.utcoffset() == timedelta(0)

    async def test_legacy_naive_reviewed_at_read_as_kst(self, store, db):
        """시간대 없이 저장된 옛 검토 시각은 KST로 읽는다. 저장값은 그대로다 (#2791)."""
        kst = timezone(timedelta(hours=9))
        await store.submit(_make_report(report_id="rpt-old"))
        await store.submit(_make_report(report_id="rpt-new"))
        await db.execute(
            "UPDATE reports SET reviewed_at = ? WHERE report_id = ?",
            ("2026-01-02T16:30:00.500000", "rpt-old"),
        )
        await db.execute(
            "UPDATE reports SET reviewed_at = ? WHERE report_id = ?",
            ("2026-01-02T08:00:00+00:00", "rpt-new"),
        )

        old = await store.get("rpt-old")
        new = await store.get("rpt-new")
        assert old is not None and old.reviewed_at is not None
        assert new is not None and new.reviewed_at is not None
        assert old.reviewed_at.utcoffset() == timedelta(hours=9)
        assert old.reviewed_at == datetime(2026, 1, 2, 16, 30, 0, 500000, tzinfo=kst)
        assert new.reviewed_at.utcoffset() == timedelta(0)
        assert sorted([old.reviewed_at, new.reviewed_at]) == [
            old.reviewed_at,
            new.reviewed_at,
        ]
        row = await db.fetch_one(
            "SELECT reviewed_at FROM reports WHERE report_id = ?", ("rpt-old",)
        )
        assert row is not None
        assert row["reviewed_at"] == "2026-01-02T16:30:00.500000"

    async def test_delete(self, store):
        """리포트 삭제."""
        await store.submit(_make_report())
        await store.delete("rpt-001")

        assert await store.get("rpt-001") is None

    async def test_get_schema(self):
        """리포트 스키마 조회."""
        schema = ReportStore.get_schema()
        assert "required_fields" in schema
        assert "optional_fields" in schema
        assert "example" in schema
        assert "strategy_name" in schema["required_fields"]

    async def test_nullable_fields(self, store):
        """선택 필드 None 저장."""
        report = StrategyReport(
            report_id="rpt-null",
            strategy_name="test",
            strategy_version="0.1",
            strategy_path="strategies/test.py",
            status=ReportStatus.SUBMITTED,
            submitted_at=datetime.now(UTC),
            sharpe_ratio=None,
            max_drawdown_pct=None,
            win_rate=None,
        )
        await store.submit(report)

        fetched = await store.get("rpt-null")
        assert fetched is not None
        assert fetched.sharpe_ratio is None
        assert fetched.max_drawdown_pct is None
        assert fetched.win_rate is None


# ── Models ───────────────────────────────────────────


class TestModels:
    def test_report_status_values(self):
        """ReportStatus 값."""
        assert ReportStatus.SUBMITTED == "submitted"
        assert ReportStatus.REVIEWED == "reviewed"
        assert ReportStatus.ADOPTED == "adopted"
        assert ReportStatus.REJECTED == "rejected"
        assert ReportStatus.ARCHIVED == "archived"

    def test_strategy_report_defaults(self):
        """StrategyReport 기본값."""
        report = StrategyReport(
            report_id="rpt-001",
            strategy_name="test",
            strategy_version="1.0",
            strategy_path="strategies/test.py",
            status=ReportStatus.SUBMITTED,
            submitted_at=datetime.now(UTC),
        )
        assert report.submitted_by == "agent"
        assert report.detail_json == "{}"
        assert report.user_notes == ""


# ── PerformanceFeedback ──────────────────────────────


class TestPerformanceFeedback:
    @pytest.fixture
    def mock_trade_service(self):
        ts = AsyncMock()
        ts.get_performance = AsyncMock(
            return_value=PerformanceMetrics(
                total_trades=10,
                winning_trades=6,
                losing_trades=4,
                win_rate=0.6,
                total_pnl=50000.0,
                total_commission=1000.0,
                net_pnl=49000.0,
                avg_profit=12000.0,
                avg_loss=3000.0,
                profit_factor=2.0,
                max_drawdown=0.05,
                max_drawdown_amount=10000.0,
                sharpe_ratio=1.5,
            )
        )
        ts.get_positions = AsyncMock(
            return_value=[
                PositionSnapshot(
                    bot_id="bot1",
                    symbol="005930",
                    quantity=100,
                    avg_entry_price=50000.0,
                    realized_pnl=10000.0,
                    account_id="acc-test",
                )
            ]
        )
        ts.get_trades = AsyncMock(return_value=[])
        return ts

    @pytest.fixture
    def mock_bot_manager(self):
        bm = MagicMock()
        bm.list_bots.return_value = [
            {"bot_id": "bot1", "strategy_id": "s1"},
            {"bot_id": "bot2", "strategy_id": "s2"},
        ]
        return bm

    async def test_get_bot_performance(self, mock_trade_service, mock_bot_manager):
        """봇 성과 조회."""
        # bot_manager.get_bot이 BotConfig.account_id를 반환하도록 stub.
        mock_bot = MagicMock()
        mock_bot.config.account_id = "acc-test"
        mock_bot_manager.get_bot = MagicMock(return_value=mock_bot)

        fb = PerformanceFeedback(mock_trade_service, mock_bot_manager)
        result = await fb.get_bot_performance("bot1")

        assert result["bot_id"] == "bot1"
        assert result["metrics"]["total_trades"] == 10
        assert result["metrics"]["win_rate"] == 0.6
        assert result["metrics"]["net_pnl"] == 49000.0
        assert len(result["current_positions"]) == 1
        assert result["current_positions"][0]["symbol"] == "005930"
        # 봇 config의 account_id가 trade service로 전달 (#1218 default fallback 금지).
        mock_trade_service.get_performance.assert_awaited_with(
            account_id="acc-test", bot_id="bot1"
        )

    async def test_feedback_bot_not_found(self, mock_trade_service, mock_bot_manager):
        """봇이 없으면 BotNotFoundError raise (#1218: default fallback 금지)."""
        from ante.bot.exceptions import BotNotFoundError

        mock_bot_manager.get_bot = MagicMock(return_value=None)
        fb = PerformanceFeedback(mock_trade_service, mock_bot_manager)

        with pytest.raises(BotNotFoundError):
            await fb.get_bot_performance("missing-bot")

    async def test_get_strategy_performance(self, mock_trade_service, mock_bot_manager):
        """전략 성과 집계."""
        fb = PerformanceFeedback(mock_trade_service, mock_bot_manager)
        result = await fb.get_strategy_performance("s1")

        assert result["strategy_id"] == "s1"
        assert result["bot_count"] == 1  # bot1만 s1 전략

    async def test_get_trade_history(self, mock_trade_service, mock_bot_manager):
        """거래 이력 조회 — 봇 계좌로 스코핑 (#2136)."""
        mock_bot = MagicMock()
        mock_bot.config.account_id = "acc-test"
        mock_bot_manager.get_bot = MagicMock(return_value=mock_bot)

        fb = PerformanceFeedback(mock_trade_service, mock_bot_manager)
        result = await fb.get_trade_history("bot1", limit=50)

        assert isinstance(result, list)
        # 봇 config의 account_id가 trade service로 전달, limit 보존 (#2136).
        mock_trade_service.get_trades.assert_called_once_with(
            account_id="acc-test", bot_id="bot1", limit=50
        )
