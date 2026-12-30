"""미국 종목의 거래소 코드와 표기, 종목 마스터의 해석과 목록."""

from __future__ import annotations

import asyncio
import functools
import io
import logging
import re
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ante.broker.exceptions import BrokerError
from ante.core import clock
from ante.core.uncancelled import cancel_requested

if TYPE_CHECKING:
    import aiohttp

logger = logging.getLogger(__name__)

type Fetch = Callable[[str], Awaitable[bytes]]

MAX_AGE = 24 * 60 * 60.0
UNKNOWN_INTERVAL = 10 * 60.0
FAILURE_INTERVAL = 60.0

DOWNLOAD_TIMEOUT = 10.0
MAX_DOWNLOAD = 8 * 1024 * 1024
MAX_UNPACKED = 32 * 1024 * 1024
_CHUNK = 64 * 1024

_MASTER_ROOT = "https://new.real.download.dws.co.kr/common/master/"
_COLUMN_COUNT = 24
_EXCHANGE = 2
_SYMBOL = 4
_NAME = 6
_NAME_EN = 7
_KIND = 8
_CURRENCY = 9
_DIVISION = 22

_KINDS = frozenset({"1", "2", "3", "4"})
_STOCK = "2"
_ETP = "3"
_ETN_DIVISIONS = frozenset({"002", "006"})
_BROKER_SYMBOL = re.compile(r"[A-Z0-9]+(/[A-Z0-9]+)*")

_OTHER_KIND = "지수나 워런트"
_OTHER_CURRENCY = "달러가 아닌 통화"
_UNDERSTOOD = frozenset({_OTHER_KIND, _OTHER_CURRENCY})

_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_ARCHIVE_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    OSError,
    RuntimeError,
    ValueError,
)


@dataclass(frozen=True)
class USExchange:
    """미국 거래소 하나의 증권사 코드. 주문용 코드는 증권사와 주고받을 때만 쓴다."""

    quote_code: str
    order_code: str

    @property
    def master_name(self) -> str:
        """압축 속의 마스터 파일의 이름(소문자)."""
        return f"{self.quote_code.lower()}mst.cod"

    @property
    def master_url(self) -> str:
        """마스터 파일의 압축의 주소."""
        return f"{_MASTER_ROOT}{self.master_name}.zip"


US_EXCHANGES = (
    USExchange("NAS", "NASD"),
    USExchange("NYS", "NYSE"),
    USExchange("AMS", "AMEX"),
)
US_ORDER_CODES = frozenset(item.order_code for item in US_EXCHANGES)
US_WIDE_ORDER_CODE = "NASD"
"""실전의 계좌 조회에서 미국 전체를 묻는 주문용 코드."""


@dataclass(frozen=True)
class ListedSymbol:
    """목록의 한 종목. ``broker_symbol`` 은 증권사에 보낼 원문이다."""

    symbol: str
    broker_symbol: str
    exchange: USExchange
    name: str
    name_en: str
    instrument_type: str


@dataclass(frozen=True)
class Listing:
    """해석한 세 파일. ``overlapping`` 의 종목은 ``symbols`` 에 없다.

    ``unclear`` 는 겹친 종목과, 뜻을 모르고 뺀 행에만 있는 종목이다.
    """

    symbols: Mapping[str, ListedSymbol]
    overlapping: frozenset[str]
    dropped: Mapping[str, int]
    unclear: frozenset[str]


def ante_symbol(broker_symbol: str) -> str:
    """증권사의 종목 표기를 Ante의 표기로 바꾼다."""
    return broker_symbol.replace("/", ".")


def _joined(symbol: str) -> str:
    """구분 글자를 뺀 글. 표기가 어긋났는지 견줄 때만 쓴다."""
    return symbol.replace("/", "").replace(".", "")


