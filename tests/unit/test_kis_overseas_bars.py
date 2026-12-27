"""해외 어댑터의 봉 (#3937).

증권사와 마스터 파일의 서버는 가짜 세션(``kis_overseas_wire``)이다. 기대는 글자로
적는다.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from ante.broker.kis import KISDomesticAdapter
from ante.broker.registry import BROKER_REGISTRY
from ante.eventbus.bus import EventBus
from ante.gateway.gateway import APIGateway
from tests.unit.kis_overseas_adapter_kit import CONFIG, overseas
from tests.unit.kis_overseas_wire import FakeWire


def _gateway(broker: Any) -> APIGateway:
    """증권사 하나를 답하는 계좌 서비스에 붙은 실제 게이트웨이."""

    async def get_broker(account_id: str) -> Any:
        return broker

    service: Any = SimpleNamespace(get_broker=get_broker, get_sync=lambda _: None)
    return APIGateway(account_service=service, eventbus=EventBus())


# ── 국내가 그대로다 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["kis-domestic", "test", "mock"])
async def test_the_other_adapters_have_no_bars(name: str) -> None:
    """등록된 어댑터의 봉은 요청 없이 빈 목록이다."""
    broker = BROKER_REGISTRY[name](dict(CONFIG))
    wire = FakeWire({})
    if isinstance(broker, KISDomesticAdapter):
        broker._session = wire
    assert not hasattr(broker, "get_ohlcv")
    asked = {"exchange": "KRX", "account_id": "acc"}
    assert await _gateway(broker).get_ohlcv("005930", "1d", 100, **asked) == []
    assert wire.calls == []


def test_the_registry_is_these_three() -> None:
    assert set(BROKER_REGISTRY) == {"kis-domestic", "test", "mock"}


async def test_the_overseas_adapter_has_no_bars_yet() -> None:
    adapter, wire = overseas()
    asked = {"exchange": "US", "account_id": "acc"}
    assert await _gateway(adapter).get_ohlcv("AAPL", "1d", 100, **asked) == []
    assert wire.calls == []
