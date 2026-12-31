"""한국투자증권 해외(미국) 주식 어댑터. 지정가의 신규 주문과 취소를 보낸다."""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC
from typing import TYPE_CHECKING, Any, NamedTuple

from ante.broker.base import ensure_order_side, ensure_order_type
from ante.broker.exceptions import (
    BrokerError,
    CancelUnconfirmedError,
    IncompleteListError,
    ModifyNotAppliedError,
    OrderNotFoundError,
)
from ante.broker.kis import (
    KISBaseAdapter,
    _answered_refusal,
    _order_outcome_unknown,
    _placed_output,
    _StopLimitCall,
    _told_as_error,
    _unsent_as_refused,
)
from ante.broker.kis_overseas_end import cancel_ended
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
    KISOrderOutput,
    KISOverseasBar,
    KISOverseasBars,
    KISOverseasBuyable,
    KISOverseasHolding,
    KISOverseasOrderRow,
    KISOverseasPlace,
    KISOverseasPrice,
    finite_total,
    require_one_bar_each,
)
from ante.broker.models import CommissionInfo, StopLimitTerms
from ante.broker.submission_match import Terms, same_terms
from ante.broker.unfinished_lists import uncounted
from ante.core import clock
from ante.core.fill_report import order_number_key
from ante.core.market_data_vocab import CANONICAL_TIMEFRAMES
from ante.core.price import is_valid_price
from ante.core.request_line import order_place
from ante.core.time import default_order_history_range, local_date

if TYPE_CHECKING:
    from datetime import date, tzinfo

    from ante.eventbus.bus import EventBus

logger = logging.getLogger(__name__)

US = "US"
DAY_MINUTES = 24 * 60
MAX_BAR_PAGES = 100
PREPARE_SECONDS, HELD_SECONDS = 10.0, 5.0
"주문의 거래소를 정하는 기한과, 그 안에서 보유의 조회의 끝을 기다리는 시간."


class KnownOrder(NamedTuple):
    """주문의 사실. ``sent`` 와 ``time`` 은 낼 때 적은 값과 답의 주문시각이다."""

    day: str
    place: KISOverseasPlace
    left: float
    sent: Terms | None = None
    time: str = ""
    timed: bool = False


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
FILLS = OverseasQuery(
    name="fills",
    path="/uapi/overseas-stock/v1/trading/inquire-ccnl",
    live_tr_id="TTTS3035R",
    paper_tr_id="VTTS3035R",
    live_page_limit=20,
    paper_page_limit=15,
)
OPEN_ORDERS = OverseasQuery(
    name="open-orders",
    path="/uapi/overseas-stock/v1/trading/inquire-nccs",
    live_tr_id="TTTS3018R",
    paper_tr_id=None,
    live_page_limit=40,
)


@dataclass(frozen=True)
class OverseasOrder:
    """증권사에 보내는 지정가의 신규 주문의 한 방향이나 취소."""

    path: str
    live_tr_id: str
    paper_tr_id: str
    sell_type: str


BUY = OverseasOrder(
    path="/uapi/overseas-stock/v1/trading/order",
    live_tr_id="TTTT1002U",
    paper_tr_id="VTTT1002U",
    sell_type="",
)
SELL = OverseasOrder(
    path="/uapi/overseas-stock/v1/trading/order",
    live_tr_id="TTTT1006U",
    paper_tr_id="VTTT1001U",
    sell_type="00",
)
CANCEL = OverseasOrder(
    path="/uapi/overseas-stock/v1/trading/order-rvsecncl",
    live_tr_id="TTTT1004U",
    paper_tr_id="VTTT1004U",
    sell_type="",
)
HISTORY_MISMATCH = "order-history-mismatch"
OPEN_ORDERS_MISMATCH = "open-orders-mismatch"
SHOWN_ORDERS = 3
_SHOWABLE_NUMBER = re.compile("[A-Za-z0-9]{1,20}")
OPEN_ORDERS_LIST = OPEN_ORDERS.path.rsplit("/", 1)[-1]
BALANCE_LIST = BALANCE.path.rsplit("/", 1)[-1]
DAILY_ROWS = 100
MINUTE_ROWS = 120


