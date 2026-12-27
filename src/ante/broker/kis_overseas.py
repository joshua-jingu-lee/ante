"""한국투자증권 해외(미국) 주식 어댑터. 가상 계좌가 현재가와 봉과 종목 목록을 읽는다."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ante.broker.exceptions import BrokerError
from ante.broker.kis import KISBaseAdapter
from ante.broker.kis_overseas_listing import ListedSymbol, OverseasListing, download
from ante.broker.kis_response import (
    KISOverseasBar,
    KISOverseasBars,
    KISOverseasPrice,
    require_one_bar_each,
)
from ante.broker.models import CommissionInfo, StopLimitTerms
from ante.core.market_data_vocab import CANONICAL_TIMEFRAMES

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

US = "US"
DAY_MINUTES = 24 * 60
MAX_BAR_PAGES = 100


@dataclass(frozen=True)
class OverseasQuery:
    """증권사에 보내는 조회 하나. 모의투자가 지원하지 않으면 모의 코드가 없다."""

    name: str
    path: str
    live_tr_id: str
    paper_tr_id: str | None


PRICE = OverseasQuery(
    name="price",
    path="/uapi/overseas-price/v1/quotations/price",
    live_tr_id="HHDFS00000300",
    paper_tr_id="HHDFS00000300",
)


DAILY = OverseasQuery(
    name="daily",
    path="/uapi/overseas-price/v1/quotations/dailyprice",
    live_tr_id="HHDFS76240000",
    paper_tr_id="HHDFS76240000",
)
MINUTES = OverseasQuery(
    name="minutes",
    path="/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice",
    live_tr_id="HHDFS76950200",
    paper_tr_id=None,
)
DAILY_ROWS = 100
MINUTE_ROWS = 120


class KISOverseasAdapter(KISBaseAdapter):
    """한국투자증권 해외주식(미국) 전용 어댑터.

    증권사에 보내는 조회는 이 파일의 ``OverseasQuery`` 의 행뿐이다. 주문과 정정과
    취소, 아직 없는 조회는 아무것도 보내지 않고 ``BrokerError`` 로 거부한다.
    """

    broker_id: str = "kis-overseas"
    broker_name: str = "한국투자증권 해외"
    broker_short_name: str = "KIS"
    purchasable_probe_symbol: str = "AAPL"

    def __init__(
        self,
        config: dict[str, Any],
        eventbus: EventBus | None = None,
    ) -> None:
        super().__init__({"exchange": US, "currency": "USD", **config}, eventbus)
        self._commission = CommissionInfo(
            buy_commission_rate=config["buy_commission_rate"],
            sell_commission_rate=config["sell_commission_rate"],
        )
        self._listing = OverseasListing(self._fetch)

    @classmethod
    def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> frozenset[str]:
        """설정과 무관하게 지정가 하나."""
        return frozenset({"limit"})

    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회. 목록이 답하지 않는 종목은 증권사에 묻지 않는다."""
        self._ensure_connected()
        row = await self._listing.find(symbol)
        body = await self._get(PRICE, _quote_params(row))
        return KISOverseasPrice.from_body(body, _listed(row)).price

    async def get_ohlcv(
        self, symbol: str, timeframe: str = "1d", limit: int = 100
    ) -> list[dict[str, Any]]:
        """최신의 봉을 ``limit`` 건까지 오름차순으로 낸다. 도중에 실패하면 오류다.

        일봉의 시각은 현지 날짜의 00:00 UTC, 분봉의 시각은 봉의 시작의 UTC다. 마지막
        봉은 끝나지 않았을 수 있다. 어휘 밖의 주기와 닿을 수 없는 건수는 묻지 않는다.
        """
        self._ensure_connected()
        minutes = _bar_minutes(timeframe)
        _check_count(limit, DAILY_ROWS if minutes == DAY_MINUTES else MINUTE_ROWS)
        row = await self._listing.find(symbol)
        found = await self._bars(row, minutes, limit)
        require_one_bar_each(found, minutes)
        return [
            {
                "timestamp": bar.timestamp,
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
            }
            for bar in found[-limit:]
        ]

    async def _bars(
        self, row: ListedSymbol, minutes: int, limit: int
    ) -> list[KISOverseasBar]:
        """가장 오래된 행을 다시 물으며 ``limit`` 건이 차거나 끝날 때까지 받는다."""
        intraday = minutes != DAY_MINUTES
        query = MINUTES if intraday else DAILY
        found: list[KISOverseasBar] = []
        oldest: KISOverseasBar | None = None
        for _ in range(MAX_BAR_PAGES):
            base = "" if oldest is None else oldest.cursor
            body = await self._get(query, _bar_params(row, minutes, base))
            page = KISOverseasBars.from_body(body, _listed(row), minutes=intraday)
            older = page.before(oldest, again=intraday)
            if not older:
                return found
            oldest = older[0]
            found = [bar for bar in older if bar.is_bar] + found
            if len(found) >= limit:
                return found
        raise BrokerError(
            f"봉을 {MAX_BAR_PAGES}쪽까지 받고도 요청한 건수에 못 미칩니다: {limit}"
        )

    async def get_instruments(self, exchange: str = US) -> list[dict[str, Any]]:
        """미국 종목의 목록 전부. ``US`` 가 아닌 거래소는 묻지 않고 거부한다."""
        if exchange != US:
            raise BrokerError(
                f"해외 어댑터의 종목 목록은 {US}만 답합니다: {exchange!r}"
            )
        self._ensure_connected()
        return [
            {
                "symbol": row.symbol,
                "name": row.name,
                "name_en": row.name_en,
                "instrument_type": row.instrument_type,
                "listed": True,
            }
            for row in await self._listing.all()
        ]

    def get_commission_info(self) -> CommissionInfo:
        """설정의 매수와 매도의 요율."""
        return self._commission

    def normalize_symbol(self, symbol: str) -> str:
        """받은 글자 그대로. 모르는 표기는 목록이 거부한다."""
        return symbol

    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        stop_price: float | None = None,
    ) -> str:
        """신규 주문을 거부한다."""
        raise _refused("신규")

    async def cancel_order(
        self,
        order_id: str,
        *,
        stop_limit: StopLimitTerms | None = None,
        once: bool = False,
    ) -> bool:
        """취소를 거부한다."""
        raise _refused("취소")

    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        price: float | None = None,
        order_type: str = "limit",
    ) -> bool:
        """정정을 거부한다."""
        raise _refused("정정")

    async def get_account_balance(self) -> dict[str, float]:
        """아직 없다."""
        raise _missing("잔고")

    async def get_positions(self) -> list[dict[str, Any]]:
        """아직 없다."""
        raise _missing("보유")

    async def get_account_positions(self) -> list[dict[str, Any]]:
        """아직 없다."""
        raise _missing("대사용 보유")

    async def get_buyable(
        self,
        symbol: str,
        price: float | None = None,
        order_type: str = "market",
    ) -> dict[str, float]:
        """아직 없다."""
        raise _missing("매수 가능 금액")

    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        """아직 없다."""
        raise _missing("주문의 상태")

    async def get_pending_orders(self) -> list[dict[str, Any]]:
        """아직 없다."""
        raise _missing("미체결")

    async def get_order_history(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """아직 없다."""
        raise _missing("주문 이력")

    async def _get(
        self, query: OverseasQuery, params: dict[str, str]
    ) -> dict[str, Any]:
        """표의 조회 하나를 보낸다. 모의투자가 지원하지 않으면 보내지 않는다."""
        self._ensure_connected()
        tr_id = query.paper_tr_id if self.is_paper else query.live_tr_id
        if tr_id is None:
            raise BrokerError(f"모의투자가 지원하지 않는 조회입니다: {query.name}")
        url = f"{self.base_url}{query.path}"
        return await self._request("GET", url, tr_id, params=params)

    async def _fetch(self, url: str) -> bytes:
        """종목 마스터의 파일 하나를 이 연결의 세션으로 받는다."""
        self._ensure_connected()
        return await download(self._session, url)

    def _ensure_connected(self) -> None:
        """연결 전이거나 끊은 뒤면 ``BrokerError``."""
        if not self.is_connected:
            raise BrokerError("해외 어댑터가 증권사에 연결되지 않았습니다")


def _listed(row: ListedSymbol) -> str:
    """응답의 종목(``rsym``)과 견줄 글."""
    return f"{row.exchange.quote_code}{row.broker_symbol}"


def _quote_params(row: ListedSymbol) -> dict[str, str]:
    """시세의 조회마다 같은 인자. 거래소와 표기는 목록의 행에서만 온다."""
    return {"AUTH": "", "EXCD": row.exchange.quote_code, "SYMB": row.broker_symbol}


def _bar_minutes(timeframe: str) -> int:
    """주기의 분. 어휘 밖의 주기는 ``BrokerError``."""
    match timeframe:
        case "1m":
            return 1
        case "5m":
            return 5
        case "15m":
            return 15
        case "1h":
            return 60
        case "1d":
            return DAY_MINUTES
    known = ", ".join(CANONICAL_TIMEFRAMES)
    raise BrokerError(f"봉의 주기는 {known} 가운데 하나입니다: {timeframe!r}")


def _check_count(limit: int, rows: int) -> None:
    """겹침을 빼고 정한 쪽의 수로 닿을 수 있는 건수인지 본다."""
    reach = rows + (rows - 1) * (MAX_BAR_PAGES - 1)
    if type(limit) is not int or not 1 <= limit <= reach:
        raise BrokerError(f"봉의 건수는 1부터 {reach}까지의 정수입니다: {limit!r}")


def _bar_params(row: ListedSymbol, minutes: int, base: str) -> dict[str, str]:
    """봉의 조회의 인자. ``base`` 는 다시 물을 봉의 글이고 첫 쪽이면 비어 있다."""
    asked = _quote_params(row)
    if minutes == DAY_MINUTES:
        return {**asked, "GUBN": "0", "BYMD": base, "MODP": "1"}
    return {
        **asked,
        "NMIN": str(minutes),
        "PINC": "1",
        "NEXT": "1" if base else "",
        "NREC": str(MINUTE_ROWS),
        "FILL": "",
        "KEYB": base,
    }


def _refused(what: str) -> BrokerError:
    """주문의 거부. 주문을 보내는 길이 아직 없다."""
    return BrokerError(f"해외 어댑터는 주문을 받지 않습니다: {what}")


def _missing(what: str) -> BrokerError:
    """아직 만들지 않은 조회의 오류."""
    return BrokerError(f"해외 어댑터에 아직 없는 조회입니다: {what}")
