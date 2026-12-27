"""CSV 파일에서 데이터를 수동 주입하는 모듈 (ante feed inject)."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import polars as pl

from ante.core.market_data_vocab import symbol_fits, symbol_shape
from ante.feed.transform.validate import validate_business, validate_schema

if TYPE_CHECKING:
    from ante.data.normalizer import DataNormalizer
    from ante.data.store import ParquetStore

logger = logging.getLogger(__name__)

_MAX_SYMBOL_BYTES = 255

_OHLCV_REQUIRED_FIELDS = ["timestamp", "open", "high", "low", "close", "volume"]


class InjectSymbolError(ValueError):
    """주입할 수 없는 종목. 꼴이 다르거나 저장소의 경로가 되지 않는다."""

    code = "FEED_INJECT_INVALID_SYMBOL"


class FeedInjector:
    """외부 CSV 파일이나 DataFrame에서 과거 데이터를 DataStore에 주입한다.

    동작 순서:
      1. CSV 파일 로드 (또는 DataFrame 직접 수신)
      2. Normalizer로 스키마 정규화 (source에 따라 선택)
      3. 4계층 검증 (transform/validate.py) — 스키마 + 비즈니스 계층
      4. ParquetStore.write()로 저장
    """

    def __init__(self, store: ParquetStore, normalizer: DataNormalizer) -> None:
        self._store = store
        self._normalizer = normalizer

    def inject_csv(
        self,
        path: str | Path,
        symbol: str,
        timeframe: str = "1d",
        source: str = "external",
        format_hint: str | None = None,
        exchange: str = "KRX",
    ) -> int:
        """CSV 파일을 읽어 ``exchange`` 의 경로에 주입한다.

        Returns:
            주입된 행 수.

        Raises:
            FileNotFoundError: CSV 파일이 존재하지 않을 때.
            ValueError: 종목이나 거래소가 잘못됐거나 스키마 검증 실패 시.
        """
        self._check_symbol(symbol, timeframe, exchange)
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"CSV 파일을 찾을 수 없습니다: {path}")

        df = pl.read_csv(str(path))
        if df.is_empty():
            logger.warning("빈 CSV 파일: %s", path)
            return 0

        normalized = self._normalizer.normalize(
            df, source=source, format_hint=format_hint
        )
        normalized = normalized.with_columns(pl.lit(symbol).alias("symbol"))

        self._validate(normalized)

        self._store.write(symbol, timeframe, normalized, exchange=exchange)
        logger.info(
            "CSV 주입 완료: %d행, %s → %s/%s",
            len(normalized),
            path.name,
            symbol,
            timeframe,
        )
        return len(normalized)

    def inject_dataframe(
        self,
        df: pl.DataFrame,
        symbol: str,
        timeframe: str = "1d",
        source: str = "external",
        exchange: str = "KRX",
    ) -> int:
        """DataFrame을 ``exchange`` 의 경로에 직접 주입한다.

        Returns:
            주입된 행 수.

        Raises:
            ValueError: 종목이나 거래소가 잘못됐거나 스키마 검증 실패 시.
        """
        self._check_symbol(symbol, timeframe, exchange)
        if df.is_empty():
            return 0

        if "symbol" not in df.columns:
            df = df.with_columns(pl.lit(symbol).alias("symbol"))
        if "source" not in df.columns:
            df = df.with_columns(pl.lit(source).alias("source"))

        self._validate(df)

        self._store.write(symbol, timeframe, df, exchange=exchange)
        logger.info("DataFrame 주입 완료: %d행, %s/%s", len(df), symbol, timeframe)
        return len(df)

    def _check_symbol(self, symbol: str, timeframe: str, exchange: str) -> None:
        """``KRX`` 가 아닌 종목의 꼴과, 저장소의 경로가 되는 이름인지를 본다."""
        if exchange == "KRX":
            return
        if not symbol_fits(exchange, symbol):
            raise InjectSymbolError(
                f"유효하지 않은 종목 코드: {symbol!r} "
                f"({exchange} {symbol_shape(exchange)})"
            )
        if symbol != symbol.strip() or not symbol.isprintable():
            raise InjectSymbolError(
                f"유효하지 않은 종목 코드: {symbol!r} "
                "(앞뒤 공백이나 화면에 찍히지 않는 문자)"
            )
        if len(os.fsencode(symbol)) > _MAX_SYMBOL_BYTES:
            raise InjectSymbolError(
                f"유효하지 않은 종목 코드: {symbol!r} ({_MAX_SYMBOL_BYTES}바이트 초과)"
            )
        try:
            self._store.resolve_path(symbol, timeframe, exchange=exchange)
        except ValueError as e:
            raise InjectSymbolError(f"유효하지 않은 종목 코드: {symbol!r} ({e})") from e

    def _validate(self, df: pl.DataFrame) -> None:
        """DataFrame에 대해 스키마 + 비즈니스 계층 검증을 수행한다."""
        records = df.to_dicts()

        schema_result = validate_schema(records, _OHLCV_REQUIRED_FIELDS)
        if not schema_result.passed:
            raise ValueError(f"스키마 검증 실패: {'; '.join(schema_result.errors)}")

        business_result = validate_business(records)
        for warning in business_result.warnings:
            logger.warning("비즈니스 검증 경고: %s", warning)
