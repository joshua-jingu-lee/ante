"""백테스트 실행 설정 및 데이터셋 메타정보."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BacktestConfig:
    """백테스트 실행 설정."""

    strategy_path: str = ""
    symbols: list[str] = field(default_factory=list)
    timeframe: str = "1d"
    exchange: str = "KRX"
    """데이터 조회와 가상 체결의 거래소. `BacktestService._validate_config`가
    정규 거래소 코드가 아니면 거부한다(dataclass 자체는 검증하지 않는다)."""
    start_date: str = ""
    end_date: str = ""
    initial_balance: float = 10_000_000.0
    buy_commission_rate: float = 0.00015
    """`kis-domestic` 프리셋(`account/presets.py`)의 값과 같은 리터럴이다.
    계좌를 읽지 않는다."""
    sell_commission_rate: float = 0.00195
    """`kis-domestic` 프리셋(`account/presets.py`)의 값과 같은 리터럴이다.
    계좌를 읽지 않는다."""
    slippage_rate: float = 0.001
    data_paths: list[str] = field(default_factory=lambda: ["data/"])
    """첫 항목만 데이터 읽기와 결과 저장에 쓴다. 서비스의 경로에서는 설정에
    `data_paths`가 없으면 `data_path`나 서비스의 데이터 경로 하나로 채운다."""


@dataclass(frozen=True)
class DatasetInfo:
    """로드된 데이터셋 메타정보 (불변)."""

    symbol: str = ""
    timeframe: str = ""
    row_count: int = 0
    start_date: str = ""
    """적재한 첫 행의 `timestamp`의 문자열. 빈 데이터면 `""`."""
    end_date: str = ""
    """적재한 끝 행의 `timestamp`의 문자열. 빈 데이터면 `""`."""
    data_dir: str = ""
    """종목의 데이터 디렉터리의 경로(`ohlcv/<타임프레임>/<거래소>/<종목>`)."""
    file_count: int = 0
    """`data_dir`의 `*.parquet` 파일 수(적재한 기간과 무관하다)."""