def parse_listing(files: Mapping[USExchange, bytes]) -> Listing:
    """세 거래소의 마스터 파일의 압축을 해석한다.

    하나라도 없거나 꼴이 다르면 ``BrokerError`` 다. 넣는 행과 뜻을 모르고 뺀 행
    가운데 Ante의 표기가 같은데 거래소나 원문이 다른 것이 있으면 ``overlapping`` 이다.
    """
    found: dict[str, ListedSymbol] = {}
    origins: defaultdict[str, set[tuple[USExchange, str]]] = defaultdict(set)
    dropped: Counter[str] = Counter()
    for exchange in US_EXCHANGES:
        if exchange not in files:
            raise _broken(exchange, "파일이 없습니다")
        refused: Counter[str] = Counter()
        listed = 0
        for cells in _rows(exchange, files[exchange]):
            row = _listed(exchange, cells)
            refusal = _refusal(cells)
            if refusal is None:
                listed += 1
                found.setdefault(row.symbol, row)
            else:
                refused[refusal] += 1
            if refusal not in _UNDERSTOOD:
                origins[row.symbol].add((exchange, row.broker_symbol))
        if not listed:
            counts = ", ".join(f"{why} {count}건" for why, count in refused.items())
            raise _broken(
                exchange, f"목록에 넣을 행이 없습니다({counts or '뺀 행 없음'})"
            )
        dropped += refused
    overlapping = frozenset(key for key in found if len(origins[key]) > 1)
    symbols = {key: row for key, row in found.items() if key not in overlapping}
    return Listing(
        symbols=symbols,
        overlapping=overlapping,
        dropped={why: n for why, n in dropped.items() if why not in _UNDERSTOOD},
        unclear=frozenset(origins.keys() - symbols.keys()),
    )


async def download(session: aiohttp.ClientSession, url: str) -> bytes:
    """주소의 바이트를 받는다. 받지 못했거나 상한을 넘으면 ``BrokerError`` 다.

    리다이렉트를 따라가지 않고 인증의 머리말을 싣지 않는다. 밖에서 요청한 취소는
    바꾸지 않고, 세션이 닫히며 생긴 취소는 받지 못한 것이다.
    """
    import aiohttp

    name = url.rsplit("/", 1)[-1]
    if session.closed:
        raise BrokerError(f"{name}: 세션이 닫혔습니다")
    received = bytearray()
    try:
        async with (
            asyncio.timeout(DOWNLOAD_TIMEOUT),
            session.get(url, allow_redirects=False) as response,
        ):
            if response.status != 200:
                raise BrokerError(f"{name}: 응답의 상태가 {response.status}입니다")
            async for chunk in response.content.iter_chunked(_CHUNK):
                received += chunk
                if len(received) > MAX_DOWNLOAD:
                    raise BrokerError(f"{name}: 받은 크기가 상한을 넘습니다")
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        raise BrokerError(f"{name}: 받지 못했습니다({type(exc).__name__})") from exc
    except asyncio.CancelledError as exc:
        if not session.closed or cancel_requested():
            raise
        raise BrokerError(f"{name}: 받는 도중에 세션이 닫혔습니다") from exc
    return bytes(received)


async def load_listing(fetch: Fetch) -> Listing:
    """세 파일을 ``fetch`` 로 받아 해석하고, 겹친 종목과 뺀 행의 수를 경고로 남긴다.

    ``fetch`` 는 주소를 받아 바이트를 답하고 실패를 ``BrokerError`` 로 낸다.
    """
    files = {exchange: await fetch(exchange.master_url) for exchange in US_EXCHANGES}
    listing = parse_listing(files)
    if listing.overlapping:
        logger.warning(
            "미국 종목 마스터의 겹친 종목 %d건: 답하지 않는다", len(listing.overlapping)
        )
    for reason, count in listing.dropped.items():
        logger.warning("미국 종목 마스터에서 뺀 행 %d건: %s", count, reason)
    return listing


async def fetch_public_listing() -> Listing:
    """계좌와 인증 없이 세션을 열어 목록을 한 번 받고 닫는다."""
    import aiohttp

    async with aiohttp.ClientSession() as session:
        return await load_listing(functools.partial(download, session))


