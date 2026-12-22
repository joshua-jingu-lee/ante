"""FeedOrchestrator 단위 테스트.

mock 소스로 전체 ETL 흐름, 체크포인트 재개, 에러 처리, 파생 지표 계산을 검증한다.
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import polars as pl
import pytest

from ante.data.store import ParquetStore
from ante.feed.models.result import CollectionResult
from ante.feed.pipeline.indicator_calculator import IndicatorCalculator
from ante.feed.pipeline.orchestrator import FeedOrchestrator
from ante.feed.sources.dart import (
    DailyLimitExceededError as DARTDailyLimitError,
)
from ante.feed.sources.data_go_kr import (
    CriticalApiError as DataGoKrCriticalError,
)
from ante.feed.sources.data_go_kr import (
    DailyLimitExceededError as DataGoKrDailyLimitError,
)
from ante.feed.sources.data_go_kr import DataGoKrSource
from tests.unit.feed.datagokr_stub import (
    GATEWAY_NOT_REGISTERED,
    DataGoKrStub,
    Reply,
    gateway,
    page,
)

# ── Fixtures ─────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _disable_publication_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """#2015 publication cap을 이 파일 내에서만 중립화한다 (#2277).

    이 파일의 backfill 테스트는 mock 소스라 실제 D+1 13:00 공시 지연과 무관하다.
    cap이 끼면 ``backfill_since=어제`` 같은 상대 날짜가 wall-clock(KST 13:00
    경계)에 의존해 캘린더 flaky가 된다(KST 00:00–13:00 구간에 published_end<어제로
    range 공집합 → rows_written=0). 호출 지점인
    ``backfill_runner._last_published_date`` 를 항등(오늘 KST)으로 대체해 backfill
    range를 시각 무관하게 만든다. 파일-local autouse 이므로
    ``test_backfill_last_published_cap.py`` 의 #2015 cap 검증은 마스킹하지 않는다.
    """
    import ante.feed.pipeline.backfill_runner as br

    monkeypatch.setattr(br, "_last_published_date", lambda now_kst: now_kst.date())


def _make_data_go_kr_records(
    date_str: str = "20240101",
    symbols: list[str] | None = None,
) -> list[dict]:
    """data.go.kr 응답 형식의 mock 레코드를 생성한다."""
    syms = symbols or ["005930", "000660"]
    records = []
    for sym in syms:
        records.append(
            {
                "basDt": date_str,
                "srtnCd": sym,
                "itmsNm": f"종목{sym}",
                "mrktCtg": "KOSPI",
                "mkp": "70000",
                "hipr": "72000",
                "lopr": "69000",
                "clpr": "71000",
                "trqu": "10000000",
                "trPrc": "710000000000",
                "lstgStCnt": "5969782550",
                "mrktTotAmt": "423814400050000",
            }
        )
    return records


def _make_dart_records(
    corp_code: str = "00126380",
    year: str = "2024",
    reprt_code: str = "11011",
) -> list[dict]:
    """DART 재무제표 응답 형식의 mock 레코드를 생성한다."""
    return [
        {
            "corp_code": corp_code,
            "account_nm": "당기순이익",
            "thstrm_amount": "50,000,000,000",
            "fs_div": "CFS",
            "reprt_code": reprt_code,
            "bsns_year": year,
            "sj_div": "IS",
        },
        {
            "corp_code": corp_code,
            "account_nm": "자본총계",
            "thstrm_amount": "300,000,000,000",
            "fs_div": "CFS",
            "reprt_code": reprt_code,
            "bsns_year": year,
            "sj_div": "BS",
        },
        {
            "corp_code": corp_code,
            "account_nm": "부채총계",
            "thstrm_amount": "100,000,000,000",
            "fs_div": "CFS",
            "reprt_code": reprt_code,
            "bsns_year": year,
            "sj_div": "BS",
        },
        {
            "corp_code": corp_code,
            "account_nm": "매출액",
            "thstrm_amount": "200,000,000,000",
            "fs_div": "CFS",
            "reprt_code": reprt_code,
            "bsns_year": year,
            "sj_div": "IS",
        },
    ]


@pytest.fixture
def tmp_data_path(tmp_path: Path) -> Path:
    """테스트용 데이터 디렉토리."""
    data_path = tmp_path / "data"
    data_path.mkdir()
    feed_dir = data_path / ".feed"
    feed_dir.mkdir()
    (feed_dir / "checkpoints").mkdir()
    (feed_dir / "reports").mkdir()
    return data_path


@pytest.fixture
def mock_data_go_kr_source() -> AsyncMock:
    """data.go.kr 소스 mock."""
    source = AsyncMock()
    source.fetch = AsyncMock(return_value=_make_data_go_kr_records())
    source.rate_limiter = MagicMock()
    source.rate_limiter.is_daily_limit_reached.return_value = False
    return source


@pytest.fixture
def mock_dart_source() -> AsyncMock:
    """DART 소스 mock."""
    source = AsyncMock()
    source.fetch_corp_codes = AsyncMock(
        return_value={"00126380": "005930", "00164742": "000660"}
    )
    source.fetch_financial = AsyncMock(return_value=_make_dart_records())
    source.rate_limiter = MagicMock()
    source.rate_limiter.is_daily_limit_reached.return_value = False
    return source


@pytest.fixture
def basic_config() -> dict:
    """기본 설정."""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    return {
        "schedule": {
            "backfill_since": yesterday,
        },
        "guard": {
            "blocked_days": [],
            "blocked_hours": [],
            "pause_during_trading": False,
        },
    }


# ── Backfill 테스트 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_backfill_basic_flow(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """Backfill 기본 ETL 흐름이 정상 동작한다."""
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, basic_config)

    assert isinstance(result, CollectionResult)
    assert result.mode == "backfill"
    assert result.rows_written > 0
    assert "ohlcv" in result.data_types


@pytest.mark.asyncio
async def test_backfill_no_sources(
    tmp_data_path: Path,
    basic_config: dict,
) -> None:
    """소스가 없으면 config_errors를 보고한다."""
    orchestrator = FeedOrchestrator()

    result = await orchestrator.run_backfill(tmp_data_path, basic_config)

    assert result.mode == "backfill"
    assert len(result.config_errors) >= 1
    sources = [e.get("source") for e in result.config_errors]
    assert "data_go_kr" in sources


@pytest.mark.asyncio
async def test_backfill_checkpoint_resume(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
) -> None:
    """체크포인트가 있으면 그 이후부터 수집을 재개한다."""
    # 어제-2일부터 시작, 어제-1일까지 체크포인트 저장
    two_days_ago = (date.today() - timedelta(days=2)).isoformat()
    yesterday = (date.today() - timedelta(days=1)).isoformat()

    config = {
        "schedule": {"backfill_since": two_days_ago},
        "guard": {
            "blocked_days": [],
            "blocked_hours": [],
            "pause_during_trading": False,
        },
    }

    # 첫 번째 체크포인트를 수동 저장
    from ante.feed.pipeline.checkpoint import Checkpoint

    cp = Checkpoint(tmp_data_path / ".feed", "data_go_kr", "ohlcv")
    cp.save(yesterday)

    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, config)

    # 체크포인트 이후 날짜만 수집 시도 (오늘)
    assert result.mode == "backfill"


@pytest.mark.asyncio
async def test_backfill_daily_limit_stops(
    tmp_data_path: Path,
    basic_config: dict,
) -> None:
    """data.go.kr 일일 한도 초과 시 수집을 중단하고 결과를 반환한다."""
    source = AsyncMock()
    source.fetch = AsyncMock(side_effect=DataGoKrDailyLimitError("일일 한도 초과"))

    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, basic_config)

    assert result.mode == "backfill"
    assert any("data_go_kr" in str(e) for e in result.config_errors)


@pytest.mark.asyncio
async def test_backfill_critical_error_stops(
    tmp_data_path: Path,
    basic_config: dict,
) -> None:
    """data.go.kr Critical 에러 시 수집을 중단한다."""
    source = AsyncMock()
    source.fetch = AsyncMock(side_effect=DataGoKrCriticalError("서비스키 만료"))

    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, basic_config)

    assert any("data_go_kr" in str(e) for e in result.config_errors)


@pytest.mark.asyncio
async def test_backfill_fetch_error_skips_date(
    tmp_data_path: Path,
    basic_config: dict,
) -> None:
    """일반 에러 시 해당 날짜를 스킵하고 failures에 기록한다."""
    source = AsyncMock()
    source.fetch = AsyncMock(side_effect=RuntimeError("네트워크 오류"))

    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, basic_config)

    assert len(result.failures) > 0
    assert result.failures[0]["source"] == "data_go_kr"


# ── Daily 테스트 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_daily_basic_flow(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """Daily 기본 ETL 흐름이 정상 동작한다."""
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    result = await orchestrator.run_daily(tmp_data_path, basic_config)

    assert isinstance(result, CollectionResult)
    assert result.mode == "daily"
    assert result.target_date is not None
    assert result.rows_written > 0


@pytest.mark.asyncio
async def test_daily_no_sources(
    tmp_data_path: Path,
    basic_config: dict,
) -> None:
    """Daily에서 소스 없으면 config_errors 보고."""
    orchestrator = FeedOrchestrator()

    result = await orchestrator.run_daily(tmp_data_path, basic_config)

    assert result.mode == "daily"
    assert len(result.config_errors) >= 1


# ── 방어 가드 테스트 ─────────────────────────────────────


def test_is_blocked_by_day() -> None:
    """blocked_days에 해당하면 True를 반환한다."""
    # 2024-01-01은 월요일 (mon)
    config = {"guard": {"blocked_days": ["mon"]}}
    assert FeedOrchestrator._is_blocked(config, "2024-01-01") is True


def test_is_not_blocked_by_day() -> None:
    """blocked_days에 해당하지 않으면 False."""
    config = {"guard": {"blocked_days": ["sat", "sun"]}}
    assert FeedOrchestrator._is_blocked(config, "2024-01-01") is False


def test_is_blocked_empty_guard() -> None:
    """guard 설정이 없으면 차단되지 않는다."""
    config: dict = {}
    assert FeedOrchestrator._is_blocked(config, "2024-01-01") is False


# ── 가드 분리 (#1972): _is_blocked_day / _is_trading_paused ──────────────


def test_is_blocked_day_true_for_listed_weekday() -> None:
    """blocked_days에 해당하는 target_date 요일이면 True (skip 대상)."""
    # 2024-01-06 = 토요일
    config = {"guard": {"blocked_days": ["sat", "sun"]}}
    assert FeedOrchestrator._is_blocked_day(config, "2024-01-06") is True


def test_is_blocked_day_false_for_unlisted_weekday() -> None:
    """blocked_days에 없는 요일이면 False."""
    # 2024-01-01 = 월요일
    config = {"guard": {"blocked_days": ["sat", "sun"]}}
    assert FeedOrchestrator._is_blocked_day(config, "2024-01-01") is False


def test_is_blocked_day_ignores_trading_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    """_is_blocked_day는 현재 시각/거래시간 가드를 보지 않는다 (target_date 전용)."""
    # blocked_days가 비어 있으면, blocked_hours/pause가 설정돼 있어도 False.
    config = {
        "guard": {
            "blocked_days": [],
            "blocked_hours": ["00:00-23:59"],
            "pause_during_trading": True,
        }
    }
    assert FeedOrchestrator._is_blocked_day(config, "2024-01-01") is False


def test_is_trading_paused_true_inside_window() -> None:
    """현재 KST 시각이 거래시간 window 안이면 True (대기 대상)."""
    import ante.feed.pipeline.orchestrator as orch_mod

    # 현재 시각을 무조건 포함하는 window로 강제.
    config = {
        "guard": {
            "blocked_hours": ["00:00-23:59"],
            "pause_during_trading": True,
        }
    }
    # 종일 window이므로 실제 현재 KST 시각과 무관하게 True.
    assert orch_mod.FeedOrchestrator._is_trading_paused(config) is True


def test_is_trading_paused_false_when_disabled() -> None:
    """pause_during_trading=False면 window가 있어도 False."""
    config = {
        "guard": {
            "blocked_hours": ["00:00-23:59"],
            "pause_during_trading": False,
        }
    }
    assert FeedOrchestrator._is_trading_paused(config) is False


def test_is_trading_paused_ignores_target_date() -> None:
    """_is_trading_paused는 target_date(요일)를 인자로 받지 않는다."""
    # blocked_days만 있고 blocked_hours가 없으면 거래시간 가드는 False.
    config = {"guard": {"blocked_days": ["mon"]}}
    assert FeedOrchestrator._is_trading_paused(config) is False


def test_is_blocked_is_or_composition() -> None:
    """_is_blocked는 _is_blocked_day OR _is_trading_paused 합성(동작 보존)."""
    # day만 차단: 2024-01-06 토요일.
    day_only = {"guard": {"blocked_days": ["sat"]}}
    assert FeedOrchestrator._is_blocked(day_only, "2024-01-06") is True
    # hour만 차단: 종일 window.
    hour_only = {
        "guard": {
            "blocked_hours": ["00:00-23:59"],
            "pause_during_trading": True,
        }
    }
    assert FeedOrchestrator._is_blocked(hour_only, "2024-01-01") is True
    # 둘 다 비활성: False.
    neither = {"guard": {"blocked_days": ["sat"]}}
    assert FeedOrchestrator._is_blocked(neither, "2024-01-01") is False


# ── 파생 지표 계산 테스트 ────────────────────────────────


@pytest.mark.asyncio
async def test_compute_derived_indicators(tmp_data_path: Path) -> None:
    """PER/PBR/EPS/BPS/ROE/부채비율이 cadence-aware as-of join으로 계산된다.

    #1968: data.go.kr 일별(market_cap/shares_listed) + DART 분기(net_income/
    total_equity/total_debt)가 `(date, source)` 키로 별도 행으로 보존되므로,
    지표는 일별 행에 그 날짜 기준 가장 최근 분기 재무를 as-of 결합해 계산된다.
    """
    store = ParquetStore(base_path=tmp_data_path)

    # data.go.kr 일별 행 (분기 보고 이후 날짜) — 재무 컬럼은 null.
    daily_df = pl.DataFrame(
        {
            "date": [date(2024, 12, 31)],
            "symbol": ["005930"],
            "market_cap": [400_000_000_000_000],
            "shares_listed": [5_969_782_550],
            "source": ["data_go_kr"],
        }
    )
    # DART 분기 행 (분기말) — 가격/주식수 컬럼은 null.
    quarterly_df = pl.DataFrame(
        {
            "date": [date(2024, 9, 30)],
            "symbol": ["005930"],
            "net_income": [50_000_000_000_000],
            "total_equity": [300_000_000_000_000],
            "total_debt": [100_000_000_000_000],
            "source": ["dart"],
        }
    )

    store.write("005930", "krx", daily_df, data_type="fundamental")
    store.write("005930", "krx", quarterly_df, data_type="fundamental")

    calculator = IndicatorCalculator()
    rows = calculator.compute(store, ["005930"])

    # 지표 write-back은 기존 일별 행을 같은 natural key로 in-place overwrite하므로
    # net-new 저장 행 수 = 0(#1993). 데이터 정확성은 아래 비율 assert로 검증한다.
    assert rows == 0

    # 결과 읽기 — 지표는 일별(data_go_kr) 행에 부여된다.
    result = store.read("005930", "krx", data_type="fundamental")
    assert not result.is_empty()

    daily = result.filter(pl.col("source") == "data_go_kr")
    assert len(daily) == 1
    row = daily.row(0, named=True)

    # PER = 시가총액 / 순이익 (as-of 2024-09-30 분기 재무)
    expected_per = 400_000_000_000_000 / 50_000_000_000_000
    assert abs(row["per"] - expected_per) < 0.01

    # PBR = 시가총액 / 자본총계
    expected_pbr = 400_000_000_000_000 / 300_000_000_000_000
    assert abs(row["pbr"] - expected_pbr) < 0.01

    # EPS = 순이익 / 상장주식수
    expected_eps = 50_000_000_000_000 / 5_969_782_550
    assert abs(row["eps"] - expected_eps) < 1.0

    # BPS = 자본총계 / 상장주식수
    expected_bps = 300_000_000_000_000 / 5_969_782_550
    assert abs(row["bps"] - expected_bps) < 1.0

    # ROE = 순이익 / 자본총계
    expected_roe = 50_000_000_000_000 / 300_000_000_000_000
    assert abs(row["roe"] - expected_roe) < 0.0001

    # 부채비율 = 부채총계 / 자본총계
    expected_dte = 100_000_000_000_000 / 300_000_000_000_000
    assert abs(row["debt_to_equity"] - expected_dte) < 0.0001


@pytest.mark.asyncio
async def test_compute_derived_zero_division(tmp_data_path: Path) -> None:
    """분모가 0이면 파생 지표가 None이 된다 (#1968 as-of join 경로)."""
    store = ParquetStore(base_path=tmp_data_path)

    daily_df = pl.DataFrame(
        {
            "date": [date(2024, 12, 31)],
            "symbol": ["005930"],
            "market_cap": [400_000_000_000_000],
            "shares_listed": [0],  # 0으로 나누기 (EPS/BPS 분모)
            "source": ["data_go_kr"],
        }
    )
    quarterly_df = pl.DataFrame(
        {
            "date": [date(2024, 9, 30)],
            "symbol": ["005930"],
            "net_income": [0],  # 0으로 나누기 (PER 분모)
            "total_equity": [0],  # 0으로 나누기 (PBR/ROE/부채비율 분모)
            "total_debt": [100_000_000_000_000],
            "source": ["dart"],
        }
    )

    store.write("005930", "krx", daily_df, data_type="fundamental")
    store.write("005930", "krx", quarterly_df, data_type="fundamental")

    calculator = IndicatorCalculator()
    calculator.compute(store, ["005930"])

    result = store.read("005930", "krx", data_type="fundamental")
    row = result.filter(pl.col("source") == "data_go_kr").row(0, named=True)

    # 분모 0이면 None
    assert row["per"] is None
    assert row["pbr"] is None
    assert row["eps"] is None
    assert row["bps"] is None
    assert row["roe"] is None
    assert row["debt_to_equity"] is None


@pytest.mark.asyncio
async def test_compute_derived_missing_columns(tmp_data_path: Path) -> None:
    """분기(DART) 소스가 없으면 graceful하게 0을 반환한다 (#1968).

    data.go.kr 일별 행만 있고 DART 분기 행이 없으면, as-of 결합 대상이 없으므로
    지표를 부여하지 않고 0을 반환한다(에러 없이).
    """
    store = ParquetStore(base_path=tmp_data_path)

    # data.go.kr 일별 행만 존재 (DART 분기 행 없음).
    daily_df = pl.DataFrame(
        {
            "date": [date(2024, 12, 31)],
            "symbol": ["005930"],
            "market_cap": [400_000_000_000_000],
            "shares_listed": [5_969_782_550],
            "source": ["data_go_kr"],
        }
    )

    store.write("005930", "krx", daily_df, data_type="fundamental")

    calculator = IndicatorCalculator()
    # 에러 없이 실행되고, 분기 소스 부재로 0을 반환해야 함.
    rows = calculator.compute(store, ["005930"])
    assert rows == 0


# ── DART 수집 테스트 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_backfill_with_dart(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    mock_dart_source: AsyncMock,
) -> None:
    """Backfill에서 DART 수집이 함께 동작한다."""
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    config = {
        "schedule": {"backfill_since": yesterday},
        "guard": {
            "blocked_days": [],
            "blocked_hours": [],
            "pause_during_trading": False,
        },
    }

    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        dart_source=mock_dart_source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, config)

    assert result.mode == "backfill"
    assert "fundamental" in result.data_types


