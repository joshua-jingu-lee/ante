"""미국 종목의 거래소와 표기의 목록 (#3923).

파일은 모두 만든 자료이고(``kis_overseas_master``) 받기는 가짜다. 기대는 글자로 적는다.
"""

from __future__ import annotations

import asyncio
import gc
import gzip
import importlib.util
import io
import logging
import struct
import sys
import zipfile
import zlib
from collections.abc import AsyncIterator, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import aiohttp
import polars as pl
import pytest
from aiohttp import StreamReader
from aiohttp.abc import AbstractResolver
from aiohttp.base_protocol import BaseProtocol
from aiohttp.http_parser import DeflateBuffer

from ante.broker import kis_overseas_listing
from ante.broker.exceptions import APIError, BrokerError
from ante.broker.kis_overseas_listing import (
    US_EXCHANGES,
    Listing,
    OverseasListing,
    ante_symbol,
    download,
    load_listing,
    parse_listing,
)
from ante.data.store import ParquetStore
from tests.conftest import ManualClock
from tests.unit.kis_overseas_master import (
    CODES,
    DEFAULTS,
    HEADER,
    FakeServer,
    archive,
    master,
    masters,
    member,
    row,
    text,
)
from tests.unit.kis_overseas_wire import FakeWire, Reply

DAY = 86_400
LOGGER = "ante.broker.kis_overseas_listing"
UNKNOWN = "모르는 종목"
OVERLAP = "겹친 종목"
NOT_LOADED = "받지 못했습니다"


def _parse(files: Mapping[str, bytes]) -> Listing:
    return parse_listing({item: files[item.quote_code] for item in US_EXCHANGES})


async def _outcome(listing: OverseasListing, symbol: str) -> str:
    """답의 거래소의 코드이거나 오류의 까닭."""
    try:
        return (await listing.find(symbol)).exchange.quote_code
    except BrokerError as exc:
        found = [why for why in (UNKNOWN, OVERLAP, NOT_LOADED) if why in str(exc)]
        return found[0] if found else str(exc)


# ── 겹침 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("dotted", ["NYS", "NAS"], ids=["same-file", "other-file"])
async def test_dotted_original_makes_the_symbol_ambiguous(dotted: str) -> None:
    """원문 ``BRK.B`` 와 ``BRK/B`` 가 함께 있으면 ``BRK.B`` 에 답하지 않는다."""
    rows = {"NYS": [row("NYS", "KO"), row("NYS", "BRK/B")]}
    rows.setdefault(dotted, [row(dotted, "AAPL")]).append(row(dotted, "BRK.B"))
    listing = OverseasListing(FakeServer(masters(rows)))
    with pytest.raises(BrokerError, match=OVERLAP):
        await listing.find("BRK.B")


async def test_dotted_original_alone_is_unknown() -> None:
    listing = OverseasListing(FakeServer(masters({"NYS": [row("NYS", "KO")] * 2})))
    assert await _outcome(listing, "BRK.B") == UNKNOWN
    rows = {"NYS": [row("NYS", "KO"), row("NYS", "BRK.B")]}
    assert await _outcome(OverseasListing(FakeServer(masters(rows))), "BRK.B") == (
        UNKNOWN
    )


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("NAS", "2"), ("NYS", "2")], OVERLAP),
        ([("NYS", "2"), ("AMS", "3")], OVERLAP),
        ([("NAS", "2"), ("NYS", "2"), ("AMS", "2")], OVERLAP),
        ([("NYS", "2"), ("NYS", "2")], "NYS"),
        ([("NAS", "1"), ("NYS", "2")], "NYS"),
        ([("NYS", "2"), ("AMS", "1")], "NYS"),
    ],
    ids=["two", "last-two", "three", "same-file", "index-first", "index-last"],
)
async def test_overlapping_symbols_are_not_answered(
    rows: list[tuple[str, str]], expected: str
) -> None:
    content = {code: [row(code, DEFAULTS[code])] for code in CODES}
    for code, kind in rows:
        content[code].append(row(code, "DUP", kind=kind))
    listing = OverseasListing(FakeServer(masters(content)))
    assert await _outcome(listing, "DUP") == expected
    assert [await _outcome(listing, DEFAULTS[code]) for code in CODES] == list(CODES)


@pytest.mark.parametrize("code", ["NAS", "AMS"])
@pytest.mark.parametrize(
    ("kind", "currency", "expected"),
    [
        ("", "USD", OVERLAP),
        ("9", "USD", OVERLAP),
        ("2", "", OVERLAP),
        ("3", "", OVERLAP),
        ("1", "USD", "NYS"),
        ("4", "USD", "NYS"),
        ("1", "", "NYS"),
        ("4", "", "NYS"),
        ("2", "HKD", "NYS"),
        ("3", "HKD", "NYS"),
    ],
)
async def test_a_row_of_unknown_meaning_elsewhere_makes_an_overlap(
    code: str, kind: str, currency: str, expected: str
) -> None:
    """모르는 유형과 빈 통화는 겹침이고, 무엇인지 아는 행은 겹침이 아니다."""
    rows = {
        "NYS": [row("NYS", "TWIN")],
        code: [row(code, "OTHER"), row(code, "TWIN", kind=kind, currency=currency)],
    }
    listing = OverseasListing(FakeServer(masters(rows)))
    assert await _outcome(listing, "TWIN") == expected


@pytest.mark.parametrize(("kind", "currency"), [("9", "USD"), ("2", "")])
async def test_a_row_of_unknown_meaning_in_the_same_file_is_no_overlap(
    kind: str, currency: str
) -> None:
    """거래소도 원문도 같으므로 답이 갈리지 않는다."""
    twin = row("NYS", "TWIN", kind=kind, currency=currency)
    rows = {"NYS": [twin, row("NYS", "TWIN")]}
    listing = OverseasListing(FakeServer(masters(rows)))
    assert await _outcome(listing, "TWIN") == "NYS"


@pytest.mark.parametrize("mixed", ["A.B/C", "A/B.C", "A.B.C"])
@pytest.mark.parametrize("code", ["NYS", "NAS"], ids=["same-file", "other-file"])
async def test_a_mixed_original_is_compared_after_conversion(
    code: str, mixed: str
) -> None:
    rows = {"NYS": [row("NYS", "KO"), row("NYS", "A/B/C")]}
    rows.setdefault(code, [row(code, "AAPL")]).append(row(code, mixed))
    listing = OverseasListing(FakeServer(masters(rows)))
    assert await _outcome(listing, "A.B.C") == OVERLAP


# ── 파일의 꼴 ───────────────────────────────────────────────────────────────


