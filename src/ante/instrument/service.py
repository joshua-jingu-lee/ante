"""InstrumentService — 종목 마스터 데이터 관리 서비스."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ante.core import clock
from ante.core.database import OperationalError, is_missing_table
from ante.instrument.models import Instrument

if TYPE_CHECKING:
    from ante.core.database import Database

logger = logging.getLogger(__name__)

INSTRUMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS instruments (
    symbol           TEXT NOT NULL,
    exchange         TEXT NOT NULL,
    name             TEXT DEFAULT '',
    name_en          TEXT DEFAULT '',
    instrument_type  TEXT DEFAULT '',
    logo_url         TEXT DEFAULT '',
    listed           INTEGER DEFAULT 1,
    updated_at       TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (symbol, exchange)
);
CREATE INDEX IF NOT EXISTS idx_instruments_name ON instruments(name);
"""


class InstrumentService:
    """종목 마스터 데이터 조회·관리 서비스.

    전체 종목을 메모리 캐시에 적재하여 동기 조회를 지원한다.
    한국 상장 종목 ~2,500개 수준이므로 전체 메모리 적재가 합리적.
    """

    def __init__(self, db: Database, cache_ttl_seconds: float = 3600.0) -> None:
        """``cache_ttl_seconds``는 초. 지나면 다음 ``get``이 DB에서 다시 적재한다.

        동기 조회(``get_name``·``format_label``)는 TTL을 보지 않는다.
        """
        self._db = db
        self._cache: dict[tuple[str, str], Instrument] = {}
        self._cache_ttl = cache_ttl_seconds
        self._cache_loaded_at: float = 0.0

    async def initialize(self) -> None:
        """스키마 생성 + 캐시 워밍."""
        await self._db.execute_script(INSTRUMENT_SCHEMA)
        await self._warm_cache()
        logger.info("InstrumentService 초기화 완료 (캐시: %d건)", len(self._cache))

    async def load_readonly(self) -> None:
        """read-only DB 에서 schema DDL 없이 캐시만 워밍한다.

        ``instruments`` 테이블이 부재한 (부트스트랩 안 된) DB 는 정의상 종목
        마스터 부재와 동치이므로 빈 캐시로 graceful 정규화한다 — 이후
        ``get_name(symbol)`` 은 symbol fallback 을 반환한다. malformed/locked DB
        같은 다른 ``OperationalError`` 까지 삼키지 않도록 ``is_missing_table``
        판별로만 좁혀 그 외는 호출 표면으로 재전파한다 (``backtest history``
        의 ``list_by_strategy`` 가드 동형).
        """
        try:
            await self._warm_cache()
        except OperationalError as e:
            if is_missing_table(e):
                self._cache = {}
                logger.info("instruments 테이블 부재 — 빈 캐시로 정규화 (read-only DB)")
                return
            raise
        logger.info(
            "InstrumentService read-only 로드 완료 (캐시: %d건)", len(self._cache)
        )

    async def _warm_cache(self) -> None:
        """DB 전체 로드 → 메모리 캐시."""
        rows = await self._db.fetch_all("SELECT * FROM instruments")
        self._cache = {
            (row["symbol"], row["exchange"]): self._row_to_instrument(row)
            for row in rows
        }
        self._cache_loaded_at = clock.monotonic()

    def _is_cache_expired(self) -> bool:
        """캐시 TTL 초과 여부."""
        import math

        if math.isclose(self._cache_loaded_at, 0.0, abs_tol=1e-9):
            return True
        return (clock.monotonic() - self._cache_loaded_at) > self._cache_ttl

    async def _ensure_cache(self) -> None:
        """캐시 TTL 초과 시 재로드."""
        if self._is_cache_expired():
            logger.info("캐시 TTL 만료, 재로드 시작")
            await self._warm_cache()
            logger.info("캐시 재로드 완료 (%d건)", len(self._cache))

    async def get(self, symbol: str, exchange: str = "KRX") -> Instrument | None:
        """(symbol, exchange) 조회. 캐시 TTL 체크."""
        await self._ensure_cache()
        return self._cache.get((symbol, exchange))

    def get_name(self, symbol: str, exchange: str = "KRX") -> str:
        """종목명 동기 조회(캐시만, TTL 무시). 캐시 미스나 빈 name이면 symbol 반환."""
        inst = self._cache.get((symbol, exchange))
        return inst.name if inst and inst.name else symbol

    def format_label(
        self, symbol: str, exchange: str = "KRX", *, markdown: bool = False
    ) -> str:
        """알림용 ``{symbol} (종목명)`` 병기 라벨을 동기 반환한다(캐시만, TTL 무시).

        plain이면 ``069500 (KODEX 200)``, markdown이면 symbol을 백틱으로 감싼다.
        캐시 미스·빈 name·name이 symbol과 같으면 base(plain은 symbol, markdown은
        백틱 symbol)만 돌려준다. 라벨은 텔레그램 legacy Markdown 메시지에 들어가므로
        (불변식: 발송 실패 금지) 두 모드 모두 name의 ``_`` ``*`` ```` ` ```` ``[``를
        백슬래시로 escape한다. symbol은 영숫자(종목코드)라 escape 비대상이다.
        """
        base = f"`{symbol}`" if markdown else symbol
        inst = self._cache.get((symbol, exchange))
        name = inst.name if inst else ""
        if not name or name == symbol:
            return base
        return f"{base} ({self._escape_markdown(name)})"

    @staticmethod
    def _escape_markdown(text: str) -> str:
        """텔레그램 legacy Markdown parse 실패 방지(불변식: 발송 실패 금지)."""
        for ch in ("_", "*", "`", "["):
            text = text.replace(ch, f"\\{ch}")
        return text

    async def search(
        self,
        keyword: str,
        limit: int = 20,
        listed_only: bool = False,
    ) -> list[Instrument]:
        """키워드로 종목 검색 (name, name_en, symbol LIKE). ``listed_only``면 상장만."""
        pattern = f"%{keyword}%"
        query = (
            "SELECT * FROM instruments "
            "WHERE (name LIKE ? OR name_en LIKE ? OR symbol LIKE ?)"
        )
        params: list[object] = [pattern, pattern, pattern]

        if listed_only:
            query += " AND listed = 1"

        query += " LIMIT ?"
        params.append(limit)

        rows = await self._db.fetch_all(query, tuple(params))
        return [self._row_to_instrument(row) for row in rows]

    async def bulk_upsert(
        self,
        instruments: list[Instrument],
        *,
        delisted: list[tuple[str, str]] | None = None,
    ) -> int:
        """대량 등록/갱신. 캐시도 갱신. ``instruments``의 건수를 돌려준다.

        ``delisted``의 (symbol, exchange)는 같은 트랜잭션에서 먼저
        ``listed=0``으로 쓴다(캐시는 갱신하지 않고 반환 건수에 세지 않음).
        """
        async with self._db.transaction():
            for symbol, exchange in delisted or ():
                await self._db.execute(
                    "UPDATE instruments SET listed = 0, "
                    "updated_at = datetime('now') "
                    "WHERE symbol = ? AND exchange = ?",
                    (symbol, exchange),
                )
            for inst in instruments:
                await self._db.execute(
                    "INSERT INTO instruments "
                    "(symbol, exchange, name, name_en, "
                    "instrument_type, logo_url, listed, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now')) "
                    "ON CONFLICT(symbol, exchange) DO UPDATE SET "
                    "name=excluded.name, name_en=excluded.name_en, "
                    "instrument_type=excluded.instrument_type, "
                    "logo_url=excluded.logo_url, listed=excluded.listed, "
                    "updated_at=datetime('now')",
                    (
                        inst.symbol,
                        inst.exchange,
                        inst.name,
                        inst.name_en,
                        inst.instrument_type,
                        inst.logo_url,
                        1 if inst.listed else 0,
                    ),
                )
        for inst in instruments:
            self._cache[(inst.symbol, inst.exchange)] = inst
        count = len(instruments)
        logger.info("종목 bulk_upsert 완료: %d건", count)
        return count

    @staticmethod
    def _row_to_instrument(row: dict) -> Instrument:  # type: ignore[type-arg]
        """DB row → Instrument 변환."""
        return Instrument(
            symbol=row["symbol"],
            exchange=row["exchange"],
            name=row["name"] or "",
            name_en=row["name_en"] or "",
            instrument_type=row["instrument_type"] or "",
            logo_url=row["logo_url"] or "",
            listed=bool(row["listed"]),
            updated_at=row["updated_at"] or "",
        )
