"""한국투자증권 해외(미국) 주식 어댑터. 현재가와 종목 목록만 답한다."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ante.broker.exceptions import BrokerError
from ante.broker.kis import KISBaseAdapter
from ante.broker.kis_overseas_listing import OverseasListing, download
from ante.broker.kis_response import KISOverseasPrice
from ante.broker.models import CommissionInfo, StopLimitTerms

if TYPE_CHECKING:
    from ante.eventbus.bus import EventBus

US = "US"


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

    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회. 목록이 답하지 않는 종목은 증권사에 묻지 않는다."""
        self._ensure_connected()
        row = await self._listing.find(symbol)
        exchange = row.exchange.quote_code
        params = {"AUTH": "", "EXCD": exchange, "SYMB": row.broker_symbol}
        body = await self._get(PRICE, params)
        return KISOverseasPrice.from_body(body, f"{exchange}{row.broker_symbol}").price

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
        self, order_id: str, *, stop_limit: StopLimitTerms | None = None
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


def _refused(what: str) -> BrokerError:
    """주문의 거부. 받는 주문 유형이 없는 동안의 답이다."""
    return BrokerError(f"해외 어댑터는 주문을 받지 않습니다: {what}")


def _missing(what: str) -> BrokerError:
    """아직 만들지 않은 조회의 오류."""
    return BrokerError(f"해외 어댑터에 아직 없는 조회입니다: {what}")