class KISOverseasAdapter(KISBaseAdapter):
    """한국투자증권 해외주식(미국) 전용 어댑터.

    증권사에 보내는 조회는 이 파일의 ``OverseasQuery`` 의 행뿐이고 신규 주문과
    취소는 ``OverseasOrder`` 의 행뿐이다. 정정은 아무것도 보내지 않고 ``BrokerError``
    로 거부한다. 설정의 ``day_zone`` 은 계좌의 하루의 시간대이고 없으면 만들지 못한다.
    """

    broker_id: str = "kis-overseas"
    broker_name: str = "한국투자증권 해외"
    broker_short_name: str = "KIS"
    purchasable_probe_symbol: str = "AAPL"
    history_proofs = frozenset()
    time_switch: bool = False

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
        self._day_zone: tzinfo = config["day_zone"]
        self._listing = OverseasListing(self._fetch)
        self._unlisted: frozenset[str] = frozenset()
        self._unfinished_lists.ask_in_parts(BALANCE_LIST)
        self._ready: dict[tuple[str, str], KISOverseasPlace] = {}
        self._known: dict[str, KnownOrder] = {}
        self._known_on: date | None = None
        self._asking: tuple[list[KISOverseasPlace], asyncio.Task[None]] | None = None

    @property
    def splits_by_time(self) -> bool:
        """접수의 시각이 다른 행을 우리 주문에서 빼는지. 모의투자는 언제나 거짓이다."""
        return self.time_switch and not self.is_paper

    async def disconnect(self) -> None:
        """연결을 끊고 주문의 준비의 답을 비운다."""
        await super().disconnect()
        self._ready.clear()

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

    async def prepare_order(self, symbol: str, side: str) -> bool:
        """주문의 거래소와 증권사의 표기를 정해 둔다. 정하지 못하면 ``BrokerError``.

        기다린 뒤에 정했으면 참이다. 보유의 행은 목록이 답하지 못한 매도에만 쓴다.
        """
        self._ensure_connected()
        ensure_order_side(side)
        loading = self._listing.start(symbol)
        if waited := (place := self._known_place(symbol)) is None:
            place = await self._find_place(symbol, side, loading)
        self._ensure_connected()
        if place is None:
            raise BrokerError(
                f"주문의 거래소를 종목 마스터와 보유에서 찾지 못했습니다: {symbol!r}"
            )
        self._ready[symbol, side] = place
        return waited

    def _known_place(
        self, symbol: str, rows: list[KISOverseasPlace] | None = None
    ) -> KISOverseasPlace | None:
        """받은 보유의 행이 하나로 말하는 거래소, 아니면 메모리의 목록이 아는 것."""
        held = {row for row in rows or [] if ante_symbol(row.broker_symbol) == symbol}
        if len(held) == 1 and (place := held.pop()).exchange in US_ORDER_CODES:
            return place
        row = self._listing.known(symbol)
        if row is None:
            return None
        return KISOverseasPlace(row.exchange.order_code, row.broker_symbol)

    async def _find_place(
        self, symbol: str, side: str, loading: asyncio.Task[None] | None
    ) -> KISOverseasPlace | None:
        """기한까지 기다린다. 조회와 받기를 끊지 않고, 합류한 조회면 한 번 더 묻는다."""
        before = self._asking
        rows, asking = self._ask_held() if side == "sell" else ([], None)
        joined = asking is not None and self._asking is before
        with suppress(TimeoutError):
            async with asyncio.timeout(PREPARE_SECONDS):
                if asking is not None:
                    await asyncio.wait({asking}, timeout=HELD_SECONDS)
                while self._known_place(symbol, rows) is None:
                    if joined and asking is not None and asking.done():
                        joined = False
                        rows, asking = self._ask_held()
                    going = {t for t in (asking, loading) if t and not t.done()}
                    if not going:
                        break
                    await asyncio.wait(going, return_when=asyncio.FIRST_COMPLETED)
        return self._known_place(symbol, rows)

    def _ask_held(self) -> tuple[list[KISOverseasPlace], asyncio.Task[None]]:
        """도는 보유의 물음의 받은 행과 태스크. 도는 것이 없으면 새로 묻는다."""
        if self._asking is None or self._asking[1].done():
            rows: list[KISOverseasPlace] = []
            with uncounted():
                task = asyncio.create_task(self._read_held(rows))
            task.add_done_callback(_log_held_failure)
            self._asking = rows, task
        return self._asking

    async def _read_held(self, rows: list[KISOverseasPlace]) -> None:
        """거래소마다 끝난 답과 끊긴 목록이 나른 행을 ``rows`` 에 더한다."""
        for code, _ in self._exchanges():
            try:
                with order_place():
                    found = await self._balance(code, cb_exempt_timeout=True)
            except IncompleteListError as exc:
                rows += map(KISOverseasPlace.from_row, exc.received)
                raise
            rows += map(KISOverseasPlace.from_row, found)

    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        stop_price: float | None = None,
    ) -> str:
        """지정가의 매수나 매도를 보내고 주문번호를 돌려준다.

        받지 않는 유형과 수량과 가격, ``prepare_order`` 가 거래소를 정해 두지 않은
        주문은 보내지 않고 ``BrokerError`` 다. 보내기 전의 실패도 그렇다.
        """
        self._ensure_connected()
        ensure_order_side(side)
        ensure_order_type(order_type, self.accepted_order_types(self.config))
        order = BUY if side == "buy" else SELL
        count, unit = _count_text(quantity), price_text(price)
        place = self._ready.get((symbol, side))
        if place is None:
            raise BrokerError(f"주문의 거래소를 정하지 못했습니다: {symbol!r}")
        data = {
            **self._account(),
            "OVRS_EXCG_CD": place.exchange,
            "PDNO": place.broker_symbol,
            "ORD_QTY": count,
            "OVRS_ORD_UNPR": unit,
            "SLL_TYPE": order.sell_type,
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "00",
        }
        call = _StopLimitCall(past_queries=order is SELL)
        with _unsent_as_refused(call, self._timeout_auth):
            body = await self._send_order(order, data, call)
        number = _placed_output(body)[0]
        today = self._today().strftime("%Y%m%d")
        sent = Terms(today, symbol, side, quantity)
        accepted = KISOrderOutput.from_body(body).order_time
        new = KnownOrder(today, place, quantity, sent, accepted)
        self._known_today()[order_number_key(number)] = new
        logger.info("주문 접수: %s %s %s주 %s → %s", side, symbol, count, unit, number)
        return number

    async def _send_order(
        self, order: OverseasOrder, data: dict[str, str], call: _StopLimitCall
    ) -> dict[str, Any]:
        """주문의 표의 행 하나를 보낸다."""
        return await self._request(
            "POST",
            f"{self.base_url}{order.path}",
            order.paper_tr_id if self.is_paper else order.live_tr_id,
            json_data=data,
            stop_limit=call,
        )

    def _note(self, row: KISOverseasOrderRow) -> None:
        """행의 사실을 적는다. 앞선 날짜나 낼 때 적은 값과 다른 행은 지나간다."""
        place = KISOverseasPlace(row.exchange, row.broker_symbol)
        new = KnownOrder(row.order_date, place, row.remaining_quantity)
        known, key = self._known_today(), order_number_key(row.order_id)
        old = known.get(order_number_key(row.order_id))
        if old is not None:
            other = old.sent is not None and same_terms(_terms(row), old.sent) is False
            if other or new.day < old.day:
                return
            if (
                old.sent is not None
                and not old.timed
                and row.order_date == old.sent.date
            ):
                answer = same_minute(old.time, row.order_time)
                logger.info(
                    "접수의 시각: 주문 %s 답 %r 행 %r — %s",
                    row.order_id,
                    old.time,
                    row.order_time,
                    "모름" if answer is None else "맞는다" if answer else "다르다",
                )
                known[key] = old = old._replace(timed=True)
            if self._of_another_time(row):
                return
            same = not row.exchange and row.broker_symbol == old.place.broker_symbol
            kept = old.place if same or old.sent is not None else place
            new = old._replace(day=new.day, left=new.left, place=kept)
        known[key] = new

    def _of_another_time(self, row: KISOverseasOrderRow) -> bool:
        """스위치가 켜졌고, 우리 주문으로 읽힐 행인데 접수의 시각이 다른지."""
        known = self._known_today().get(order_number_key(row.order_id))
        if not self.splits_by_time or known is None or known.sent is None:
            return False
        sent, terms = known.sent, _terms(row)
        if row.filled_quantity > 0 and row.quantity < (sent.quantity or 0):
            terms = replace(terms, quantity=sent.quantity)
        ours = row.order_date == sent.date and same_terms(terms, sent) is not False
        return ours and same_minute(known.time, row.order_time) is False

    def _known_today(self) -> dict[str, KnownOrder]:
        """주문번호마다의 사실. 계좌의 하루가 바뀌면 비운다."""
        if self._known_on != (today := self._today()):
            self._known, self._known_on = {}, today
        return self._known

    def _note_rows(self, rows: Iterable[dict[str, Any]]) -> None:
        """받은 주문의 행을 체결이 적은 것부터 적는다. 쓸 수 없는 행은 지나간다."""
        read: list[KISOverseasOrderRow] = []
        for raw in rows:
            with suppress(ValueError):
                read += _order_rows([raw])
        usable = [row for row in read if _row_flaw(row) is None]
        for row in sorted(usable, key=lambda row: row.filled_quantity):
            self._note(row)

    def _known_order(self, order_id: str) -> KnownOrder:
        """취소할 오늘의 주문. 기다리지 않는다. 모르거나 남은 수량이 없으면 오류다."""
        order = self._known_today().get(order_number_key(order_id))
        if order is not None and order.day < self._today().strftime("%Y%m%d"):
            order = None
        if order is not None and not order.place.exchange:
            row = self._listing.known(ante_symbol(order.place.broker_symbol))
            code = "" if row is None else row.exchange.order_code
            order = order._replace(place=order.place._replace(exchange=code))
        if order is None or not order.place.exchange:
            raise BrokerError(f"취소할 주문의 거래소를 모릅니다: {order_id}")
        if order.left == 0:
            raise OrderNotFoundError(f"남은 수량이 없습니다: {order_id}")
        return order

    async def cancel_order(
        self,
        order_id: str,
        *,
        stop_limit: StopLimitTerms | None = None,
        once: bool = False,
    ) -> bool:
        """취소를 보낸다. 증권사가 받으면 ``CancelUnconfirmedError`` 이고 참은 없다.

        그 오류가 응답의 주문번호를 나른다. 읽지 못했으면 빈 글이다. 주문의 거래소를
        모르면 보내지 않는다. ``once`` 면 한 번만 보내고 실패를 차단기에 적지 않는다.
        """
        self._ensure_connected()
        order = self._known_order(order_id)
        data = {
            **self._account(),
            "OVRS_EXCG_CD": order.place.exchange,
            "PDNO": order.place.broker_symbol,
            "ORGN_ODNO": order_id,
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": _count_text(order.left),
            "OVRS_ORD_UNPR": "0",
            "ORD_SVR_DVSN_CD": "0",
        }
        call = _StopLimitCall(lambda _: once, past_queries=True)
        with _told_as_error(self._timeout_order):
            body = await self._send_order(CANCEL, data, call)
        raise CancelUnconfirmedError(
            f"증권사가 취소를 받았다. 취소됐는지는 모른다: {order_id}",
            number=KISOrderOutput.from_body(body).order_id or "",
        )

    def refuses_cancel(self, error: Exception) -> bool:
        """신규 주문의 응답의 표의 거부나, 남은 수량이 없어 보내지 않은 것."""
        if isinstance(error, OrderNotFoundError):
            return True
        return _answered_refusal(error) and not _order_outcome_unknown(error)

    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        price: float | None = None,
        order_type: str = "limit",
    ) -> str | None:
        """정정을 거부한다."""
        raise ModifyNotAppliedError("해외 어댑터는 주문을 받지 않습니다: 정정")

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
        """미체결 가운데 앞의 0을 뗀 번호가 같은 것. 없으면 ``OrderNotFoundError``."""
        for row in await self._open_orders():
            if order_number_key(row.order_id) == order_number_key(order_id):
                filled = row.filled_quantity > 0
                return {
                    **_open_order(row),
                    "price": row.order_price or None,
                    "avg_fill_price": (row.price or None) if filled else None,
                }
        raise OrderNotFoundError(f"Order {order_id} not found")

    async def get_pending_orders(self) -> list[dict[str, Any]]:
        """미체결 주문. 모의투자는 계좌의 오늘 하루의 체결 내역에서 고른다."""
        return [_open_order(row) for row in await self._open_orders()]

    async def get_order_history(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """(주문번호, 현지 주문일)마다 한 행인 이력. 체결 수량은 누적이다.

        끝까지 받지 못했거나 맞지 않는 주문이 있으면 ``IncompleteListError`` 이고 맞는
        주문의 행만 싣는다. 기간의 기본은 계좌의 오늘에서 7일 전부터 오늘까지다.
        """
        first, last = default_order_history_range(self._today())
        start = from_date or first.strftime("%Y%m%d")
        end = to_date or last.strftime("%Y%m%d")
        try:
            rows = await self._fills(start, end, cb_exempt_timeout=True)
        except IncompleteListError as exc:
            kept, _ = await self._matched(
                HISTORY_MISMATCH, exc.received, (start, end), whole=False
            )
            exc.received = [_history_record(row) for row in kept]
            raise
        kept, mismatch = await self._matched(HISTORY_MISMATCH, rows, (start, end))
        found = [_history_record(row) for row in kept]
        if mismatch is not None:
            mismatch.received = found
            raise mismatch
        return found

    async def cancel_ends(self, since: str) -> list[dict[str, Any]] | None:
        """``since`` 부터 계좌의 오늘까지의 주문마다 다섯 칸과 날짜와 ``cancelled_by``.

        체결 내역을 한 번 읽는다. 실패를 차단기와 이어진 횟수에 적지 않고 다시 묻지
        않는다. 끝까지 받지 못했거나 맞지 않는 주문이 있으면 ``IncompleteListError`` 다.
        """
        today = self._today().strftime("%Y%m%d")
        with uncounted():
            rows = await self._fills(since, today, call=_StopLimitCall(lambda _: True))
            kept, mismatch = await self._matched(HISTORY_MISMATCH, rows, (since, today))
        if mismatch is not None:
            raise mismatch
        found = _order_rows(rows)
        return [
            {
                **_order(row),
                "timestamp": row.order_date,
                "cancelled_by": cancel_ended(row, found),
            }
            for row in kept
        ]

    async def _open_orders(self) -> list[KISOverseasOrderRow]:
        """접은 미체결의 행. 온전하지 않으면 받은 행을 비운 오류다."""
        period = None
        try:
            if self.is_paper:
                today = self._today().strftime("%Y%m%d")
                period = (today, today)
                rows = await self._fills(today, today, counted_as=OPEN_ORDERS_LIST)
            else:
                params = {
                    **self._account(),
                    "OVRS_EXCG_CD": US_WIDE_ORDER_CODE,
                    "SORT_SQN": "DS",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": "",
                }
                rows = await self._listed_orders(OPEN_ORDERS, params)
        except IncompleteListError as exc:
            exc.received = []
            raise
        kept, mismatch = await self._matched(OPEN_ORDERS_MISMATCH, rows, period)
        if mismatch is not None:
            raise mismatch
        return [row for row in kept if row.remaining_quantity > 0 and not row.cancels]

    async def _fills(
        self,
        start: str,
        end: str,
        *,
        cb_exempt_timeout: bool = False,
        counted_as: str = "",
        call: _StopLimitCall | None = None,
    ) -> list[dict[str, Any]]:
        """그 기간의 체결 내역의 원래 행. 모의투자는 종목과 거래소로 거를 수 없다."""
        params = {
            **self._account(),
            "PDNO": "" if self.is_paper else "%",
            "ORD_STRT_DT": start,
            "ORD_END_DT": end,
            "SLL_BUY_DVSN": "00",
            "CCLD_NCCS_DVSN": "00",
            "OVRS_EXCG_CD": "" if self.is_paper else US_WIDE_ORDER_CODE,
            "SORT_SQN": "" if self.is_paper else "DS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "CTX_AREA_NK200": "",
            "CTX_AREA_FK200": "",
        }
        return await self._listed_orders(
            FILLS,
            params,
            cb_exempt_timeout=cb_exempt_timeout,
            counted_as=counted_as,
            call=call,
        )

    async def _listed_orders(
        self, query: OverseasQuery, params: dict[str, str], **options: Any
    ) -> list[dict[str, Any]]:
        """주문의 목록의 원래 행. 끊긴 목록이 나른 행까지 거래소를 적어 둔다."""
        try:
            rows = await self._get_all(query, params, "output", **options)
        except IncompleteListError as exc:
            self._note_rows(exc.received)
            raise
        self._note_rows(rows)
        return rows

    async def _matched(
        self,
        query: str,
        rows: list[dict[str, Any]],
        period: tuple[str, str] | None,
        *,
        whole: bool = True,
    ) -> tuple[list[KISOverseasOrderRow], IncompleteListError | None]:
        """맞는 주문의 접은 행과, 맞지 않는 주문이 있을 때의 오류. 셈도 여기서 한다."""
        found = _order_rows(rows)
        if period is not None:
            start, end = period
            outside = sum(not start <= row.order_date <= end for row in found)
            if outside:
                logger.warning(
                    "물은 기간(%s~%s) 밖의 날짜의 주문의 행: %d건", start, end, outside
                )
        sound = [row for row in found if _row_flaw(row) is None]
        apart = {(r.order_id, r.order_date) for r in sound if self._of_another_time(r)}
        kept, dropped = _sorted_out(found, apart)
        if dropped:
            error = IncompleteListError(
                _dropped_text(dropped), query=query, received=[]
            )
            error.dropped = frozenset(order_number_key(number) for number, _ in dropped)
            if not whole:
                logger.warning("끝까지 받지 못한 목록에서도 %s", error)
            await self._unfinished_lists.unfinished(error)
            return kept, error
        if whole:
            await self._unfinished_lists.finished(query)
        return kept, None

    def _today(self) -> date:
        """계좌의 하루의 오늘."""
        return local_date(clock.now(UTC), self._day_zone)

    async def _holdings(self) -> dict[str, KISOverseasHolding]:
        """Ante의 표기마다의 보유. 끝까지 못 받으면 오류가 합친 보유를 나른다."""
        rows: list[tuple[frozenset[str], object]] = []
        try:
            for code, answered in self._exchanges():
                found = await self._balance(code)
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

    async def _balance(
        self, code: str, *, cb_exempt_timeout: bool = False
    ) -> list[dict[str, Any]]:
        """거래소 하나의 보유의 원래 행."""
        params = {
            **self._account(),
            "OVRS_EXCG_CD": code,
            "TR_CRCY_CD": "USD",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        return await self._get_all(
            BALANCE, params, "output1", cb_exempt_timeout=cb_exempt_timeout
        )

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
        self,
        query: OverseasQuery,
        params: dict[str, str],
        row_key: str,
        *,
        cb_exempt_timeout: bool = False,
        counted_as: str = "",
        call: _StopLimitCall | None = None,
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
            cb_exempt_timeout=cb_exempt_timeout,
            cursor_suffix="200",
            object_row=True,
            counted_as=counted_as,
            call=call,
        )

    async def _fetch(self, url: str) -> bytes:
        """종목 마스터의 파일 하나를 이 연결의 세션으로 받는다."""
        self._ensure_connected()
        return await download(self._session, url)

    def _ensure_connected(self) -> None:
        """연결 전이거나 끊은 뒤면 ``BrokerError``."""
        if not self.is_connected:
            raise BrokerError("해외 어댑터가 증권사에 연결되지 않았습니다")


def _count_text(quantity: float) -> str:
    """주문 수량의 글. 유한한 양의 정수가 아니면 자르지 않고 ``BrokerError`` 다."""
    if not is_valid_price(quantity) or quantity % 1 != 0:
        raise BrokerError(f"주문 수량은 양의 정수여야 합니다: {quantity!r}")
    return str(int(quantity))


def price_text(price: float | None) -> str:
    """요청에 싣는 단가의 글. 지수 표기 없이 소수 여덟째 자리까지다.

    유한한 양수가 아니거나 그 자리에서 0이 되는 단가는 ``BrokerError`` 다.
    """
    text = f"{price:.8f}".rstrip("0").rstrip(".") if is_valid_price(price) else "0"
    if text == "0":
        raise BrokerError(f"요청에 실을 수 없는 단가입니다: {price!r}")
    return text


def _order_rows(rows: list[dict[str, Any]]) -> list[KISOverseasOrderRow]:
    """빈 틀을 뺀 주문의 행. 접기 전이다."""
    read = [KISOverseasOrderRow.from_row(row) for row in rows]
    return [row for row in read if row is not None]


def _row_flaw(row: KISOverseasOrderRow) -> str | None:
    """행 하나가 맞지 않는 까닭(맞으면 없다)."""
    if not row.is_countable:
        return "음수이거나 유한하지 않은 수가 있다"
    if row.filled_quantity > row.quantity:
        return "체결이 주문보다 많다"
    if row.side_code not in ("01", "02"):
        return "방향을 모른다"
    if not row.broker_symbol:
        return "종목이 비었다"
    if row.exchange and row.exchange not in US_ORDER_CODES:
        return "거래소가 미국이 아니다"
    if not row.dollars:
        return "통화가 달러가 아니다"
    return None


def _terms(row: KISOverseasOrderRow) -> Terms:
    """행의 종목과 방향과 주문 수량."""
    side = "buy" if row.side_code == "02" else "sell"
    return Terms(None, ante_symbol(row.broker_symbol), side, row.quantity)


def same_minute(one: str, other: str) -> bool | None:
    """두 주문시각의 분과 초가 60초 안인지. 여섯 자리가 아닌 것이 있으면 모름이다."""
    if not all(re.fullmatch("[0-9]{6}", text) for text in (one, other)):
        return None
    first, second = (int(text[2:4]) * 60 + int(text[4:]) for text in (one, other))
    return min((first - second) % 3600, (second - first) % 3600) <= 60


def _folded(
    rows: list[KISOverseasOrderRow],
) -> tuple[KISOverseasOrderRow, str | None]:
    """번호와 날짜가 같은 행들을 접은 하나와, 맞지 않는 까닭(맞으면 없다)."""
    last = rows[-1]
    flaws = [flaw for flaw in map(_row_flaw, rows) if flaw is not None]
    if flaws or len(rows) == 1:
        return last, flaws[0] if flaws else None
    terms = {(r.quantity, r.broker_symbol, r.side_code, r.order_time) for r in rows}
    if len(terms) != 1:
        return last, "행끼리 수량이나 종목이나 방향이나 주문시각이 다르다"
    most = max(row.filled_quantity for row in rows)
    if most == 0:
        return last, None
    if not all(row.adds_up for row in rows):
        return last, "체결과 미체결의 합이 주문과 다르다"
    return [row for row in rows if row.filled_quantity == most][-1], None


def _sorted_out(
    rows: list[KISOverseasOrderRow], apart: Collection[tuple[str, str]] = ()
) -> tuple[list[KISOverseasOrderRow], dict[tuple[str, str], str]]:
    """맞는 주문의 접은 행과, 뺀 (주문번호, 날짜)마다의 까닭. ``apart`` 도 뺀다."""
    lots: dict[tuple[str, str], list[KISOverseasOrderRow]] = {}
    for row in rows:
        lots.setdefault((row.order_id, row.order_date), []).append(row)
    folded = {key: _folded(lot) for key, lot in lots.items()}
    late = "접수의 시각이 다르다"
    folded = {
        key: (row, flaw or (late if key in apart else None))
        for key, (row, flaw) in folded.items()
    }
    numbers = {number for (number, _), (_, flaw) in folded.items() if flaw}
    kept = [row for (number, _), (row, _) in folded.items() if number not in numbers]
    dropped = {
        key: flaw or "같은 번호"
        for key, (_, flaw) in folded.items()
        if key[0] in numbers
    }
    return kept, dropped


def _dropped_text(dropped: dict[tuple[str, str], str]) -> str:
    """뺀 주문의 수와 까닭과, 적을 수 있는 주문번호와 날짜 앞의 셋."""
    causes = ", ".join(f"{why} {n}건" for why, n in Counter(dropped.values()).items())
    shown = [
        f"{number} {day}({why})"
        for (number, day), why in dropped.items()
        if _SHOWABLE_NUMBER.fullmatch(number)
    ][:SHOWN_ORDERS]
    orders = f". 주문: {', '.join(shown)}" if shown else ""
    return f"맞지 않는 주문 {len(dropped)}건을 뺐다 — {causes}{orders}"


def _order(row: KISOverseasOrderRow) -> dict[str, Any]:
    """이력과 미체결이 함께 쓰는 다섯 칸."""
    return {
        "order_id": row.order_id,
        "symbol": ante_symbol(row.broker_symbol),
        "side": "buy" if row.side_code == "02" else "sell",
        "quantity": row.quantity,
        "filled_quantity": row.filled_quantity,
    }


def _open_order(row: KISOverseasOrderRow) -> dict[str, Any]:
    """미체결 하나의 반환 dict."""
    return {
        **_order(row),
        "remaining_quantity": row.remaining_quantity,
        "status": "partial_filled" if row.filled_quantity > 0 else "pending",
    }


def _history_record(row: KISOverseasOrderRow) -> dict[str, Any]:
    """이력의 한 행의 반환 dict."""
    return {
        **_order(row),
        "price": row.price,
        "status": "filled" if row.filled_quantity > 0 else "pending",
        "timestamp": row.order_date,
        "original_order_id": row.original_order_id,
        "unread": ("price",) if row.filled_quantity > 0 >= row.price else (),
        "order_price": row.order_price or None,
    }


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


def _log_held_failure(task: asyncio.Task[None]) -> None:
    """실패한 보유의 물음을 거둬 경고로 남긴다."""
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning("매도의 거래소를 찾는 보유의 조회 실패: %r", error)