class OverseasListing:
    """종목을 물으면 거래소와 증권사의 표기를 답하는 목록.

    처음 물을 때 받고, 하루가 지났거나 모르는 종목이면 간격을 지켜 다시 받는다.
    """

    def __init__(self, fetch: Fetch) -> None:
        self._fetch = fetch
        self._loading: asyncio.Task[None] | None = None
        self._listing: Listing | None = None
        self._loaded_at = 0.0
        self._next_load_at = float("-inf")
        self._failure = ""

    async def find(self, symbol: str) -> ListedSymbol:
        """Ante의 표기로 종목을 찾는다. 물음의 글자는 고치지 않는다.

        모르는 종목, 겹친 종목, 받지 못한 목록은 글이 다른 ``BrokerError`` 다.
        ``fetch`` 가 낸 다른 예외는 그대로 나간다.
        """
        listing = await self._current(symbol)
        if symbol in listing.overlapping:
            raise BrokerError(f"미국 종목 마스터에서 겹친 종목입니다: {symbol!r}")
        row = listing.symbols.get(symbol)
        if row is None:
            raise BrokerError(
                f"미국 종목 마스터에 없는 모르는 종목입니다: {symbol!r}"
                + (f" ({self._failure})" if self._failure else "")
            )
        return row

    def known(self, symbol: str) -> ListedSymbol | None:
        """메모리의 목록이 아는 종목. 받지 못했거나 모르거나 겹쳤으면 ``None`` 이다."""
        return None if self._listing is None else self._listing.symbols.get(symbol)

    def start(self, symbol: str | None) -> asyncio.Task[None] | None:
        """받을 때이면 받기를 시작하고, 도는 받기를 준다. 기다리지 않는다."""
        if self._loading is None and self._due(symbol):
            self._loading = asyncio.create_task(self._reload())
            self._loading.add_done_callback(self._loaded)
        return self._loading

    async def all(self) -> tuple[ListedSymbol, ...]:
        """겹친 종목을 뺀 전부. 낡음과 실패의 규칙은 ``find`` 와 같다."""
        return tuple((await self._current(None)).symbols.values())

    async def unlisted(self, originals: Collection[str]) -> frozenset[str]:
        """증권사가 응답에 적은 원문 가운데 이 목록이 답하지 않는 종목(Ante의 표기).

        겹친 종목과 목록에 없는 종목이다. 표기의 꼴이 아니거나, 목록에 없는데 구분
        글자만 다른 종목이 있으면 ``BrokerError`` 다. 모르는 원문으로 다시 받지 않는다.
        """
        listing = await self._current(None)
        for original in originals:
            if not _BROKER_SYMBOL.fullmatch(original):
                raise BrokerError(f"보유 종목의 표기를 모릅니다: {original!r}")
        held = {ante_symbol(original) for original in originals}
        unknown = held - listing.symbols.keys() - listing.overlapping
        if unknown:
            known = {_joined(s) for s in (*listing.symbols, *listing.overlapping)}
            if misspelled := sorted(s for s in unknown if _joined(s) in known):
                raise BrokerError(
                    f"보유 종목의 표기가 미국 종목 마스터와 다릅니다: {misspelled}"
                )
        return frozenset(unknown | (held & listing.overlapping))

    async def _current(self, symbol: str | None) -> Listing:
        """필요하면 다시 받은 뒤의 목록. 한 번도 받지 못했으면 ``BrokerError``."""
        if self._due(symbol) and (loading := self.start(symbol)) is not None:
            await asyncio.shield(loading)
        if self._listing is None:
            raise BrokerError(self._failure)
        return self._listing

    def _loaded(self, task: asyncio.Task[None]) -> None:
        """끝난 받기를 비우고, 받기가 낸 다른 예외를 거둬 오류 로그로 남긴다."""
        self._loading = None
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error(
                "미국 종목 마스터를 받다가 예외가 났습니다: %s",
                type(error).__name__,
                exc_info=error,
            )

    def _due(self, symbol: str | None) -> bool:
        """지금 다시 받아야 하는가. ``None`` 은 전체를 묻는 것이다."""
        now = clock.monotonic()
        if now < self._next_load_at:
            return False
        if self._listing is None or now - self._loaded_at >= MAX_AGE:
            return True
        return (
            symbol is not None
            and symbol not in self._listing.symbols
            and symbol not in self._listing.overlapping
        )

    async def _reload(self) -> None:
        """목록을 바꾼다. 받지 못하면 앞의 목록을 두고 까닭과 다음 때를 적는다."""
        try:
            listing = await load_listing(self._fetch)
        except BrokerError as exc:
            self._failure = f"미국 종목 마스터를 받지 못했습니다: {exc}"
            self._next_load_at = clock.monotonic() + FAILURE_INTERVAL
            logger.warning("%s", self._failure)
            return
        self._listing = listing
        self._failure = ""
        self._loaded_at = clock.monotonic()
        self._next_load_at = self._loaded_at + UNKNOWN_INTERVAL