def _packed(content: str, name: str) -> Callable[[str], bytes]:
    return lambda code: archive(content.format(code=code), name.format(code=code))


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("tail", ["", "end", "blank"])
@pytest.mark.parametrize("header", [False, True])
@pytest.mark.parametrize("upper", [False, True])
def test_every_accepted_shape_gives_the_same_listing(
    newline: str, tail: str, header: bool, upper: bool
) -> None:
    ending = {"": "", "end": newline, "blank": newline * 3}[tail]
    files = {}
    for code in CODES:
        rows = [row(code, DEFAULTS[code]), row(code, f"{code}/A", division="001")]
        content = text([HEADER] * header + rows, newline=newline, tail=ending)
        name = member(code).upper() if upper else member(code)
        files[code] = archive(content, name)
    listing = _parse(files)
    assert [
        (item.symbol, item.broker_symbol, item.exchange.quote_code, item.name)
        for item in listing.symbols.values()
    ] == [
        ("AAPL", "AAPL", "NAS", "한글 AAPL"),
        ("NAS.A", "NAS/A", "NAS", "한글 NAS/A"),
        ("KO", "KO", "NYS", "한글 KO"),
        ("NYS.A", "NYS/A", "NYS", "한글 NYS/A"),
        ("SPY", "SPY", "AMS", "한글 SPY"),
        ("AMS.A", "AMS/A", "AMS", "한글 AMS/A"),
    ]
    assert listing.symbols["KO"].name_en == "ENGLISH KO"
    assert (listing.overlapping, listing.dropped) == (frozenset(), {})


def _other(code: str) -> str:
    return "NYS" if code != "NYS" else "NAS"


BROKEN: dict[str, tuple[Callable[[str], bytes], str]] = {
    "empty": (lambda code: b"", "압축을 풀지 못했습니다"),
    "not-an-archive": (lambda code: b"<html>", "압축을 풀지 못했습니다"),
    "cut": (
        lambda code: master(code, [row(code, "AA")] * 50)[:150],
        "압축을 풀지 못했습니다",
    ),
    "no-member": (
        lambda code: archive(text([row(code, "AA")]), member(_other(code))),
        "이름이 맞는 파일이 0개",
    ),
    "two-members": (
        lambda code: archive(
            text([row(code, "AA")]), member(code), member(code).upper()
        ),
        "이름이 맞는 파일이 2개",
    ),
    "no-row": (lambda code: archive("", member(code)), "1번째 줄의 열이 1개"),
    "23-columns": (
        lambda code: master(code, [row(code, "AA"), row(code, "BB")[:-1]]),
        "2번째 줄의 열이 23개",
    ),
    "25-columns": (
        lambda code: master(code, [row(code, "AA"), [*row(code, "BB"), ""]]),
        "2번째 줄의 열이 25개",
    ),
    "other-code": (
        lambda code: master(code, [row(code, "AA"), row(_other(code), "BB")]),
        "2번째 줄의 거래소 코드가 다릅니다",
    ),
    "not-cp949": (
        lambda code: archive(
            text([row(code, "AA")]).encode("cp949").replace(b"ENGLISH", b"\xff\xff"),
            member(code),
        ),
        "cp949로 읽지 못했습니다",
    ),
}


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("fault", BROKEN)
async def test_one_broken_file_rejects_the_whole_listing(code: str, fault: str) -> None:
    build, reason = BROKEN[fault]
    listing = OverseasListing(FakeServer(masters() | {code: build(code)}))
    with pytest.raises(BrokerError) as caught:
        await listing.find(DEFAULTS[_other(code)])
    assert NOT_LOADED in str(caught.value)
    assert f"{code} 종목 마스터가 틀렸습니다: {reason}" in str(caught.value)


MORE_FAULTS: dict[str, Callable[[str], bytes]] = {
    "title-only": lambda code: master(code, [HEADER]),
    "title-second": lambda code: master(code, [row(code, "AA"), HEADER]),
    "title-twice": lambda code: master(code, [HEADER, HEADER, row(code, "AA")]),
    "first-row-other-code": lambda code: master(
        code, [row(_other(code), "BB"), row(code, "AA")]
    ),
    "lower-code": lambda code: master(code, [row(code.lower(), "AA")]),
    "order-code": lambda code: master(code, [row("NASD", "AA")]),
    "blank-line-inside": lambda code: archive(
        text([row(code, "AA")], tail="\n\n") + text([row(code, "BB")]), member(code)
    ),
    "carriage-return-only": lambda code: archive(
        text([row(code, "AA"), row(code, "BB")], newline="\r"), member(code)
    ),
    "nothing-to-list": lambda code: master(code, [row(code, "AA", kind="1")]),
    "member-in-a-directory": lambda code: archive(
        text([row(code, "AA")]), f"master/{member(code)}"
    ),
}


@pytest.mark.parametrize("fault", MORE_FAULTS)
def test_other_wrong_shapes_reject_the_whole_listing(fault: str) -> None:
    with pytest.raises(BrokerError, match="NYS 종목 마스터가 틀렸습니다"):
        _parse(masters() | {"NYS": MORE_FAULTS[fault]("NYS")})


@pytest.mark.parametrize(
    ("rows", "counts"),
    [
        (
            [("AA", "1", "USD"), ("BB", "4", ""), ("CC", "2", "HKD")],
            "지수나 워런트 2건, 달러가 아닌 통화 1건",
        ),
        (
            [("AA", "", "USD"), ("BB", "2", ""), ("CC", "3", ""), ("d", "2", "USD")],
            "모르는 유형 1건, 빈 통화 2건, 종목의 글자 1건",
        ),
        ([], "뺀 행 없음"),
    ],
)
def test_a_file_with_nothing_to_list_says_why(
    rows: list[tuple[str, str, str]], counts: str
) -> None:
    lines = [row("NYS", name, kind=kind, currency=money) for name, kind, money in rows]
    with pytest.raises(BrokerError) as caught:
        _parse(masters() | {"NYS": master("NYS", [HEADER, *lines])})
    assert str(caught.value) == (
        f"NYS 종목 마스터가 틀렸습니다: 목록에 넣을 행이 없습니다({counts})"
    )


def test_the_error_does_not_carry_the_line() -> None:
    files = masters() | {"NYS": master("NYS", [row("NAS", "SECRET")])}
    with pytest.raises(BrokerError) as caught:
        _parse(files)
    assert "SECRET" not in str(caught.value)


def test_a_missing_file_rejects_the_whole_listing() -> None:
    files = {item: masters()[item.quote_code] for item in US_EXCHANGES[:2]}
    with pytest.raises(BrokerError, match="AMS 종목 마스터가 틀렸습니다"):
        parse_listing(files)


