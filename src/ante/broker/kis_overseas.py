"""한국투자증권 해외(미국) 주식 어댑터. 조회만 답하고 주문은 거부한다."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ante.broker.exceptions import BrokerError, IncompleteListError
from ante.broker.kis import KISBaseAdapter
from ante.broker.kis_overseas_listing import (
    US_EXCHANGES,
    US_ORDER_CODES,
    US_WIDE_ORDER_CODE,
    ListedSymbol,
    OverseasListing,
    ante_symbol,
    download,
)
from ante.broker.kis_response import (
    KISOverseasBar,
    KISOverseasBars,
    KISOverseasBuyable,
    KISOverseasHolding,
    KISOverseasPrice,
    finite_total,
    require_one_bar_each,
)
from ante.broker.models import CommissionInfo, StopLimitTerms
from ante.core.market_data_vocab import CANONICAL_TIMEFRAMES
from ante.core.price import is_valid_price

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)

US = "US"
DAY_MINUTES = 24 * 60
MAX_BAR_PAGES = 100


@dataclass(frozen=True)
class OverseasQuery:
    """증권사에 보내는 조회 하나. 모의투자가 지원하지 않으면 모의 코드가 없다.

    이어 받는 조회는 거래 코드가 있는 환경마다 한 쪽의 최대 건수가 있다.
    """

    name: str
    path: str
    live_tr_id: str
    paper_tr_id: str | None
    live_page_limit: int | None = None
    paper_page_limit: int | None = None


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
BALANCE = OverseasQuery(
    name="balance",
    path="/uapi/overseas-stock/v1/trading/inquire-balance",
    live_tr_id="TTTS3012R",
    paper_tr_id="VTTS3012R",
    live_page_limit=100,
    paper_page_limit=20,
)
BUYABLE = OverseasQuery(
    name="buyable",
    path="/uapi/overseas-stock/v1/trading/inquire-psamount",
    live_tr_id="TTTS3007R",
    paper_tr_id="VTTS3007R",
)
BALANCE_LIST = BALANCE.path.rsplit("/", 1)[-1]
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
        self._unlisted: frozenset[str] = frozenset()
        self._unfinished_lists.ask_in_parts(BALANCE_LIST)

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

    async def get_account_balance(self) -> dict[str, Any]:
        """달러의 잔고. 보유와 현금 가운데 하나라도 읽지 못하면 오류다.

        현금은 외화의 주문 가능 금액이고 나머지는 보유의 합이다. 환산하지 않는다.
        """
        held = (await self._holdings()).values()
        cash = await self._buyable(self.purchasable_probe_symbol, None)
        worth = finite_total(holding.eval_amount for holding in held)
        return {
            "cash": cash.amount,
            "cash_d2": cash.amount,
            "total_assets": finite_total((cash.amount, worth)),
            "purchase_amount": finite_total(h.purchase_amount for h in held),
            "eval_amount": worth,
            "total_profit_loss": finite_total(h.profit_loss for h in held),
            "currency": cash.currency,
        }

    async def get_positions(self) -> list[dict[str, Any]]:
        """보유 종목. 한 종목은 한 행이고, 온전하지 않은 목록은 오류다."""
        held = await self._holdings()
        return [_position(symbol, holding) for symbol, holding in held.items()]

    async def get_account_positions(self) -> list[dict[str, Any]]:
        """대사용 보유. ``get_positions`` 와 같은 목록의 세 칸이다."""
        return [
            {
                "symbol": symbol,
                "quantity": holding.quantity,
                "avg_price": holding.avg_price,
            }
            for symbol, holding in (await self._holdings()).items()
        ]

    async def get_buyable(
        self,
        symbol: str,
        price: float | None = None,
        order_type: str = "market",
    ) -> dict[str, float]:
        """외화의 매수 가능 금액과 수량. 단가를 주지 않으면 현재가로 묻는다.

        ``order_type`` 은 보지 않는다. 글로 적을 수 없는 단가는 요청 전에 거부한다.
        """
        found = await self._buyable(symbol, price)
        return {
            "order_buyable_amount": found.amount,
            "max_buyable_amount": found.amount,
            "order_cash": found.amount,
            "order_buyable_qty": found.quantity,
            "max_buyable_qty": found.quantity,
        }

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

    async def _holdings(self) -> dict[str, KISOverseasHolding]:
        """Ante의 표기마다의 보유. 끝까지 못 받으면 오류가 합친 보유를 나른다."""
        rows: list[tuple[frozenset[str], object]] = []
        try:
            for code, answered in self._exchanges():
                params = {
                    **self._account(),
                    "OVRS_EXCG_CD": code,
                    "TR_CRCY_CD": "USD",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": "",
                }
                found = await self._get_all(BALANCE, params, "output1")
                rows += [(answered, row) for row in found]
        except IncompleteListError as exc:
            rows += [(answered, row) for row in exc.received]
            held, _ = await self._merged(rows)
            exc.received = [_position(symbol, h) for symbol, h in held.items()]
            raise
        await self._unfinished_lists.all_finished(BALANCE_LIST)
        held, unlisted = await self._merged(rows)
        if unlisted and unlisted != self._unlisted:
            logger.warning(
                "종목 마스터가 답하지 않는 보유 종목: %s", ", ".join(sorted(unlisted))
            )
        self._unlisted = unlisted
        return held

    def _exchanges(self) -> list[tuple[str, frozenset[str]]]:
        """보유를 물을 거래소와 그 답에 올 수 있는 거래소. 실전은 한 번이 전체다."""
        if self.is_paper:
            codes = [item.order_code for item in US_EXCHANGES]
            return [(code, frozenset({code})) for code in codes]
        return [(US_WIDE_ORDER_CODE, US_ORDER_CODES)]

    async def _merged(
        self, rows: list[tuple[frozenset[str], object]]
    ) -> tuple[dict[str, KISOverseasHolding], frozenset[str]]:
        """행을 읽어 종목마다 하나로 합친 것과, 목록이 답하지 않는 종목."""
        read = [KISOverseasHolding.from_row(row, answered) for answered, row in rows]
        held = [holding for holding in read if holding is not None]
        if not held:
            return {}, frozenset()
        unlisted = await self._listing.unlisted({h.broker_symbol for h in held})
        lots: dict[str, list[KISOverseasHolding]] = {}
        for holding in held:
            lots.setdefault(ante_symbol(holding.broker_symbol), []).append(holding)
        whole = {s: KISOverseasHolding.merged(rows) for s, rows in lots.items()}
        return whole, unlisted

    async def _buyable(self, symbol: str, price: float | None) -> KISOverseasBuyable:
        """종목과 단가로 묻는 외화의 주문 가능 금액. 단가가 없으면 현재가다."""
        self._ensure_connected()
        unit = None if price is None else price_text(price)
        row = await self._listing.find(symbol)
        params = {
            **self._account(),
            "OVRS_EXCG_CD": row.exchange.order_code,
            "OVRS_ORD_UNPR": unit or price_text(await self.get_current_price(symbol)),
            "ITEM_CD": row.broker_symbol,
        }
        return KISOverseasBuyable.from_body(await self._get(BUYABLE, params))

    def _account(self) -> dict[str, str]:
        """계좌의 조회마다 같은 인자."""
        return {"CANO": self.account_no[:8], "ACNT_PRDT_CD": self.account_no[8:10]}

    def _tr_id(self, query: OverseasQuery) -> str:
        """이 환경의 거래 코드. 연결 전이거나 지원하지 않으면 ``BrokerError``."""
        self._ensure_connected()
        tr_id = query.paper_tr_id if self.is_paper else query.live_tr_id
        if tr_id is None:
            raise BrokerError(f"모의투자가 지원하지 않는 조회입니다: {query.name}")
        return tr_id

    async def _get(
        self, query: OverseasQuery, params: dict[str, str]
    ) -> dict[str, Any]:
        """표의 조회 하나를 보낸다. 모의투자가 지원하지 않으면 보내지 않는다."""
        tr_id = self._tr_id(query)
        url = f"{self.base_url}{query.path}"
        return await self._request("GET", url, tr_id, params=params)

    async def _get_all(
        self, query: OverseasQuery, params: dict[str, str], row_key: str
    ) -> list[dict[str, Any]]:
        """표의 조회 하나를 끝까지 이어 받는다. 최대 건수가 없으면 보내지 않는다."""
        tr_id = self._tr_id(query)
        limit = query.paper_page_limit if self.is_paper else query.live_page_limit
        if limit is None:
            raise BrokerError(f"이어 받는 조회가 아닙니다: {query.name}")
        return await self._request_paginated(
            "GET",
            f"{self.base_url}{query.path}",
            tr_id,
            params,
            row_key=row_key,
            page_limit=limit,
            cursor_suffix="200",
            object_row=True,
        )

    async def _fetch(self, url: str) -> bytes:
        """종목 마스터의 파일 하나를 이 연결의 세션으로 받는다."""
        self._ensure_connected()
        return await download(self._session, url)

    def _ensure_connected(self) -> None:
        """연결 전이거나 끊은 뒤면 ``BrokerError``."""
        if not self.is_connected:
            raise BrokerError("해외 어댑터가 증권사에 연결되지 않았습니다")


def price_text(price: float) -> str:
    """요청에 싣는 단가의 글. 지수 표기 없이 소수 여덟째 자리까지다.

    유한한 양수가 아니거나 그 자리에서 0이 되는 단가는 ``BrokerError`` 다.
    """
    text = f"{price:.8f}".rstrip("0").rstrip(".") if is_valid_price(price) else "0"
    if text == "0":
        raise BrokerError(f"요청에 실을 수 없는 단가입니다: {price!r}")
    return text


def _position(symbol: str, holding: KISOverseasHolding) -> dict[str, Any]:
    """보유 하나의 반환 dict."""
    return {
        "symbol": symbol,
        "name": holding.name,
        "quantity": holding.quantity,
        "avg_price": holding.avg_price,
        "current_price": holding.current_price,
        "eval_amount": holding.eval_amount,
        "profit_loss": holding.profit_loss,
        "profit_loss_rate": holding.profit_loss_rate,
    }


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