def _broken(exchange: USExchange, reason: str) -> BrokerError:
    """어느 거래소의 파일이 왜 틀렸는지 말하는 오류. 줄의 원문은 싣지 않는다."""
    return BrokerError(f"{exchange.quote_code} 종목 마스터가 틀렸습니다: {reason}")


def _rows(exchange: USExchange, data: bytes) -> Iterator[list[str]]:
    """제목 줄을 뺀 행의 칸들. 열의 수와 거래소 코드가 다르면 ``BrokerError``."""
    lines = _text(exchange, data).rstrip("\r\n").split("\n")
    for number, line in enumerate(lines, start=1):
        cells = [cell.strip(" ") for cell in line.removesuffix("\r").split("\t")]
        if len(cells) != _COLUMN_COUNT:
            raise _broken(exchange, f"{number}번째 줄의 열이 {len(cells)}개입니다")
        if cells[_EXCHANGE] == exchange.quote_code:
            yield cells
        elif number > 1 or cells[_KIND].isdigit():
            raise _broken(exchange, f"{number}번째 줄의 거래소 코드가 다릅니다")


def _text(exchange: USExchange, data: bytes) -> str:
    """압축 속의 마스터 파일의 글. 푼 크기는 상한보다 하나 더 읽어 센다."""
    content = b""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as packed:
            members = [
                info
                for info in packed.infolist()
                if info.filename.lower() == exchange.master_name
            ]
            method = members[0].compress_type if len(members) == 1 else None
            if method in _METHODS:
                with packed.open(members[0]) as unpacked:
                    content = unpacked.read(MAX_UNPACKED + 1)
    except _ARCHIVE_ERRORS as exc:
        reason = f"압축을 풀지 못했습니다({type(exc).__name__})"
        raise _broken(exchange, reason) from exc
    if method is None:
        raise _broken(exchange, f"이름이 맞는 파일이 {len(members)}개입니다")
    if method not in _METHODS:
        raise _broken(exchange, f"받지 않는 압축의 방식입니다({method})")
    if len(content) > MAX_UNPACKED:
        raise _broken(exchange, "푼 크기가 상한을 넘습니다")
    try:
        return content.decode("cp949")
    except UnicodeDecodeError as exc:
        raise _broken(exchange, "cp949로 읽지 못했습니다") from exc


def _refusal(cells: list[str]) -> str | None:
    """행을 목록에 넣지 않는 까닭. 넣는 행이면 ``None``."""
    if not _BROKER_SYMBOL.fullmatch(cells[_SYMBOL]):
        return "종목의 글자"
    if cells[_KIND] not in _KINDS:
        return "모르는 유형"
    if cells[_KIND] not in (_STOCK, _ETP):
        return _OTHER_KIND
    if not cells[_CURRENCY]:
        return "빈 통화"
    return None if cells[_CURRENCY] == "USD" else _OTHER_CURRENCY


def _listed(exchange: USExchange, cells: list[str]) -> ListedSymbol:
    """행의 종목. 목록에 넣을지는 ``_refusal`` 이 정한다."""
    instrument_type = "stock"
    if cells[_KIND] == _ETP:
        instrument_type = "etn" if cells[_DIVISION] in _ETN_DIVISIONS else "etf"
    return ListedSymbol(
        symbol=ante_symbol(cells[_SYMBOL]),
        broker_symbol=cells[_SYMBOL],
        exchange=exchange,
        name=cells[_NAME],
        name_en=cells[_NAME_EN],
        instrument_type=instrument_type,
    )