# ── 압축의 오류 ─────────────────────────────────────────────────────────────


def _patched(data: bytes, local: int, central: int, value: int) -> bytes:
    """압축의 두 머리의 두 바이트 칸 하나를 바꾼다."""
    changed = bytearray(data)
    start = data.index(b"PK\x01\x02")
    changed[local : local + 2] = struct.pack("<H", value)
    changed[start + central : start + central + 2] = struct.pack("<H", value)
    return bytes(changed)


def _payload_broken(method: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as packed:
        packed.writestr(member("NYS"), text([row("NYS", "KO")] * 200).encode("cp949"))
    data = bytearray(buffer.getvalue())
    start = 30 + len(member("NYS")) + 9
    data[start : start + 40] = b"\xff" * 40
    return bytes(data)


def _bad_name() -> bytes:
    data = _patched(master("NYS", [row("NYS", "KO")]), 6, 8, 0x800)
    return data.replace(b"nysmst.cod", b"\xff\xfesmst.cod")


def _bad_offset() -> bytes:
    data = master("NYS", [row("NYS", "KO")])
    end = data.index(b"PK\x05\x06")
    return data[: end + 12] + struct.pack("<I", 0xFFFFFF) + data[end + 16 :]


PLAIN = master("NYS", [row("NYS", "KO")])
ARCHIVE_FAULTS: dict[str, tuple[bytes, type[Exception]]] = {
    "encrypted": (_patched(PLAIN, 6, 8, 1), RuntimeError),
    "bad-deflate": (_payload_broken(zipfile.ZIP_DEFLATED), zlib.error),
    "bad-checksum": (_payload_broken(zipfile.ZIP_STORED), zipfile.BadZipFile),
    "bad-name": (_bad_name(), UnicodeDecodeError),
    "bad-offset": (_bad_offset(), zipfile.BadZipFile),
}


@pytest.mark.parametrize("fault", ARCHIVE_FAULTS)
async def test_archive_faults_become_broker_errors(fault: str) -> None:
    """표준 라이브러리가 내는 예외를 먼저 확인하고, 그것이 ``BrokerError`` 가 된다."""
    data, raised = ARCHIVE_FAULTS[fault]
    with pytest.raises(raised), zipfile.ZipFile(io.BytesIO(data)) as packed:
        packed.read(packed.infolist()[0])
    with pytest.raises(BrokerError, match="NYS .*압축을 풀지 못했습니다") as caught:
        _parse(masters() | {"NYS": data})
    assert isinstance(caught.value.__cause__, raised)


def _with_method(method: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as packed:
        packed.writestr(member("NYS"), text([row("NYS", "KO")] * 200).encode("cp949"))
    return buffer.getvalue()


@pytest.mark.parametrize(
    "data",
    [
        _patched(PLAIN, 8, 10, 99),
        _patched(PLAIN, 8, 10, zipfile.ZIP_BZIP2),
        _payload_broken(zipfile.ZIP_LZMA),
        _with_method(zipfile.ZIP_BZIP2),
        _with_method(zipfile.ZIP_LZMA),
    ],
    ids=["unknown", "bad-bzip2", "bad-lzma", "whole-bzip2", "whole-lzma"],
)
def test_other_methods_are_refused_before_unpacking(data: bytes) -> None:
    """온전한 압축이어도 저장과 deflate가 아니면 풀지 않는다."""
    with pytest.raises(BrokerError, match="받지 않는 압축의 방식") as caught:
        _parse(masters() | {"NYS": data})
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_stored_and_deflated_archives_are_read(method: int) -> None:
    assert "KO" in _parse(masters() | {"NYS": _with_method(method)}).symbols


def _claiming(size: int) -> bytes:
    """압축을 푼 크기의 칸을 ``size`` 로 바꾼 파일."""
    changed = bytearray(PLAIN)
    start = PLAIN.index(b"PK\x01\x02")
    changed[start + 24 : start + 28] = struct.pack("<I", size)
    return bytes(changed)


UNPACKED = len(text([row("NYS", "KO")]).encode("cp949"))
SIZES: dict[str, tuple[bytes, int, str]] = {
    "same": (PLAIN, UNPACKED, ""),
    "one-over": (PLAIN, UNPACKED - 1, "푼 크기가 상한"),
    "claims-more": (_claiming(UNPACKED * 100), UNPACKED, ""),
    "claims-more-and-is-over": (
        _claiming(UNPACKED * 100),
        UNPACKED - 1,
        "푼 크기가 상한",
    ),
    "claims-less": (_claiming(1), UNPACKED, "압축을 풀지 못했습니다"),
    "claims-less-and-is-over": (
        _claiming(1),
        UNPACKED - 1,
        "압축을 풀지 못했습니다",
    ),
}


@pytest.mark.parametrize("cell", SIZES)
def test_the_unpacked_size_is_counted_not_believed(
    cell: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """크게 적은 머리는 실제가 상한의 안이면 읽는다. 작게 적은 머리는 틀린 압축이다."""
    data, limit, reason = SIZES[cell]
    monkeypatch.setattr(kis_overseas_listing, "MAX_UNPACKED", limit)
    exchange = US_EXCHANGES[1]
    if not reason:
        assert len(kis_overseas_listing._text(exchange, data).encode("cp949")) == (
            UNPACKED
        )
        return
    with pytest.raises(BrokerError, match=f"NYS .*{reason}"):
        kis_overseas_listing._text(exchange, data)


@pytest.mark.parametrize(
    "data", [PLAIN, _claiming(UNPACKED * 100)], ids=["true", "claims-more"]
)
def test_unpacking_asks_for_one_byte_over_the_limit(
    data: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """읽기는 한 번이고, 머리의 값이 아니라 상한보다 하나 큰 크기로 불린다."""
    asked: list[int] = []
    original = zipfile.ZipExtFile.read

    def recorded(self: zipfile.ZipExtFile, n: int = -1) -> bytes:
        asked.append(n)
        return original(self, n)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", recorded)
    kis_overseas_listing._text(US_EXCHANGES[1], data)
    assert asked == [32 * 1024 * 1024 + 1]


# ── 행의 거름과 표기 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("currency", ["USD", "", "HKD", "usd"])
@pytest.mark.parametrize("kind", ["1", "2", "3", "4", "", "9", "주식"])
async def test_only_dollar_stocks_and_products_are_listed(
    kind: str, currency: str
) -> None:
    rows = {"NYS": [row("NYS", "KO"), row("NYS", "XX", kind=kind, currency=currency)]}
    listed = (kind, currency) in {("2", "USD"), ("3", "USD")}
    listing = OverseasListing(FakeServer(masters(rows)))
    assert await _outcome(listing, "XX") == ("NYS" if listed else UNKNOWN)
    dropped = dict(_parse(masters(rows)).dropped)
    if kind in {"", "9", "주식"}:
        assert dropped == {"모르는 유형": 1}
    elif kind in {"2", "3"} and currency == "":
        assert dropped == {"빈 통화": 1}
    else:
        assert dropped == {}


@pytest.mark.parametrize(
    ("division", "product"),
    [
        ("001", "etf"),
        ("002", "etn"),
        ("003", "etf"),
        ("004", "etf"),
        ("005", "etf"),
        ("006", "etn"),
        ("", "etf"),
    ],
)
def test_instrument_types(division: str, product: str) -> None:
    rows = [
        row("NYS", "SS", kind="2", division=division),
        row("NYS", "PP", kind="3", division=division),
    ]
    symbols = _parse(masters({"NYS": rows})).symbols
    assert symbols["SS"].instrument_type == "stock"
    assert symbols["PP"].instrument_type == product


@pytest.mark.parametrize(
    ("original", "symbol"),
    [("MSFT", "MSFT"), ("BRK/B", "BRK.B"), ("A/B/C", "A.B.C"), ("  T1  ", "T1")],
)
async def test_listed_spellings(original: str, symbol: str) -> None:
    rows = {"NYS": [row("NYS", original)]}
    found = await OverseasListing(FakeServer(masters(rows))).find(symbol)
    assert (found.symbol, found.broker_symbol) == (symbol, original.strip())
    assert found.exchange.order_code == "NYSE"


@pytest.mark.parametrize(
    "original",
    [
        "BRK.B",
        "BF-B",
        "A B",
        "/",
        "//",
        "/A",
        "A/",
        "A//B",
        "",
        "aapl",
        "BRK/b",
        "애플",
        "\uff21\uff22",
        "\uff11",
        "A\x0bB",
        "\u3000AB",
        "A\\B",
    ],
)
async def test_other_spellings_are_dropped_and_counted(
    original: str, caplog: pytest.LogCaptureFixture
) -> None:
    rows = {"NYS": [row("NYS", "KO"), row("NYS", original)]}
    listing = OverseasListing(FakeServer(masters(rows)))
    with caplog.at_level(logging.WARNING, LOGGER):
        for asked in {original, original.strip(), ante_symbol(original)}:
            assert await _outcome(listing, asked) == UNKNOWN
    assert [record.getMessage() for record in caplog.records] == [
        "미국 종목 마스터에서 뺀 행 1건: 종목의 글자"
    ]


async def test_counts_are_logged_once_per_load(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rows = {
        "NAS": [row("NAS", "AAPL"), row("NAS", "DUP"), row("NAS", "a"), row("NAS", "")],
        "NYS": [
            row("NYS", "DUP"),
            row("NYS", "KO"),
            row("NYS", "X", kind="7"),
            row("NYS", "Y", currency=""),
        ],
    }
    with caplog.at_level(logging.WARNING, LOGGER):
        await load_listing(FakeServer(masters(rows)))
    assert sorted(record.getMessage() for record in caplog.records) == [
        "미국 종목 마스터에서 뺀 행 1건: 모르는 유형",
        "미국 종목 마스터에서 뺀 행 1건: 빈 통화",
        "미국 종목 마스터에서 뺀 행 2건: 종목의 글자",
        "미국 종목 마스터의 겹친 종목 1건: 답하지 않는다",
    ]


@pytest.mark.parametrize("asked", ["BRK/B", "brk.b", "BRK.B ", " BRK.B", "BRKB", ""])
async def test_the_question_is_never_rewritten(asked: str) -> None:
    listing = OverseasListing(FakeServer(masters({"NYS": [row("NYS", "BRK/B")]})))
    assert await _outcome(listing, "BRK.B") == "NYS"
    assert await _outcome(listing, asked) == UNKNOWN


async def test_the_store_keeps_bars_under_the_converted_spelling(
    tmp_path: Path,
) -> None:
    listing = OverseasListing(FakeServer(masters({"NYS": [row("NYS", "BRK/B")]})))
    [symbol] = [
        item.symbol for item in await listing.all() if item.broker_symbol == "BRK/B"
    ]
    bars = pl.DataFrame(
        {
            "timestamp": ["2026-01-02T00:00:00+00:00"],
            "open": [1.0],
            "high": [2.0],
            "low": [0.5],
            "close": [1.5],
            "volume": [10],
        }
    ).with_columns(pl.col("timestamp").str.to_datetime(time_zone="UTC"))
    store = ParquetStore(tmp_path)
    store.write(symbol, "1d", bars, exchange="US")
    assert store.read(symbol, "1d", exchange="US")["close"].to_list() == [1.5]


# ── 코드표 ──────────────────────────────────────────────────────────────────


def test_the_code_table() -> None:
    assert [(item.quote_code, item.order_code) for item in US_EXCHANGES] == [
        ("NAS", "NASD"),
        ("NYS", "NYSE"),
        ("AMS", "AMEX"),
    ]


def test_the_code_table_matches_the_probe_tool() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "probe_kis_overseas.py"
    spec = importlib.util.spec_from_file_location("_probe_for_listing", script)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = probe
    try:
        spec.loader.exec_module(probe)
    finally:
        del sys.modules[spec.name]
    assert probe.EXCHANGES == {
        item.quote_code: item.order_code for item in US_EXCHANGES
    }


async def test_the_three_files_are_asked_once_each() -> None:
    server = FakeServer(masters())
    await load_listing(server)
    root = "https://new.real.download.dws.co.kr/common/master"
    assert server.calls == [
        f"{root}/nasmst.cod.zip",
        f"{root}/nysmst.cod.zip",
        f"{root}/amsmst.cod.zip",
    ]


# ── 갱신 ────────────────────────────────────────────────────────────────────

OLD = masters(
    {
        "NAS": [row("NAS", "MOVE"), row("NAS", "DUP")],
        "NYS": [row("NYS", "KO"), row("NYS", "DUP")],
    }
)
NEW = masters(
    {
        "NAS": [row("NAS", "AAPL"), row("NAS", "DUP"), row("NAS", "KO")],
        "NYS": [row("NYS", "MOVE"), row("NYS", "DUP"), row("NYS", "KO")],
        "AMS": [row("AMS", "FRESH")],
    }
)
ASKED = {"known": "MOVE", "unknown": "NOPE", "overlap": "DUP"}

REFRESH = {
    ("none", "known", "due", "ok"): (3, "NYS"),
    ("none", "known", "due", "fail"): (1, NOT_LOADED),
    ("none", "known", "early", "ok"): (0, NOT_LOADED),
    ("none", "known", "early", "fail"): (0, NOT_LOADED),
    ("none", "unknown", "due", "ok"): (3, UNKNOWN),
    ("none", "unknown", "due", "fail"): (1, NOT_LOADED),
    ("none", "unknown", "early", "ok"): (0, NOT_LOADED),
    ("none", "unknown", "early", "fail"): (0, NOT_LOADED),
    ("none", "overlap", "due", "ok"): (3, OVERLAP),
    ("none", "overlap", "due", "fail"): (1, NOT_LOADED),
    ("none", "overlap", "early", "ok"): (0, NOT_LOADED),
    ("none", "overlap", "early", "fail"): (0, NOT_LOADED),
    ("fresh", "known", "due", "ok"): (0, "NAS"),
    ("fresh", "known", "due", "fail"): (0, "NAS"),
    ("fresh", "known", "early", "ok"): (0, "NAS"),
    ("fresh", "known", "early", "fail"): (0, "NAS"),
    ("fresh", "unknown", "due", "ok"): (3, UNKNOWN),
    ("fresh", "unknown", "due", "fail"): (1, UNKNOWN),
    ("fresh", "unknown", "early", "ok"): (0, UNKNOWN),
    ("fresh", "unknown", "early", "fail"): (0, UNKNOWN),
    ("fresh", "overlap", "due", "ok"): (0, OVERLAP),
    ("fresh", "overlap", "due", "fail"): (0, OVERLAP),
    ("fresh", "overlap", "early", "ok"): (0, OVERLAP),
    ("fresh", "overlap", "early", "fail"): (0, OVERLAP),
    ("stale", "known", "due", "ok"): (3, "NYS"),
    ("stale", "known", "due", "fail"): (1, "NAS"),
    ("stale", "known", "early", "ok"): (0, "NAS"),
    ("stale", "known", "early", "fail"): (0, "NAS"),
    ("stale", "unknown", "due", "ok"): (3, UNKNOWN),
    ("stale", "unknown", "due", "fail"): (1, UNKNOWN),
    ("stale", "unknown", "early", "ok"): (0, UNKNOWN),
    ("stale", "unknown", "early", "fail"): (0, UNKNOWN),
    ("stale", "overlap", "due", "ok"): (3, OVERLAP),
    ("stale", "overlap", "due", "fail"): (1, OVERLAP),
    ("stale", "overlap", "early", "ok"): (0, OVERLAP),
    ("stale", "overlap", "early", "fail"): (0, OVERLAP),
}


async def _failed_load(server: FakeServer, listing: OverseasListing) -> None:
    server.error = APIError("서버가 멈췄다")
    await _outcome(listing, "KO")
    server.error = None


async def _prepared(
    state: str, when: str, clock: ManualClock
) -> tuple[FakeServer, OverseasListing]:
    """그 상태와 때에 놓인 목록. 파일은 새것으로 바뀌고 부른 기록은 비어 있다."""
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    if state == "none":
        await _failed_load(server, listing)
        clock.advance(60 if when == "due" else 59)
    else:
        assert await _outcome(listing, "MOVE") == "NAS"
        if state == "fresh":
            clock.advance(600 if when == "due" else 599)
        elif when == "due":
            clock.advance(DAY)
        else:
            clock.advance(DAY)
            await _failed_load(server, listing)
            clock.advance(59)
    server.files = dict(NEW)
    server.calls.clear()
    return server, listing


@pytest.mark.parametrize("cell", REFRESH, ids="-".join)
async def test_refresh_table(
    cell: tuple[str, str, str, str], manual_clock: ManualClock
) -> None:
    state, asked, when, result = cell
    server, listing = await _prepared(state, when, manual_clock)
    if result == "fail":
        server.error = APIError("서버가 멈췄다")
    answer = await _outcome(listing, ASKED[asked])
    assert (len(server.calls), answer) == REFRESH[cell]


def test_the_refresh_table_is_complete() -> None:
    assert len(REFRESH) == 3 * 3 * 2 * 2


async def test_the_new_listing_replaces_the_old_answers(
    manual_clock: ManualClock,
) -> None:
    """거래소가 바뀐 종목, 빠진 종목, 새로 겹친 종목, 새로 상장한 종목."""
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    before = [await _outcome(listing, name) for name in ("MOVE", "SPY", "KO", "FRESH")]
    server.files = dict(NEW)
    manual_clock.advance(599)
    waiting = await _outcome(listing, "FRESH")
    manual_clock.advance(1)
    fresh = await _outcome(listing, "FRESH")
    after = [await _outcome(listing, name) for name in ("MOVE", "SPY", "KO")]
    assert before == ["NAS", "AMS", "NYS", UNKNOWN]
    assert (waiting, fresh) == (UNKNOWN, "AMS")
    assert after == ["NYS", UNKNOWN, OVERLAP]


async def test_a_day_old_listing_is_the_limit(manual_clock: ManualClock) -> None:
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    await listing.find("MOVE")
    server.files = dict(NEW)
    manual_clock.advance(DAY - 1)
    assert await _outcome(listing, "MOVE") == "NAS"
    manual_clock.advance(1)
    assert await _outcome(listing, "MOVE") == "NYS"


async def test_a_failed_first_load_repeats_its_reason(
    manual_clock: ManualClock,
) -> None:
    server = FakeServer(OLD)
    server.error = APIError("서버가 멈췄다")
    listing = OverseasListing(server)
    reasons = []
    for _ in range(2):
        with pytest.raises(BrokerError) as caught:
            await listing.find("KO")
        reasons.append(str(caught.value))
        manual_clock.advance(59)
    assert reasons == ["미국 종목 마스터를 받지 못했습니다: 서버가 멈췄다"] * 2
    assert len(server.calls) == 1


async def test_old_answers_have_no_age_limit_and_warn_once_per_failure(
    manual_clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    await listing.find("MOVE")
    server.error = APIError("서버가 멈췄다")
    manual_clock.advance(DAY)
    caplog.clear()
    with caplog.at_level(logging.WARNING, LOGGER):
        assert await _outcome(listing, "MOVE") == "NAS"
        assert await _outcome(listing, "MOVE") == "NAS"
        assert len(caplog.records) == 1
        manual_clock.advance(365 * DAY)
        assert await _outcome(listing, "MOVE") == "NAS"
    assert [record.getMessage() for record in caplog.records] == [
        "미국 종목 마스터를 받지 못했습니다: 서버가 멈췄다"
    ] * 2


async def test_a_broken_new_file_keeps_the_whole_old_listing(
    manual_clock: ManualClock,
) -> None:
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    await listing.find("MOVE")
    server.files = NEW | {"AMS": b""}
    manual_clock.advance(DAY)
    answers = [await _outcome(listing, name) for name in ("MOVE", "SPY", "FRESH")]
    assert answers == ["NAS", "AMS", UNKNOWN]


async def test_all_follows_the_rules_of_find(manual_clock: ManualClock) -> None:
    """겹친 종목은 들지 않고, 낡음과 실패의 규칙은 ``find`` 와 같다."""
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    server.error = APIError("서버가 멈췄다")
    with pytest.raises(BrokerError, match=NOT_LOADED):
        await listing.all()
    server.error = None
    manual_clock.advance(60)

    async def names() -> list[str]:
        return [item.symbol for item in await listing.all()]

    assert await names() == ["MOVE", "KO", "SPY"]
    server.files = dict(NEW)
    manual_clock.advance(DAY - 1)
    assert await names() == ["MOVE", "KO", "SPY"]
    assert len(server.calls) == 4
    manual_clock.advance(1)
    server.error = APIError("서버가 멈췄다")
    assert await names() == ["MOVE", "KO", "SPY"]
    server.error = None
    manual_clock.advance(60)
    assert await names() == ["AAPL", "MOVE", "FRESH"]


# ── 동시성 ──────────────────────────────────────────────────────────────────


class GatedServer(FakeServer):
    """``gate`` 가 열릴 때까지 답하지 않는 받기. ``late`` 는 열린 뒤에 낼 예외다."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        super().__init__(files)
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.late: Exception | None = None

    async def __call__(self, url: str) -> bytes:
        answer = await super().__call__(url)
        self.entered.set()
        await self.gate.wait()
        if self.late is not None:
            raise self.late
        return answer


async def _until(condition: Callable[[], bool]) -> None:
    """조건이 참이 될 때까지 기다린다. 10초가 지나면 실패다."""
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.001)


@pytest.fixture
async def loop_errors() -> AsyncIterator[list[str]]:
    """이벤트 루프가 「거두지 않은 예외」로 알린 글들."""
    loop = asyncio.get_running_loop()
    found: list[str] = []
    loop.set_exception_handler(lambda _, context: found.append(context["message"]))
    yield found
    gc.collect()
    loop.set_exception_handler(None)


async def test_questions_together_load_once() -> None:
    server = GatedServer(OLD)
    listing = OverseasListing(server)
    asked = [asyncio.create_task(_outcome(listing, "MOVE")) for _ in range(20)]
    try:
        await asyncio.wait_for(server.entered.wait(), 10)
        server.gate.set()
        answers = await asyncio.wait_for(asyncio.gather(*asked), 10)
    finally:
        for task in asked:
            task.cancel()
    assert answers == ["NAS"] * 20
    assert len(server.calls) == len(set(server.calls)) == 3


async def test_a_cancelled_question_leaves_the_load_to_the_others() -> None:
    """먼저 물은 쪽이 취소돼도 받던 것을 이어 받는다. 주소마다 한 번이다."""
    server = GatedServer(OLD)
    listing = OverseasListing(server)
    first = asyncio.create_task(listing.find("MOVE"))
    second = asyncio.create_task(_outcome(listing, "MOVE"))
    try:
        await asyncio.wait_for(server.entered.wait(), 10)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        server.gate.set()
        assert await asyncio.wait_for(second, 10) == "NAS"
    finally:
        first.cancel()
        second.cancel()
    assert len(server.calls) == len(set(server.calls)) == 3


async def test_short_deadlines_do_not_restart_the_load() -> None:
    """기한이 받기보다 짧은 물음이 되풀이돼도 받기는 한 번이고 끝까지 간다."""
    server = GatedServer(OLD)
    listing = OverseasListing(server)
    for _ in range(10):
        asked = asyncio.create_task(listing.find("MOVE"))
        await asyncio.wait_for(server.entered.wait(), 10)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asked, 0.001)
    assert len(server.calls) == 1
    server.gate.set()
    assert await asyncio.wait_for(_outcome(listing, "MOVE"), 10) == "NAS"
    assert len(server.calls) == len(set(server.calls)) == 3


async def _abandoned(server: GatedServer, listing: OverseasListing) -> None:
    """물음 셋이 기다리다 모두 취소되고, 그 뒤에 받기가 끝난다."""
    asked = [asyncio.create_task(listing.find("MOVE")) for _ in range(3)]
    await asyncio.wait_for(server.entered.wait(), 10)
    await asyncio.sleep(0)
    for task in asked:
        task.cancel()
    await asyncio.gather(*asked, return_exceptions=True)
    assert all(task.cancelled() for task in asked)
    server.gate.set()
    await _until(lambda: listing._loading is None)


async def test_an_abandoned_load_that_succeeds_answers_the_next_question(
    loop_errors: list[str],
) -> None:
    server = GatedServer(OLD)
    listing = OverseasListing(server)
    await _abandoned(server, listing)
    assert len(server.calls) == 3
    assert await _outcome(listing, "MOVE") == "NAS"
    assert len(server.calls) == 3
    assert loop_errors == []


async def test_an_abandoned_load_that_fails_keeps_the_interval(
    loop_errors: list[str],
    manual_clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = GatedServer(OLD)
    server.late = APIError("서버가 멈췄다")
    listing = OverseasListing(server)
    with caplog.at_level(logging.WARNING, LOGGER):
        await _abandoned(server, listing)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    server.late = None
    assert await _outcome(listing, "MOVE") == NOT_LOADED
    manual_clock.advance(59)
    assert await _outcome(listing, "MOVE") == NOT_LOADED
    assert len(server.calls) == 1
    manual_clock.advance(1)
    assert await _outcome(listing, "MOVE") == "NAS"
    assert loop_errors == []


async def test_an_abandoned_load_with_another_exception_is_logged_once(
    loop_errors: list[str],
    manual_clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """예외는 오류 로그 한 번으로 남고, 간격 없이 다음 물음이 다시 받는다."""
    server = GatedServer(OLD)
    server.late = TimeoutError("늦다")
    listing = OverseasListing(server)
    with caplog.at_level(logging.WARNING, LOGGER):
        await _abandoned(server, listing)
    assert [(item.levelname, item.getMessage()) for item in caplog.records] == [
        ("ERROR", "미국 종목 마스터를 받다가 예외가 났습니다: TimeoutError")
    ]
    assert caplog.records[0].exc_info is not None
    assert caplog.records[0].exc_info[1] is server.late
    server.late = None
    assert await _outcome(listing, "MOVE") == "NAS"
    assert len(server.calls) == 4
    gc.collect()
    await asyncio.sleep(0)
    assert loop_errors == []


async def test_questions_together_get_the_same_other_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = GatedServer(OLD)
    server.late = TimeoutError("늦다")
    listing = OverseasListing(server)
    asked = [asyncio.create_task(listing.find("MOVE")) for _ in range(5)]
    try:
        await asyncio.wait_for(server.entered.wait(), 10)
        await asyncio.sleep(0)
        with caplog.at_level(logging.ERROR, LOGGER):
            server.gate.set()
            raised = await asyncio.wait_for(
                asyncio.gather(*asked, return_exceptions=True), 10
            )
    finally:
        for task in asked:
            task.cancel()
    assert all(item is server.late for item in raised)
    assert len(server.calls) == len(caplog.records) == 1


def test_a_running_load_ends_with_the_event_loop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """받는 도중에 이벤트 루프가 끝나면 작업도 취소로 끝나고 로그가 없다."""
    ended: list[str] = []

    class Endless(FakeServer):
        async def __call__(self, url: str) -> bytes:
            try:
                await asyncio.Event().wait()
            finally:
                ended.append(url)
            raise AssertionError(url)

    async def main() -> OverseasListing:
        listing = OverseasListing(Endless(OLD))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(listing.find("MOVE"), 0.01)
        assert ended == []
        return listing

    with caplog.at_level(logging.WARNING):
        listing = asyncio.run(main())
        gc.collect()
    assert len(ended) == 1
    assert listing._loading is None
    assert caplog.records == []


async def test_a_known_symbol_does_not_wait_for_a_load(
    manual_clock: ManualClock,
) -> None:
    server = GatedServer(OLD)
    server.gate.set()
    listing = OverseasListing(server)
    await listing.find("MOVE")
    server.gate.clear()
    server.entered.clear()
    manual_clock.advance(600)
    loading = asyncio.create_task(_outcome(listing, "NOPE"))
    try:
        await asyncio.wait_for(server.entered.wait(), 10)
        assert await asyncio.wait_for(_outcome(listing, "MOVE"), 2) == "NAS"
        assert await asyncio.wait_for(_outcome(listing, "DUP"), 2) == OVERLAP
        assert not loading.done()
        server.gate.set()
        assert await asyncio.wait_for(loading, 10) == UNKNOWN
    finally:
        loading.cancel()


@pytest.mark.parametrize("loaded", [False, True])
async def test_other_exceptions_of_fetch_pass_through(
    loaded: bool, manual_clock: ManualClock
) -> None:
    """``BrokerError`` 가 아닌 예외는 그대로 나가고 잠금과 다음 때를 남기지 않는다."""
    server = FakeServer(OLD)
    listing = OverseasListing(server)
    if loaded:
        await listing.find("MOVE")
        manual_clock.advance(DAY)
    server.error = TimeoutError("늦다")
    with pytest.raises(TimeoutError):
        await listing.find("MOVE")
    server.error = None
    server.files = dict(NEW)
    assert await asyncio.wait_for(_outcome(listing, "MOVE"), 10) == "NYS"


# ── 내려받기 ────────────────────────────────────────────────────────────────

ROOT = "https://new.real.download.dws.co.kr/common/master"
URL = f"{ROOT}/nysmst.cod.zip"


def _wire(reply: Reply) -> Any:
    return FakeWire({URL: reply})


@pytest.mark.parametrize("chunks", [(b"0123456789",), (b"01234", b"56789"), (b"",)])
async def test_download_gives_the_bytes_and_sends_nothing_else(
    chunks: tuple[bytes, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """상한과 같은 크기까지 받는다. 머리말을 싣지 않고 리다이렉트를 끈다."""
    monkeypatch.setattr(kis_overseas_listing, "MAX_DOWNLOAD", 10)
    wire = _wire(Reply(chunks=chunks))
    assert await download(wire, URL) == b"".join(chunks)
    assert wire.calls == [("GET", URL, {"allow_redirects": False})]
    assert wire.open == 0


DOWNLOADS: dict[str, tuple[Reply, str]] = {
    "over": (Reply(chunks=(b"0123456789", b"x")), "상한"),
    "over-in-one-piece": (Reply(chunks=(b"0123456789x",)), "상한"),
    "over-with-a-length": (
        Reply(chunks=(b"0123456789x",), headers={"Content-Length": "11"}),
        "상한",
    ),
    "over-with-a-false-length": (
        Reply(chunks=(b"0123456789x",), headers={"Content-Length": "1"}),
        "상한",
    ),
    "never-ending": (Reply(chunks=(b"x",), repeat=True), "상한"),
    "301": (Reply(status=301, location=f"{ROOT}/elsewhere"), "상태가 301"),
    "302": (Reply(status=302, location="http://other.example/file"), "상태가 302"),
    "304": (Reply(status=304), "상태가 304"),
    "404": (Reply(status=404), "상태가 404"),
    "500": (Reply(status=500), "상태가 500"),
    "204": (Reply(status=204), "상태가 204"),
    "no-answer": (Reply(hang="get"), "TimeoutError"),
    "stops-halfway": (Reply(chunks=(b"01",), hang="body"), "TimeoutError"),
    "refused": (
        Reply(error=aiohttp.ClientConnectionError("거부")),
        "ClientConnectionError",
    ),
    "cut": (
        Reply(chunks=(b"01",), body_error=aiohttp.ClientPayloadError("끊김")),
        "ClientPayloadError",
    ),
    "os-error": (Reply(error=ConnectionResetError("끊김")), "ConnectionResetError"),
    "closed-meanwhile": (Reply(chunks=(b"01",), close_before_body=True), "Client"),
}


@pytest.mark.parametrize("cell", DOWNLOADS)
async def test_download_failures_are_broker_errors(
    cell: str, monkeypatch: pytest.MonkeyPatch, manual_clock: ManualClock
) -> None:
    """실패는 ``BrokerError`` 이고, 목록은 이어서 60초 동안 다시 받지 않는다."""
    monkeypatch.setattr(kis_overseas_listing, "MAX_DOWNLOAD", 10)
    monkeypatch.setattr(kis_overseas_listing, "DOWNLOAD_TIMEOUT", 0.05)
    reply, reason = DOWNLOADS[cell]
    wire = _wire(reply)
    with pytest.raises(BrokerError, match=reason) as caught:
        await asyncio.wait_for(download(wire, URL), 10)
    assert "nysmst.cod.zip" in str(caught.value)
    assert [call[1] for call in wire.calls] == [URL]
    assert wire.open == 0

    wire = FakeWire({item.master_url: reply for item in US_EXCHANGES})
    listing = OverseasListing(partial(download, wire))
    for _ in range(3):
        assert await asyncio.wait_for(_outcome(listing, "KO"), 10) == NOT_LOADED
    manual_clock.advance(59)
    assert await _outcome(listing, "KO") == NOT_LOADED
    assert len(wire.calls) == 1


async def test_a_closed_session_is_a_broker_error(manual_clock: ManualClock) -> None:
    """실제 세션은 닫힌 뒤에 ``RuntimeError`` 를 내므로 먼저 본다."""
    session = aiohttp.ClientSession()
    await session.close()
    with pytest.raises(BrokerError, match="세션이 닫혔습니다"):
        await download(session, URL)
    listing = OverseasListing(partial(download, session))
    assert await _outcome(listing, "KO") == NOT_LOADED


async def test_the_received_size_is_counted_after_transfer_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """실제 ``aiohttp`` 의 해석기에 gzip으로 보낸 본문을 먹인다. 소켓은 없다."""
    protocol = BaseProtocol(asyncio.get_running_loop())
    body = StreamReader(protocol, 2**16, loop=asyncio.get_running_loop())
    packed = gzip.compress(b"0" * 1000)
    decoder = DeflateBuffer(body, "gzip")
    decoder.feed_data(packed, len(packed))
    decoder.feed_eof()
    assert len(packed) < 100
    monkeypatch.setattr(kis_overseas_listing, "MAX_DOWNLOAD", 999)
    wire = _wire(Reply(content=body))
    with pytest.raises(BrokerError, match="받은 크기가 상한"):
        await download(wire, URL)


class StuckResolver(AbstractResolver):
    """이름을 묻는 데서 멈추는 가짜 풀이. 실제 풀이도 연결도 하지 않는다."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def resolve(self, host: str, port: int = 0, family: Any = 0) -> list[Any]:
        self.asked.append(host)
        await asyncio.Event().wait()
        raise AssertionError(host)

    async def close(self) -> None:
        return None


@pytest.fixture
async def stuck() -> AsyncIterator[tuple[aiohttp.ClientSession, StuckResolver]]:
    """실제 세션. 연결은 한 번에 하나라 둘째 받기는 자리를 기다린다."""
    resolver = StuckResolver()
    connector = aiohttp.TCPConnector(resolver=resolver, limit=1)
    session = aiohttp.ClientSession(connector=connector)
    yield session, resolver
    await session.close()


async def test_closing_a_real_session_during_the_lookup_is_a_broker_error(
    stuck: tuple[aiohttp.ClientSession, StuckResolver],
) -> None:
    """이름을 푸는 받기와 연결의 자리를 기다리는 받기가 모두 ``BrokerError`` 다."""
    session, resolver = stuck
    assert isinstance(session.connector, aiohttp.TCPConnector)
    looking = asyncio.create_task(download(session, URL))
    await _until(lambda: bool(resolver.asked))
    waiting = asyncio.create_task(download(session, URL))
    await _until(lambda: bool(session.connector._waiters))
    await session.close()
    ended = await asyncio.wait_for(
        asyncio.gather(looking, waiting, return_exceptions=True), 10
    )
    assert [type(item) for item in ended] == [BrokerError, BrokerError]
    assert resolver.asked == ["new.real.download.dws.co.kr"]


async def test_closing_a_real_session_fails_every_waiting_question(
    stuck: tuple[aiohttp.ClientSession, StuckResolver],
    manual_clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """취소가 아니라 실패다. 경고 한 번과 60초의 간격이 남는다."""
    session, resolver = stuck
    listing = OverseasListing(partial(download, session))
    asked = [asyncio.create_task(listing.find("KO")) for _ in range(3)]
    await _until(lambda: bool(resolver.asked))
    with caplog.at_level(logging.WARNING, LOGGER):
        await session.close()
        ended = await asyncio.wait_for(
            asyncio.gather(*asked, return_exceptions=True), 10
        )
    assert [type(item) for item in ended] == [BrokerError] * 3
    assert all(NOT_LOADED in str(item) for item in ended)
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    server = FakeServer(OLD)
    listing._fetch = server
    manual_clock.advance(59)
    assert await _outcome(listing, "KO") == NOT_LOADED
    assert server.calls == []
    manual_clock.advance(1)
    assert await _outcome(listing, "KO") == "NYS"


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
async def test_a_requested_cancellation_is_never_swallowed(
    closed: bool, stuck: tuple[aiohttp.ClientSession, StuckResolver]
) -> None:
    """받는 작업이 밖에서 취소되면 세션이 닫혔어도 취소가 그대로 나간다."""
    session, resolver = stuck
    task = asyncio.create_task(download(session, URL))
    await _until(lambda: bool(resolver.asked))
    closing = asyncio.create_task(session.close()) if closed else None
    seen: list[bool] = []
    task.add_done_callback(lambda _: seen.append(session.closed))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert task.cancelled()
    assert seen == [closed]
    if closing is not None:
        await closing


async def test_cancelling_a_download_stays_a_cancellation() -> None:
    wire = _wire(Reply(hang="get"))
    task = asyncio.create_task(download(wire, URL))
    await _until(lambda: bool(wire.calls))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_other_exceptions_of_a_download_are_not_hidden() -> None:
    wire = _wire(Reply(error=ZeroDivisionError("버그")))
    with pytest.raises(ZeroDivisionError):
        await download(wire, URL)


async def test_the_listing_loads_through_the_download() -> None:
    wire = FakeWire(
        {
            item.master_url: Reply(chunks=(OLD[item.quote_code],))
            for item in US_EXCHANGES
        }
    )
    listing = OverseasListing(partial(download, wire))
    assert await _outcome(listing, "MOVE") == "NAS"
    assert [call[1] for call in wire.calls] == [
        f"{ROOT}/nasmst.cod.zip",
        f"{ROOT}/nysmst.cod.zip",
        f"{ROOT}/amsmst.cod.zip",
    ]


def test_the_limits() -> None:
    assert (
        kis_overseas_listing.DOWNLOAD_TIMEOUT,
        kis_overseas_listing.MAX_DOWNLOAD,
        kis_overseas_listing.MAX_UNPACKED,
    ) == (10.0, 8 * 1024 * 1024, 32 * 1024 * 1024)
