"""가짜 세션을 끼운 해외 어댑터를 만드는 하나뿐인 자리 (#3932, #3937)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.kis_overseas_listing import US_EXCHANGES
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit.kis_overseas_wire import Answer, FakeWire, Reply

LIVE = "https://openapi.koreainvestment.com:9443"
PAPER = "https://openapivts.koreainvestment.com:29443"
PRICE_PATH = "/uapi/overseas-price/v1/quotations/price"
DAILY_PATH = "/uapi/overseas-price/v1/quotations/dailyprice"
MINUTES_PATH = "/uapi/overseas-price/v1/quotations/inquire-time-itemchartprice"
BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
BUYABLE_PATH = "/uapi/overseas-stock/v1/trading/inquire-psamount"
FILLS_PATH = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
OPEN_ORDERS_PATH = "/uapi/overseas-stock/v1/trading/inquire-nccs"
ORDER_PATH = "/uapi/overseas-stock/v1/trading/order"
CANCEL_PATH = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
CONFIG: dict[str, Any] = {
    "app_key": "fake-key",
    "app_secret": "fake-secret",
    "account_no": "1234567801",
    "buy_commission_rate": 0.001,
    "sell_commission_rate": 0.002,
    "day_zone": ZoneInfo("America/New_York"),
}


def overseas(
    replies: Mapping[str, Answer] | None = None,
    *,
    is_paper: bool = False,
    connected: bool = True,
    **config: Any,
) -> tuple[KISOverseasAdapter, FakeWire]:
    """가짜 세션과 살아 있는 토큰을 끼운 해외 어댑터. 재시도와 해석은 실제다."""
    made = KISOverseasAdapter({**CONFIG, "is_paper": is_paper, **config})
    wire = FakeWire(replies or {})
    if connected:
        made._session = wire
        made.is_connected = True
        made.access_token = "fake-token"
        made.token_expires_at = clock.now(UTC) + timedelta(hours=24)
    return made, wire


def master_replies(files: Mapping[str, bytes]) -> dict[str, Answer]:
    """세 마스터 파일의 주소마다의 답."""
    return {
        item.master_url: Reply(chunks=(files[item.quote_code],))
        for item in US_EXCHANGES
    }


@contextmanager
def quick_window() -> Iterator[ManualClock]:
    """요청 창의 기다림을 실제로 기다리지 않고 시계만 옮긴다."""
    manual = ManualClock(datetime(2026, 12, 24, 15, 0, tzinfo=UTC))
    real = asyncio.sleep

    async def sleep(seconds: float) -> None:
        if seconds > 0:
            manual.advance(seconds)
        await real(0)

    with clock.use_clock(manual), patch.object(asyncio, "sleep", sleep):
        yield manual
