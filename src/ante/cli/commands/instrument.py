"""ante instrument — 종목 마스터 데이터 관리 커맨드."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import click

from ante.broker.exceptions import BrokerError
from ante.broker.kis_overseas_listing import fetch_public_listing
from ante.cli.db_context import open_cli_db
from ante.cli.formatter import CommandResult, table_lines
from ante.cli.middleware import require_auth, require_scope
from ante.contracts.cli_errors import (
    InstrumentEmptyFileError,
    InstrumentInvalidExchangeError,
    InstrumentInvalidFileFormatError,
    InstrumentInvalidJsonShapeError,
    InstrumentInvalidSymbolError,
    InstrumentIoError,
    InstrumentMissingColumnsError,
    InstrumentSyncFailedError,
    InstrumentSyncSourceUnsupportedError,
)
from ante.core.exchange import CANONICAL_EXCHANGES, is_canonical
from ante.core.market_data_vocab import symbol_fits, symbol_shape


@dataclass(frozen=True)
class _Received:
    """받은 종목. ``unclear`` 는 상폐로 적지 않고, ``counts`` 는 출력에 더 싣는다."""

    items: list[dict[str, Any]]
    unclear: frozenset[str] = frozenset()
    counts: dict[str, int] = field(default_factory=dict)


async def _receive_krx() -> _Received:
    """국내의 공개 종목 마스터."""
    from ante.broker.kis import KISAdapter

    raw = await KISAdapter.fetch_public_instruments()
    if not raw:
        raise InstrumentSyncFailedError("종목 데이터를 가져오지 못했습니다.")
    return _Received(raw)


async def _receive_us() -> _Received:
    """미국의 공개 종목 마스터. 뜻을 모르는 종목은 저장할 것에 들지 않는다."""
    try:
        listing = await fetch_public_listing()
    except BrokerError as exc:
        raise InstrumentSyncFailedError(str(exc)) from exc
    if not listing.symbols:
        raise InstrumentSyncFailedError(
            f"저장할 종목이 없습니다(겹친 종목 {len(listing.overlapping)}건)"
        )
    items = [
        {
            "symbol": row.symbol,
            "name": row.name,
            "name_en": row.name_en,
            "instrument_type": row.instrument_type,
        }
        for row in listing.symbols.values()
    ]
    counts = {
        "overlapping": len(listing.overlapping),
        "dropped": sum(listing.dropped.values()),
    }
    return _Received(items, listing.unclear, counts)


_SYNC_SOURCES: dict[str, Callable[[], Awaitable[_Received]]] = {
    "KRX": _receive_krx,
    "US": _receive_us,
}
_COUNT_LABELS = {"overlapping": "겹침", "dropped": "뺀 행"}


def _allowed_exchanges_hint() -> str:
    """에러 메시지용 canonical 허용값 — 정렬 고정 (error-code SSOT)."""
    return ", ".join(sorted(CANONICAL_EXCHANGES))


@click.group()
def instrument() -> None:
    """종목 마스터 데이터 관리."""


@instrument.command("list")
@click.option("--exchange", default="KRX", help="거래소 (기본: KRX)")
@click.option(
    "--type", "inst_type", default=None, help="종목 유형 필터 (stock, etf, etn 등)"
)
@click.option("--listed-only", is_flag=True, help="상장 종목만 표시")
@click.option("--db-path", default=None, help="DB 경로 (미지정 시 config_dir 기반)")
@click.pass_context
@require_auth
@require_scope("data:read")
def instrument_list(
    ctx: click.Context,
    exchange: str,
    inst_type: str | None,
    listed_only: bool,
    db_path: str | None,
) -> CommandResult:
    """등록된 종목 목록 조회."""
    from ante.instrument.service import InstrumentService

    if not is_canonical(exchange):
        raise InstrumentInvalidExchangeError(
            f"유효하지 않은 거래소: {exchange!r}. 허용 값: {_allowed_exchanges_hint()}"
        )

    async def _run() -> list[dict[str, Any]]:
        async with open_cli_db(ctx, db_path_override=db_path) as db:
            svc = InstrumentService(db)
            await svc.initialize()

            query = "SELECT * FROM instruments WHERE exchange = ?"
            params: list[object] = [exchange]

            if inst_type:
                query += " AND instrument_type = ?"
                params.append(inst_type)

            if listed_only:
                query += " AND listed = 1"

            query += " ORDER BY symbol"
            rows = await db.fetch_all(query, tuple(params))
            return [
                {
                    "symbol": r["symbol"],
                    "name": r["name"] or "",
                    "name_en": r["name_en"] or "",
                    "type": r["instrument_type"] or "",
                    "listed": "Y" if r["listed"] else "N",
                }
                for r in rows
            ]

    results = asyncio.run(_run())

    if not results:
        return CommandResult(data=results, text=("종목이 없습니다.",))

    columns = ["symbol", "name", "name_en", "type", "listed"]
    return CommandResult(data=results, text=tuple(table_lines(results, columns)))


@instrument.command()
@click.option("--exchange", default="KRX", help="거래소 (KRX 또는 US, 기본: KRX)")
@click.option("--db-path", default=None, help="DB 경로 (미지정 시 config_dir 기반)")
@click.pass_context
@require_auth
@require_scope("data:write")
def sync(
    ctx: click.Context,
    exchange: str,
    db_path: str | None,
) -> CommandResult:
    """증권사의 공개 종목 마스터 파일로 종목 마스터 데이터를 동기화."""
    from ante.instrument.models import Instrument
    from ante.instrument.service import InstrumentService

    if not is_canonical(exchange):
        raise InstrumentInvalidExchangeError(
            f"유효하지 않은 거래소: {exchange!r}. 허용 값: {_allowed_exchanges_hint()}"
        )

    if exchange not in _SYNC_SOURCES:
        supported = ", ".join(sorted(_SYNC_SOURCES))
        raise InstrumentSyncSourceUnsupportedError(
            "canonical 거래소이나 현재 sync source가 "
            f"미지원합니다: {exchange!r} — invalid exchange 아님. "
            f"sync 지원 거래소: {supported}"
        )

    async def _run() -> dict[str, Any]:
        async with open_cli_db(ctx, db_path_override=db_path) as db:
            svc = InstrumentService(db)
            await svc.initialize()

            old_rows = await db.fetch_all(
                "SELECT symbol, listed FROM instruments WHERE exchange = ?",
                (exchange,),
            )
            old_symbols = {r["symbol"] for r in old_rows}
            old_listed = {r["symbol"] for r in old_rows if r["listed"]}

            received = await _SYNC_SOURCES[exchange]()
            new_symbols = {item["symbol"] for item in received.items}

            instruments = [
                Instrument(
                    symbol=item["symbol"],
                    exchange=exchange,
                    name=item.get("name", ""),
                    name_en=item.get("name_en", ""),
                    instrument_type=item.get("instrument_type", ""),
                    listed=item.get("listed", True),
                )
                for item in received.items
            ]

            delisted = old_listed - new_symbols - received.unclear
            count = await svc.bulk_upsert(
                instruments, delisted=[(sym, exchange) for sym in delisted]
            )

            new_count = len(new_symbols - old_symbols)
            updated_count = count - new_count
            return {
                "total": count,
                "new": new_count,
                "updated": updated_count,
                "delisted": len(delisted),
                **received.counts,
            }

    result = asyncio.run(_run())

    message = (
        f"동기화 완료: "
        f"신규 {result['new']}건, "
        f"갱신 {result['updated']}건, "
        f"상폐 {result['delisted']}건"
    )
    for key, label in _COUNT_LABELS.items():
        if key in result:
            message += f", {label} {result[key]}건"
    payload = {"sync_result": result, "message": message}
    return CommandResult(data=payload, text=(message,))


@instrument.command()
@click.argument("keyword")
@click.option("--limit", default=20, type=click.IntRange(min=1), help="최대 결과 수")
@click.option("--listed-only", is_flag=True, help="상장 종목만 검색")
@click.option("--db-path", default=None, help="DB 경로 (미지정 시 config_dir 기반)")
@click.pass_context
@require_auth
@require_scope("data:read")
def search(
    ctx: click.Context,
    keyword: str,
    limit: int,
    listed_only: bool,
    db_path: str | None,
) -> CommandResult:
    """키워드로 종목 검색 (종목코드, 한글명, 영문명)."""
    from ante.instrument.service import InstrumentService

    async def _run() -> list[dict[str, Any]]:
        async with open_cli_db(ctx, db_path_override=db_path) as db:
            svc = InstrumentService(db)
            await svc.initialize()
            instruments = await svc.search(
                keyword,
                limit=limit,
                listed_only=listed_only,
            )
            return [
                {
                    "symbol": inst.symbol,
                    "exchange": inst.exchange,
                    "name": inst.name,
                    "name_en": inst.name_en,
                    "type": inst.instrument_type,
                }
                for inst in instruments
            ]

    results = asyncio.run(_run())

    if not results:
        return CommandResult(data=results, text=("검색 결과가 없습니다.",))

    columns = ["symbol", "exchange", "name", "name_en", "type"]
    return CommandResult(data=results, text=tuple(table_lines(results, columns)))


def _refuse_shape(idx: int, row: dict[str, Any], exchange: str) -> None:
    """꼴이 다른 종목을 거부한다. ``KRX`` 밖의 없는 값은 뒤의 검사가 거부한다."""
    symbol = row.get("symbol", "")
    if exchange != "KRX" and row.get("symbol") is None:
        return
    if not symbol_fits(exchange, symbol):
        raise InstrumentInvalidSymbolError(
            f"유효하지 않은 종목 코드: {symbol!r} "
            f"(행 {idx + 1}, exchange={exchange!r}, "
            f"{exchange} {symbol_shape(exchange)})."
        )


@instrument.command("import")
@click.argument("file_path", type=click.Path(exists=True))
@click.option("--dry-run", is_flag=True, help="실제 저장 없이 미리보기")
@click.option("--db-path", default=None, help="DB 경로 (미지정 시 config_dir 기반)")
@click.pass_context
@require_auth
@require_scope("data:write")
def instrument_import(
    ctx: click.Context,
    file_path: str,
    dry_run: bool,
    db_path: str | None,
) -> CommandResult:
    """CSV/JSON 파일에서 종목 데이터 import."""
    import json
    from pathlib import Path

    from ante.instrument.models import Instrument

    path = Path(file_path)
    ext = path.suffix.lower()

    if ext not in (".csv", ".json"):
        raise InstrumentInvalidFileFormatError(
            f"지원하지 않는 파일 형식: {ext} (csv 또는 json만 지원)"
        )

    try:
        if ext == ".csv":
            import csv

            with open(path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                records = list(reader)
        else:
            with open(path, encoding="utf-8") as f:
                records = json.load(f)
    except Exception as e:
        raise InstrumentIoError(f"파일 읽기 실패: {e}") from e

    if ext == ".json" and not isinstance(records, list):
        raise InstrumentInvalidJsonShapeError("JSON 파일은 배열 형태여야 합니다.")

    if not records:
        raise InstrumentEmptyFileError("파일에 데이터가 없습니다.")

    first = records[0]
    if not isinstance(first, dict) or "symbol" not in first or "exchange" not in first:
        raise InstrumentMissingColumnsError(
            "필수 컬럼 누락: symbol, exchange가 필요합니다."
        )

    for idx, r in enumerate(records):
        if not isinstance(r, dict):
            raise InstrumentMissingColumnsError(
                f"필수 컬럼 누락: 객체가 아닌 행 "
                f"(행 {idx + 1}, type={type(r).__name__!r})."
            )
        row_exchange = r.get("exchange", "")
        if not isinstance(row_exchange, str) or not is_canonical(row_exchange):
            row_symbol = r.get("symbol", "")
            raise InstrumentInvalidExchangeError(
                f"유효하지 않은 거래소: {row_exchange!r} "
                f"(행 {idx + 1}, symbol={row_symbol!r}). "
                f"허용 값: {_allowed_exchanges_hint()}"
            )

        _refuse_shape(idx, r, row_exchange)

    for idx, r in enumerate(records):
        if r.get("symbol") is None:
            raise InstrumentMissingColumnsError(
                f"필수 컬럼 누락: symbol 값이 없습니다 "
                f"(행 {idx + 1}, exchange={r['exchange']!r})."
            )

    instruments = [
        Instrument(
            symbol=r["symbol"],
            exchange=r["exchange"],
            name=r.get("name", ""),
            name_en=r.get("name_en", ""),
            instrument_type=r.get("instrument_type", ""),
            listed=str(r.get("listed", "true")).lower() in ("true", "1", "yes", "y"),
        )
        for r in records
    ]

    if dry_run:
        preview = [
            {
                "symbol": inst.symbol,
                "exchange": inst.exchange,
                "name": inst.name,
                "type": inst.instrument_type,
            }
            for inst in instruments[:10]
        ]
        heading = f"  미리보기 ({len(instruments)}건 중 상위 {len(preview)}건):"
        return CommandResult(
            data={"dry_run": True, "total": len(instruments), "preview": preview},
            text=(
                heading,
                *table_lines(preview, ["symbol", "exchange", "name", "type"]),
            ),
        )

    async def _import() -> int:
        from ante.instrument.service import InstrumentService

        async with open_cli_db(ctx, db_path_override=db_path) as db:
            svc = InstrumentService(db)
            await svc.initialize()
            return await svc.bulk_upsert(instruments)

    count = asyncio.run(_import())
    message = f"종목 import 완료: {count}건"
    return CommandResult(
        data={"count": count, "file": str(path)}, message=message, text=(message,)
    )
