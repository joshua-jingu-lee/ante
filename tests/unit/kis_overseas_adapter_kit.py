"""가짜 세션을 끼운 해외 어댑터를 만드는 하나뿐인 자리 (#3932)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, timedelta
from typing import Any

from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.kis_overseas_listing import US_EXCHANGES
from ante.core import clock
from tests.unit.kis_overseas_wire import FakeWire, Reply

LIVE = "https://openapi.koreainvestment.com:9443"
PAPER = "https://openapivts.koreainvestment.com:29443"
PRICE_PATH = "/uapi/overseas-price/v1/quotations/price"
CONFIG: dict[str, Any] = {
    "app_key": "fake-key",
    "app_secret": "fake-secret",
    "account_no": "1234567801",
    "buy_commission_rate": 0.001,
    "sell_commission_rate": 0.002,
}


def overseas(
    replies: Mapping[str, Reply] | None = None,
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


def master_replies(files: Mapping[str, bytes]) -> dict[str, Reply]:
    """세 마스터 파일의 주소마다의 답."""
    return {
        item.master_url: Reply(chunks=(files[item.quote_code],))
        for item in US_EXCHANGES
    }