@pytest.mark.asyncio
async def test_dart_daily_limit_handled(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """DART 일일 한도 초과 시 config_errors에 기록한다."""
    dart_source = AsyncMock()
    dart_source.fetch_corp_codes = AsyncMock(
        side_effect=DARTDailyLimitError("DART 일일 한도 초과")
    )

    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        dart_source=dart_source,
        store=store,
    )

    result = await orchestrator.run_backfill(tmp_data_path, basic_config)

    assert any("dart" in str(e).lower() for e in result.config_errors)


# ── 리포트 생성 테스트 ───────────────────────────────────


@pytest.mark.asyncio
async def test_report_generated(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """수집 완료 후 리포트 파일이 생성된다."""
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    await orchestrator.run_backfill(tmp_data_path, basic_config)

    reports_dir = tmp_data_path / ".feed" / "reports"
    report_files = list(reports_dir.glob("*.json"))
    assert len(report_files) >= 1


@pytest.mark.asyncio
async def test_daily_report_generated(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """Daily 수집 후 리포트 파일이 생성된다."""
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    await orchestrator.run_daily(tmp_data_path, basic_config)

    reports_dir = tmp_data_path / ".feed" / "reports"
    report_files = list(reports_dir.glob("*.json"))
    assert len(report_files) >= 1


# ── 데이터 저장 검증 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_ohlcv_written_to_store(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """OHLCV 데이터가 ParquetStore에 올바르게 저장된다."""
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    await orchestrator.run_daily(tmp_data_path, basic_config)

    # 심볼 디렉토리 확인
    ohlcv_path = tmp_data_path / "ohlcv" / "1d"
    if ohlcv_path.exists():
        symbol_dirs = list(ohlcv_path.iterdir())
        assert len(symbol_dirs) > 0


@pytest.mark.asyncio
async def test_fundamental_written_to_store(
    tmp_data_path: Path,
    mock_data_go_kr_source: AsyncMock,
    basic_config: dict,
) -> None:
    """FUNDAMENTAL 데이터가 ParquetStore에 올바르게 저장된다."""
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(
        data_go_kr_source=mock_data_go_kr_source,
        store=store,
    )

    await orchestrator.run_daily(tmp_data_path, basic_config)

    # fundamental 디렉토리 확인
    fund_path = tmp_data_path / "fundamental" / "KRX"
    if fund_path.exists():
        symbol_dirs = list(fund_path.iterdir())
        assert len(symbol_dirs) > 0


# ── Lock: OS 파일 잠금 (#3181·#3182) — 실제 신호를 보내지 않는다 ──────────
#
# 쥔 수집은 같은 프로세스의 다른 fd 로 흉내 낸다(커널 잠금은 열린 파일 기술
# 단위라 두 fd 가 두 프로세스와 같은 판정이다). 「죽음」은 fd 닫기로 대신한다.

_PID_T_OVERFLOW = "99999999999999999999"


@pytest.fixture
def no_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    """``os.kill`` 이 불리면 실패하는 모의(실제 신호 없음)."""
    import ante.feed.pipeline.orchestrator as orch_mod

    def _forbidden(pid: int, sig: int) -> None:
        raise AssertionError(f"os.kill({pid}, {sig}) 호출 금지")

    monkeypatch.setattr(orch_mod.os, "kill", _forbidden)


def _held(fd: object) -> bool:
    """획득 결과가 fd(정수, bool 아님)인지."""
    return type(fd) is int


def _hold(lock_path: Path, content: bytes | None = None) -> int:
    """다른 수집이 잠금을 쥔 것처럼 fd 를 열어 배타 잠금을 건다."""
    import fcntl
    import os

    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if content is not None:
        os.ftruncate(fd, 0)
        os.write(fd, content)
    return fd


def _record_fds(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    """모듈의 ``os.open``·``os.close`` 를 감싸 연 fd 와 닫은 fd 를 기록한다."""
    import os

    import ante.feed.pipeline.orchestrator as orch_mod

    opened: list[int] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close

    def _open(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        fd = real_open(path, flags, mode)
        opened.append(fd)
        return fd

    def _close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(orch_mod.os, "open", _open)
    monkeypatch.setattr(orch_mod.os, "close", _close)
    return opened, closed


def test_acquire_and_release_lock(tmp_path: Path, no_kill: None) -> None:
    """해제 뒤에도 lock 파일은 남고 다시 획득된다."""
    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()

    fd = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(fd)
    assert (feed_dir / "lock").exists()

    FeedOrchestrator._release_lock(fd)
    assert (feed_dir / "lock").exists()

    again = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(again)
    FeedOrchestrator._release_lock(again)


def test_acquire_lock_records_current_pid(tmp_path: Path, no_kill: None) -> None:
    """획득하면 fd 를 돌려주고 lock 파일의 값은 자기 PID(십진 문자열)다."""
    import os

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()

    fd = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(fd)
    assert (feed_dir / "lock").read_text() == str(os.getpid())
    FeedOrchestrator._release_lock(fd)


def test_acquire_lock_blocked_when_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """같은 프로세스가 쥔 동안 둘째 획득은 거부되고, 첫 fd 를 닫으면 획득된다.

    거부된 획득은 자기가 연 fd 를 닫는다.
    """
    import os

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()

    first = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(first)

    with monkeypatch.context() as m:
        opened, closed = _record_fds(m)
        assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert len(opened) == 1
    assert opened[0] in closed
    assert (feed_dir / "lock").read_text() == str(os.getpid())

    FeedOrchestrator._release_lock(first)
    again = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(again)
    FeedOrchestrator._release_lock(again)


@pytest.mark.parametrize(
    "value",
    [
        "SELF",
        "PARENT",
        b"0",
        b"-1",
        b"",
        b"notapid",
        b"\xff\xfe",
        _PID_T_OVERFLOW.encode(),
    ],
)
def test_acquire_lock_ignores_leftover_value(
    tmp_path: Path, no_kill: None, value: str | bytes
) -> None:
    """쥔 수집이 없으면 남은 값(자기 PID 포함)과 무관하게 신호 없이 획득한다."""
    import os

    if value == "SELF":
        raw = str(os.getpid()).encode()
    elif value == "PARENT":
        raw = str(os.getppid()).encode()
    else:
        assert isinstance(value, bytes)
        raw = value
    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    (feed_dir / "lock").write_bytes(raw)

    fd = FeedOrchestrator._acquire_lock(feed_dir)

    assert _held(fd)
    assert (feed_dir / "lock").read_text() == str(os.getpid())
    FeedOrchestrator._release_lock(fd)


def test_acquire_lock_read_only_and_write_fds_block_each_other(
    tmp_path: Path, no_kill: None
) -> None:
    """읽기 전용 fd 의 배타 잠금과 쓰기 fd 의 잠금은 서로 막는다."""
    import fcntl
    import os

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    lock_path.write_bytes(b"")

    reader = os.open(lock_path, os.O_RDONLY)
    try:
        fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert FeedOrchestrator._acquire_lock(feed_dir) is None
    finally:
        os.close(reader)

    fd = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(fd)
    reader = os.open(lock_path, os.O_RDONLY)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(reader)
        FeedOrchestrator._release_lock(fd)


@pytest.mark.asyncio
async def test_concurrent_run_blocked(
    tmp_data_path: Path,
    basic_config: dict,
    no_kill: None,
) -> None:
    """다른 fd 가 쥔 동안 run_backfill 은 거부되고 쥔 쪽 파일 바이트는 그대로다."""
    import os

    lock_path = tmp_data_path / ".feed" / "lock"
    holder = _hold(lock_path, b"4242")
    try:
        orchestrator = FeedOrchestrator()
        result = await orchestrator.run_backfill(tmp_data_path, basic_config)

        assert result.config_errors == [{"error": "다른 수집 프로세스가 이미 실행 중"}]
        assert lock_path.read_bytes() == b"4242"
    finally:
        os.close(holder)


def test_acquire_lock_race_between_open_and_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """A 가 연 직후·잠그기 전에 B 가 획득하면 둘 중 정확히 하나만 fd 를 받는다."""
    import os

    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    real_open = os.open
    started: list[bool] = []
    inner: list[int | None] = []

    def _open(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        fd = real_open(path, flags, mode)
        if not started:
            started.append(True)
            inner.append(FeedOrchestrator._acquire_lock(feed_dir))
        return fd

    with monkeypatch.context() as m:
        m.setattr(orch_mod.os, "open", _open)
        outer = FeedOrchestrator._acquire_lock(feed_dir)

    results = [outer, inner[0]]
    assert sum(_held(r) for r in results) == 1
    for r in results:
        if _held(r):
            assert isinstance(r, int)
            FeedOrchestrator._release_lock(r)


def test_acquire_lock_refused_after_lock_before_pid_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """A 가 잠근 뒤·PID 를 쓰기 전(빈 파일)에 B 가 획득하면 B 는 거부된다."""
    import os

    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    real_write = os.write
    inner: list[object] = []

    def _write(fd: int, data: bytes) -> int:
        if not inner:
            inner.append((feed_dir / "lock").read_bytes())
            inner.append(FeedOrchestrator._acquire_lock(feed_dir))
        return real_write(fd, data)

    with monkeypatch.context() as m:
        m.setattr(orch_mod.os, "write", _write)
        outer = FeedOrchestrator._acquire_lock(feed_dir)

    assert inner == [b"", None]
    assert _held(outer)
    assert (feed_dir / "lock").read_text() == str(os.getpid())
    assert isinstance(outer, int)
    FeedOrchestrator._release_lock(outer)


@pytest.mark.asyncio
async def test_refused_run_keeps_holder_lock(
    tmp_data_path: Path, basic_config: dict, no_kill: None
) -> None:
    """거부된 run_daily 뒤에도 쥔 쪽 잠금은 유지되고 파일 바이트는 그대로다."""
    feed_dir = tmp_data_path / ".feed"
    holder = FeedOrchestrator._acquire_lock(feed_dir)
    assert isinstance(holder, int)
    before = (feed_dir / "lock").read_bytes()
    try:
        result = await FeedOrchestrator().run_daily(tmp_data_path, basic_config)

        assert result.config_errors == [{"error": "다른 수집 프로세스가 이미 실행 중"}]
        assert FeedOrchestrator._acquire_lock(feed_dir) is None
        assert (feed_dir / "lock").read_bytes() == before
    finally:
        FeedOrchestrator._release_lock(holder)


def test_release_closes_only_given_fd(tmp_path: Path, no_kill: None) -> None:
    """같은 파일을 연 다른 fd 를 해제해도 쥔 쪽의 잠금은 풀리지 않는다."""
    import os

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    holder = FeedOrchestrator._acquire_lock(feed_dir)
    assert isinstance(holder, int)
    before = (feed_dir / "lock").read_bytes()

    other = os.open(feed_dir / "lock", os.O_RDONLY)
    FeedOrchestrator._release_lock(other)

    assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert (feed_dir / "lock").read_bytes() == before
    FeedOrchestrator._release_lock(holder)


def test_acquire_lock_flock_error_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """잠금을 지원하지 않는 파일 시스템(ENOLCK)이면 예외 없이 거부하고 fd 를 닫는다."""
    import errno

    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    opened, closed = _record_fds(monkeypatch)

    def _enolck(fd: int, op: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(orch_mod.fcntl, "flock", _enolck)

    assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert len(opened) == 1
    assert opened[0] in closed


def test_acquire_lock_mkdir_error_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """``.feed`` 디렉터리를 만들지 못하면 예외 없이 거부한다."""

    def _deny(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "mkdir", _deny)

    assert FeedOrchestrator._acquire_lock(tmp_path / ".feed") is None


@pytest.mark.parametrize("mode", ["daily", "backfill"])
@pytest.mark.parametrize("outcome", ["ok", "error", "cancel"])
@pytest.mark.asyncio
async def test_lock_file_kept_and_reacquired_after_run(
    tmp_data_path: Path,
    basic_config: dict,
    monkeypatch: pytest.MonkeyPatch,
    no_kill: None,
    mode: str,
    outcome: str,
) -> None:
    """실행이 정상·예외·취소로 끝나도 lock 파일은 남고 다시 획득된다."""
    import asyncio

    orchestrator = FeedOrchestrator()
    runner = (
        orchestrator._daily_runner if mode == "daily" else orchestrator._backfill_runner
    )
    raised: BaseException | None = {
        "ok": None,
        "error": RuntimeError("boom"),
        "cancel": asyncio.CancelledError(),
    }[outcome]
    if raised is None:
        runner.run = AsyncMock(return_value=MagicMock(spec=CollectionResult))  # type: ignore[method-assign]
    else:
        runner.run = AsyncMock(side_effect=raised)  # type: ignore[method-assign]
    monkeypatch.setattr(orchestrator, "_save_report", MagicMock())
    run = orchestrator.run_daily if mode == "daily" else orchestrator.run_backfill

    if raised is None:
        await run(tmp_data_path, basic_config)
    else:
        with pytest.raises(type(raised)):
            await run(tmp_data_path, basic_config)

    runner.run.assert_awaited_once()
    assert (tmp_data_path / ".feed" / "lock").exists()
    fd = FeedOrchestrator._acquire_lock(tmp_data_path / ".feed")
    assert _held(fd)
    assert isinstance(fd, int)
    FeedOrchestrator._release_lock(fd)


def test_lock_fd_is_not_inheritable(tmp_path: Path, no_kill: None) -> None:
    """잠금 fd 는 하위 프로세스에 상속되지 않는다."""
    import os

    fd = FeedOrchestrator._acquire_lock(tmp_path / ".feed")
    assert isinstance(fd, int)
    try:
        assert os.get_inheritable(fd) is False
    finally:
        FeedOrchestrator._release_lock(fd)


@pytest.mark.parametrize(
    ("content", "expected"),
    [(b"4242", "PID=4242"), (b"garbage", "PID=알 수 없음"), (b"", "PID=알 수 없음")],
)
def test_refusal_log_names_holder_pid(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    no_kill: None,
    content: bytes,
    expected: str,
) -> None:
    """거부 로그에 쥔 쪽의 PID 를, 값이 10진수가 아니면 「알 수 없음」을 남긴다."""
    import logging
    import os

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    holder = _hold(feed_dir / "lock", content)
    try:
        with caplog.at_level(logging.ERROR):
            assert FeedOrchestrator._acquire_lock(feed_dir) is None
        messages = [r.getMessage() for r in caplog.records]
        refusal = "다른 수집 프로세스가 실행 중"
        assert any(refusal in m and expected in m for m in messages)
    finally:
        os.close(holder)


def test_acquire_lock_unwritable_file_locks_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """쓸 수 없는 기존 파일은 읽기 전용으로 잠그고 값을 바꾸지 않는다."""
    import os

    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    lock_path.write_bytes(b"12345")
    real_open = os.open

    def _open(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        if flags & os.O_RDWR:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(orch_mod.os, "open", _open)

    fd = FeedOrchestrator._acquire_lock(feed_dir)
    assert _held(fd)
    assert isinstance(fd, int)
    assert lock_path.read_bytes() == b"12345"
    assert FeedOrchestrator._acquire_lock(feed_dir) is None
    FeedOrchestrator._release_lock(fd)


def test_acquire_lock_unreadable_is_refused_and_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """쓰기로도 읽기로도 열 수 없으면 예외 없이 거부하고 파일 바이트를 남긴다."""
    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    lock_path.write_bytes(b"12345")

    def _deny(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        raise PermissionError(13, "Permission denied", str(path))

    with monkeypatch.context() as m:
        m.setattr(orch_mod.os, "open", _deny)
        assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert lock_path.read_bytes() == b"12345"


@pytest.mark.parametrize("failing", ["ftruncate", "write"])
def test_acquire_lock_pid_write_error_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None, failing: str
) -> None:
    """PID 를 쓰다 실패하면 예외 없이 거부하고 fd 를 닫는다."""
    import errno

    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()

    def _fail(*args: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as m:
        opened, closed = _record_fds(m)
        m.setattr(orch_mod.os, failing, _fail)
        assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert len(opened) == 1
    assert opened[0] in closed
    fd = FeedOrchestrator._acquire_lock(feed_dir)
    assert isinstance(fd, int)
    FeedOrchestrator._release_lock(fd)


def test_acquire_lock_directory_is_refused(tmp_path: Path, no_kill: None) -> None:
    """lock 경로가 디렉터리이면(EISDIR) 예외 없이 거부하고 디렉터리를 남긴다."""
    feed_dir = tmp_path / ".feed"
    (feed_dir / "lock").mkdir(parents=True)

    assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert (feed_dir / "lock").is_dir()


def test_acquire_lock_dangling_symlink_is_refused_without_creating_target(
    tmp_path: Path, no_kill: None
) -> None:
    """없는 대상을 가리키는 링크는 거부하고 대상을 만들지 않으며 링크를 남긴다."""
    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    target = tmp_path / "missing-target"
    lock_path.symlink_to(target)

    assert FeedOrchestrator._acquire_lock(feed_dir) is None

    assert not target.exists()
    assert not os.path.lexists(target)
    assert lock_path.is_symlink()


def test_acquire_lock_symlink_into_missing_dir_is_refused(
    tmp_path: Path, no_kill: None
) -> None:
    """마지막 구성 요소가 링크이면 대상의 디렉터리가 없어도 거부하고 링크를 남긴다."""
    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    lock_path.symlink_to(tmp_path / "missing-dir" / "lock")

    assert FeedOrchestrator._acquire_lock(feed_dir) is None
    assert lock_path.is_symlink()
    assert not (tmp_path / "missing-dir").exists()


def test_acquire_lock_symlink_to_file_keeps_target_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """내용 있는 파일로의 링크는 재열기 없이 거부하고 대상을 그대로 둔다."""
    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"important line 1\nimportant line 2\n")
    lock_path.symlink_to(victim)
    real_open = os.open
    flags_seen: list[int] = []

    def _open(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        flags_seen.append(flags)
        return real_open(path, flags, mode)

    with monkeypatch.context() as m:
        m.setattr(orch_mod.os, "open", _open)
        assert FeedOrchestrator._acquire_lock(feed_dir) is None

    assert victim.read_bytes() == b"important line 1\nimportant line 2\n"
    assert lock_path.is_symlink()
    assert len(flags_seen) == 1
    assert flags_seen[0] & os.O_RDWR


def test_acquire_lock_read_only_reopen_refuses_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_kill: None
) -> None:
    """쓰기 열기가 권한으로 막혀 읽기로 다시 열 때도 링크는 따라가지 않고 거부한다."""
    import ante.feed.pipeline.orchestrator as orch_mod

    feed_dir = tmp_path / ".feed"
    feed_dir.mkdir()
    lock_path = feed_dir / "lock"
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"12345")
    lock_path.symlink_to(victim)
    real_open = os.open

    def _open(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        if flags & os.O_RDWR:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, mode)

    with monkeypatch.context() as m:
        m.setattr(orch_mod.os, "open", _open)
        assert FeedOrchestrator._acquire_lock(feed_dir) is None

    assert victim.read_bytes() == b"12345"
    assert lock_path.is_symlink()


def test_acquire_lock_follows_symlinked_feed_dir(tmp_path: Path, no_kill: None) -> None:
    """``.feed`` 자체가 디렉터리를 가리키는 링크이면 지금처럼 획득하고 PID를 쓴다."""
    real_dir = tmp_path / "real-feed"
    real_dir.mkdir()
    feed_dir = tmp_path / ".feed"
    feed_dir.symlink_to(real_dir, target_is_directory=True)

    fd = FeedOrchestrator._acquire_lock(feed_dir)

    assert _held(fd)
    assert isinstance(fd, int)
    assert (real_dir / "lock").read_text() == str(os.getpid())
    FeedOrchestrator._release_lock(fd)


@pytest.mark.asyncio
async def test_run_daily_treats_fd_zero_as_acquired(
    tmp_data_path: Path,
    basic_config: dict,
    monkeypatch: pytest.MonkeyPatch,
    no_kill: None,
) -> None:
    """획득이 fd 0 을 돌려줘도 run_daily 는 러너까지 진행하고 0 을 해제한다."""
    released: list[int] = []
    monkeypatch.setattr(
        FeedOrchestrator, "_acquire_lock", staticmethod(lambda feed_dir: 0)
    )
    monkeypatch.setattr(
        FeedOrchestrator, "_release_lock", staticmethod(released.append)
    )
    orchestrator = FeedOrchestrator()
    sentinel = MagicMock(spec=CollectionResult)
    orchestrator._daily_runner.run = AsyncMock(return_value=sentinel)  # type: ignore[method-assign]
    monkeypatch.setattr(orchestrator, "_save_report", MagicMock())

    result = await orchestrator.run_daily(tmp_data_path, basic_config)

    assert result is sentinel
    orchestrator._daily_runner.run.assert_awaited_once()
    assert released == [0]


# ── 실제 DataGoKrSource: 둘째 페이지의 한도·인증 오류 (#3710) ─────────────────

_D1 = "2024-03-04"
_D2 = "2024-03-05"
_STOPPING_REPLIES = {
    "429-22": Reply(
        429, gateway("22", "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR")
    ),
    "403-30": Reply(403, GATEWAY_NOT_REGISTERED),
}


@pytest.fixture
def stub_source(
    dg_stub: DataGoKrStub, monkeypatch: pytest.MonkeyPatch
) -> DataGoKrSource:
    """127.0.0.1 서버를 부르는 실제 소스. 대기는 0초, 백필은 두 날짜."""
    import ante.feed.pipeline.backfill_runner as br

    monkeypatch.setattr(
        DataGoKrSource, "_backoff_delay", staticmethod(lambda *a, **k: 0.0)
    )
    monkeypatch.setattr(
        br, "_last_published_date", lambda now_kst: date.fromisoformat(_D2)
    )
    return DataGoKrSource(api_key="TEST+KEY/FAKE==", base_url=dg_stub.base_url)


def _first_page() -> Reply:
    item = _make_data_go_kr_records("20240304", ["005930"])[0]
    return Reply(200, page([item], 2, 1))


def _since(day: str) -> dict:
    return {
        "schedule": {"backfill_since": day},
        "guard": {
            "blocked_days": [],
            "blocked_hours": [],
            "pause_during_trading": False,
        },
    }


def _last_checkpoint(data_path: Path) -> str | None:
    from ante.feed.pipeline.checkpoint import Checkpoint

    return Checkpoint(data_path / ".feed", "data_go_kr", "ohlcv").get_last_date()


@pytest.mark.parametrize("reply_id", sorted(_STOPPING_REPLIES))
async def test_backfill_second_page_stop_keeps_date_unsaved(
    tmp_data_path: Path,
    dg_stub: DataGoKrStub,
    stub_source: DataGoKrSource,
    reply_id: str,
) -> None:
    """둘째 페이지의 22·30은 config_errors로 가고 어느 날짜도 저장되지 않는다."""
    dg_stub.script(_first_page(), _STOPPING_REPLIES[reply_id])
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(data_go_kr_source=stub_source, store=store)

    result = await orchestrator.run_backfill(tmp_data_path, _since(_D1))

    assert [e["source"] for e in result.config_errors if e.get("source") != "dart"] == [
        "data_go_kr"
    ]
    assert result.failures == []
    assert result.rows_written == 0
    assert _last_checkpoint(tmp_data_path) is None
    assert [q["basDt"] for _, q in dg_stub.requests] == ["20240304", "20240304"]
    assert [q["pageNo"] for _, q in dg_stub.requests] == ["1", "2"]


async def test_backfill_second_page_bodiless_500_is_failure_and_moves_on(
    tmp_data_path: Path,
    dg_stub: DataGoKrStub,
    stub_source: DataGoKrSource,
) -> None:
    """본문 없는 500은 일반 오류다: failures에 남고 다음 날짜를 부른다."""
    dg_stub.script(_first_page(), Reply(500))
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(data_go_kr_source=stub_source, store=store)

    result = await orchestrator.run_backfill(tmp_data_path, _since(_D1))

    assert [e for e in result.config_errors if e.get("source") == "data_go_kr"] == []
    assert [f["date"] for f in result.failures if f["source"] == "data_go_kr"] == [
        _D1,
        _D2,
    ]
    assert result.rows_written == 0
    assert _last_checkpoint(tmp_data_path) is None
    assert [q["basDt"] for _, q in dg_stub.requests] == ["20240304"] * 4 + [
        "20240305"
    ] * 3


@pytest.mark.parametrize("reply_id", sorted(_STOPPING_REPLIES))
async def test_daily_stop_is_config_error(
    tmp_data_path: Path,
    dg_stub: DataGoKrStub,
    stub_source: DataGoKrSource,
    reply_id: str,
) -> None:
    """일별 수집도 22·30을 config_errors에 적고 failures에 넣지 않는다."""
    dg_stub.script(_first_page(), _STOPPING_REPLIES[reply_id])
    store = ParquetStore(base_path=tmp_data_path)
    orchestrator = FeedOrchestrator(data_go_kr_source=stub_source, store=store)

    result = await orchestrator.run_daily(tmp_data_path, _since(_D1), target_date=_D1)

    assert [e["source"] for e in result.config_errors if e.get("source") != "dart"] == [
        "data_go_kr"
    ]
    assert [f for f in result.failures if f["source"] == "data_go_kr"] == []
    assert result.rows_written == 0
    assert len(dg_stub.requests) == 2
