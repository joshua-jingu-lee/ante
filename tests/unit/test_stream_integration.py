"""StreamIntegration 단위 테스트."""

from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ante.core import clock
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    BotStartedEvent,
    BotStoppedEvent,
    OrderFilledEvent,
    StreamConnectedEvent,
    StreamDisconnectedEvent,
)
from ante.gateway.cache import ResponseCache
from ante.gateway.stop_order import StopOrderManager
from ante.gateway.stream_integration import StreamIntegration
from tests.conftest import ManualClock

# ── Fixtures ──────────────────────────────────────


class FakeStreamClient:
    """테스트용 KISStreamClient 대체."""

    def __init__(self) -> None:
        self._connected = False
        self._subscribed: set[str] = set()
        self._price_callbacks: list = []
        self._execution_callbacks: list = []

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def subscribed_symbols(self) -> set[str]:
        return set(self._subscribed)

    def on_price(self, callback: Any) -> None:
        self._price_callbacks.append(callback)

    def on_execution(self, callback: Any) -> None:
        self._execution_callbacks.append(callback)

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False
        self._subscribed.clear()

    async def subscribe(self, symbol: str) -> bool:
        self._subscribed.add(symbol)
        return True

    async def unsubscribe(self, symbol: str) -> None:
        self._subscribed.discard(symbol)

    subscribe_execution_calls = 0

    async def subscribe_execution(self) -> None:
        self.subscribe_execution_calls += 1

    async def fire_price(self, symbol: str, price: float) -> None:
        """테스트에서 시세 콜백 수동 호출."""
        for cb in self._price_callbacks:
            await cb(symbol, price)


@pytest.fixture
def eventbus() -> EventBus:
    return EventBus()


@pytest.fixture
def cache() -> ResponseCache:
    return ResponseCache()


@pytest.fixture
def stop_order_manager(eventbus: EventBus) -> StopOrderManager:
    mgr = StopOrderManager(eventbus=eventbus)
    mgr.start()
    return mgr


@pytest.fixture
def stream_client() -> FakeStreamClient:
    return FakeStreamClient()


@pytest.fixture
def gateway_mock() -> MagicMock:
    gw = MagicMock()
    gw.get_current_price = AsyncMock(return_value=50000.0)
    return gw


@pytest.fixture
async def confirmed_session(
    stop_order_manager: StopOrderManager,
) -> AsyncIterator[None]:
    """평일 장중의 고정 시각에 두고 실 틱 한 번으로 오늘을 확인한다(폴링의 대상)."""
    with clock.use_clock(ManualClock(datetime(2026, 11, 27, 1, 0, tzinfo=UTC))):
        await stop_order_manager.on_price_update(
            "000660", 1.0, account_id="acc-tick", is_exchange_tick=True
        )
        yield


class FakeFillApplier:
    """테스트용 FillApplier 대체 — apply_stream_increment 호출을 기록 (#1946).

    #1946 이후 ``_on_execution`` 은 직접 OrderFilledEvent 를 발행하지 않고
    FillApplier 로 라우팅한다. 스트림 fast-path 가 올바른 account_id /
    broker_order_id(=odno) / 증분으로 라우팅하는지 본 fake 로 검증한다.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def apply_stream_increment(self, **kwargs) -> float:
        self.calls.append(kwargs)
        return float(kwargs.get("increment", 0.0))


@pytest.fixture
def fill_applier() -> FakeFillApplier:
    return FakeFillApplier()


@pytest.fixture
def integration(
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    gateway_mock: MagicMock,
    fill_applier: FakeFillApplier,
) -> StreamIntegration:
    return StreamIntegration(
        stream_client=stream_client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        stop_order_manager=stop_order_manager,
        gateway=gateway_mock,
        fill_applier=fill_applier,  # type: ignore[arg-type]
        fallback_poll_interval=0.1,
        sync_interval=0.1,
    )


# ── 시세 콜백 테스트 ──────────────────────────────


@pytest.mark.asyncio
async def test_price_callback_updates_cache(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    cache: ResponseCache,
) -> None:
    """시세 수신 시 ResponseCache에 가격이 적재된다."""
    await integration.start()
    try:
        await stream_client.fire_price("005930", 72000.0)

        cached = cache.get("acc-001:price:005930")
        assert cached == 72000.0
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_price_callback_calls_stop_order_manager(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    stop_order_manager: StopOrderManager,
    eventbus: EventBus,
) -> None:
    """시세 수신 시 StopOrderManager.on_price_update가 호출된다.

    SPLIT-3 (#1242): StreamIntegration 의 account_id 와 StopOrder 의
    account_id 가 일치할 때만 trigger 된다.
    """
    await integration.start()
    try:
        # 스탑 주문 등록 — integration._account_id="acc-001" 와 동일하게 설정
        await stop_order_manager.register(
            order_id="ord-1",
            bot_id="bot-1",
            strategy_id="stg-1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            order_type="stop",
            stop_price=72000.0,
            account_id="acc-001",
        )

        # 세션 시간을 항상 True로 패치 (테스트 시간에 무관하게 동작)
        with patch.object(StopOrderManager, "_is_in_session", return_value=True):
            # 시세 수신 — 트리거 조건 미충족
            await stream_client.fire_price("005930", 71000.0)
            assert len(stop_order_manager.active_orders) == 1

            # 시세 수신 — 트리거 조건 충족
            await stream_client.fire_price("005930", 72000.0)
            assert len(stop_order_manager.active_orders) == 0
    finally:
        await integration.stop()


# ── 체결 콜백 테스트 ──────────────────────────────


@pytest.mark.asyncio
async def test_execution_callback_invalidates_cache(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    cache: ResponseCache,
) -> None:
    """체결 통보 시 balance, positions, 해당 종목 시세 캐시가 무효화된다."""
    await integration.start()
    try:
        # 캐시 사전 적재 (account_id 기반 네임스페이스)
        cache.set("acc-001:balance", {"total": 1000000}, ttl=30)
        cache.set("acc-001:positions", [{"symbol": "005930"}], ttl=30)
        cache.set("acc-001:price:005930", 70000.0, ttl=5)

        execution = {
            "symbol": "005930",
            "order_id": "ord-1",
            "side": "buy",
            "quantity": 10.0,
            "price": 70000.0,
        }
        await integration._on_execution(execution)

        assert cache.get("acc-001:balance") is None
        assert cache.get("acc-001:positions") is None
        assert cache.get("acc-001:price:005930") is None
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_execution_callback_routes_to_fill_applier(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    fill_applier: FakeFillApplier,
) -> None:
    """#1946: 체결 통보는 직접 OrderFilledEvent 발행 대신 FillApplier 로 라우팅된다.

    스트림 payload 의 ``order_id`` 는 broker 주문번호(odno), ``quantity`` 는
    per-execution 증분으로 ``apply_stream_increment`` 에 전달된다. (실제
    OrderFilledEvent 발행은 FillApplier 가 commit 이후 단일 멱등 경로로 수행.)
    """
    await integration.start()
    try:
        execution = {
            "symbol": "005930",
            "order_id": "ord-1",
            "side": "buy",
            "quantity": 10.0,
            "price": 70000.0,
        }
        await integration._on_execution(execution)

        assert len(fill_applier.calls) == 1
        call = fill_applier.calls[0]
        assert call["account_id"] == "acc-001"
        assert call["broker_order_id"] == "ord-1"
        assert call["increment"] == 10.0
        assert call["avg_price"] == 70000.0
        assert call["submitted_date"]  # KST 영업일.
    finally:
        await integration.stop()


# ── 체결 통보 끄기 (#2804) ──────────────────────────


@pytest.mark.asyncio
async def test_start_does_not_register_or_subscribe_execution(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
) -> None:
    """#2804: start()는 체결 통보 처리기를 등록하지 않고 구독도 보내지 않는다."""
    await integration.start()
    try:
        assert stream_client._execution_callbacks == []
        assert stream_client.subscribe_execution_calls == 0
        assert len(stream_client._price_callbacks) == 1
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_execution_messages_reach_no_handler_after_start(
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    gateway_mock: MagicMock,
    fill_applier: FakeFillApplier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2804: KIS가 H0STCNI0를 보내도 FillApplier와 캐시 무효화에 닿지 않는다."""
    from ante.broker.kis_stream import KISStreamClient

    client = KISStreamClient(
        websocket_url="ws://example.invalid:31000",
        app_key="ak",
        app_secret="as",
        approval_key="k",
        account_id="acc-001",
    )
    monkeypatch.setattr(client, "connect", AsyncMock())
    integration = StreamIntegration(
        stream_client=client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        stop_order_manager=stop_order_manager,
        gateway=gateway_mock,
        fill_applier=fill_applier,  # type: ignore[arg-type]
        sync_interval=60.0,
    )
    await integration.start()
    try:
        cache.set("acc-001:balance", {"total": 1000000}, ttl=30)
        cache.set("acc-001:price:005930", 70000.0, ttl=5)
        fields = "005930^0000012345^0^0^02^10^70000^0^0^0^0"
        await client._handle_message(f"0|H0STCNI0|001|{fields}")
        await client._handle_message(
            '{"header": {"tr_id": "H0STCNI0"}, "body": {"output": '
            '{"pdno": "005930", "odno": "0000012345", "sll_buy_dvsn_cd": "02", '
            '"ccld_qty": "10", "ccld_pric": "70000"}}}'
        )

        assert fill_applier.calls == []
        assert cache.get("acc-001:balance") == {"total": 1000000}
        assert cache.get("acc-001:price:005930") == 70000.0
    finally:
        await integration.stop()


# ── 스트림 연결/해제 + 폴백 테스트 ──────────────────


@pytest.mark.asyncio
async def test_fallback_starts_on_stream_disconnect(
    integration: StreamIntegration,
    eventbus: EventBus,
) -> None:
    """스트림 연결 해제 시 REST 폴링 폴백이 시작된다."""
    await integration.start()
    try:
        assert not integration.is_fallback_active

        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-001", broker="kis", reason="test")
        )
        # 이벤트 처리 후 폴백 태스크 생성 대기
        await asyncio.sleep(0.05)

        assert integration.is_fallback_active
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_fallback_stops_on_stream_reconnect(
    integration: StreamIntegration,
    eventbus: EventBus,
) -> None:
    """스트림 재연결 시 REST 폴링 폴백이 중지된다."""
    await integration.start()
    try:
        # 먼저 폴백 시작
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-001", broker="kis", reason="test")
        )
        await asyncio.sleep(0.05)
        assert integration.is_fallback_active

        # 재연결 시 폴백 중지
        await eventbus.publish(
            StreamConnectedEvent(account_id="acc-001", broker="kis", url="ws://test")
        )
        await asyncio.sleep(0.05)

        assert not integration.is_fallback_active
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_fallback_polls_prices(
    confirmed_session: None,
    integration: StreamIntegration,
    eventbus: EventBus,
    gateway_mock: MagicMock,
    cache: ResponseCache,
    stop_order_manager: StopOrderManager,
) -> None:
    """REST 폴링 폴백 시 모니터링 종목의 시세를 REST로 조회한다."""
    # 스탑 주문 등록 (모니터링 종목 생성)
    # SPLIT-3 (#1242): integration._account_id="acc-001" 와 동일하게 설정해야
    # cross-account isolation 게이트 통과.
    await stop_order_manager.register(
        order_id="ord-1",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol="005930",
        side="sell",
        quantity=10.0,
        order_type="stop",
        stop_price=60000.0,
        account_id="acc-001",
    )

    await integration.start()
    try:
        # 스트림 해제 → 폴백 시작
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-001", broker="kis", reason="test")
        )
        await asyncio.sleep(0.3)

        # REST API가 호출되었는지 확인
        gateway_mock.get_current_price.assert_called()
        call_args = [
            call.args[0] for call in gateway_mock.get_current_price.call_args_list
        ]
        assert "005930" in call_args

        # 캐시에 가격 적재 확인 (account_id 기반 네임스페이스)
        cached = cache.get("acc-001:price:005930")
        assert cached == 50000.0
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_fallback_poll_passes_is_exchange_tick_false(
    confirmed_session: None,
    integration: StreamIntegration,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """#2405 (attempt5 P2): fallback poll 은 ``is_exchange_tick=False`` 로 전달한다.

    KIS ``inquire-price`` 가 휴장일에도 직전 종가를 성공 반환하므로 fallback
    가격은 거래일을 보증하지 못한다 — 거래일 멤버십 마킹을 유발하지 않도록
    출처를 ``is_exchange_tick=False`` 로 명시 전달하는지 kwarg 로 검증한다.
    """
    await stop_order_manager.register(
        order_id="ord-1",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol="005930",
        side="sell",
        quantity=10.0,
        order_type="stop",
        stop_price=60000.0,
        account_id="acc-001",
    )

    spy = AsyncMock()
    with patch.object(stop_order_manager, "on_price_update", spy):
        await integration.start()
        try:
            await eventbus.publish(
                StreamDisconnectedEvent(
                    account_id="acc-001", broker="kis", reason="test"
                )
            )
            await asyncio.sleep(0.3)
        finally:
            await integration.stop()

    assert spy.await_count >= 1
    # 모든 fallback poll 호출이 is_exchange_tick=False 로 전달돼야 한다.
    for call in spy.await_args_list:
        assert call.kwargs.get("is_exchange_tick") is False
        assert call.kwargs.get("account_id") == "acc-001"


@pytest.mark.asyncio
async def test_real_ws_tick_passes_is_exchange_tick_true(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """#2405 (attempt5 P2): 실 WS 틱은 ``is_exchange_tick=True`` 로 전달한다.

    ``_on_price`` (실 WebSocket 콜백) 경로가 ``on_price_update`` 를
    ``is_exchange_tick=True`` (거래일 멤버십 마킹 유발)로 호출하는지 검증한다.
    """
    spy = AsyncMock()
    with patch.object(stop_order_manager, "on_price_update", spy):
        await integration.start()
        try:
            await stream_client.fire_price("005930", 71000.0)
        finally:
            await integration.stop()

    assert spy.await_count == 1
    call = spy.await_args
    assert call is not None
    assert call.kwargs.get("is_exchange_tick") is True
    assert call.kwargs.get("account_id") == "acc-001"


# ── 종목 구독 동기화 테스트 ──────────────────────────


@pytest.mark.asyncio
async def test_subscription_sync_adds_stop_order_symbols(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    stop_order_manager: StopOrderManager,
    eventbus: EventBus,
) -> None:
    """StopOrderManager 종목이 스트림에 구독된다.

    SPLIT-3 (#1242): integration._account_id="acc-001" 와 동일한 account_id
    의 stop order 만 모니터링 대상에 포함된다.
    """
    await stop_order_manager.register(
        order_id="ord-1",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol="035720",
        side="buy",
        quantity=5.0,
        order_type="stop",
        stop_price=100000.0,
        account_id="acc-001",
    )

    await integration.start()
    try:
        # 동기화 주기 대기
        await asyncio.sleep(0.2)

        assert "035720" in stream_client.subscribed_symbols
    finally:
        await integration.stop()


async def _register_stop(
    stop_order_manager: StopOrderManager,
    order_id: str,
    symbol: str,
    account_id: str = "acc-001",
) -> str:
    return await stop_order_manager.register(
        order_id=order_id,
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol=symbol,
        side="sell",
        quantity=5.0,
        order_type="stop",
        stop_price=90000.0,
        account_id=account_id,
    )


@pytest.mark.asyncio
async def test_subscription_sync_on_bot_event(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """봇 시작 이벤트 시 활성 스탑 주문 종목의 구독이 즉시 동기화된다."""
    await _register_stop(stop_order_manager, "ord-1", "005930")
    await _register_stop(stop_order_manager, "ord-2", "035720")
    await integration.start()
    try:
        await eventbus.publish(BotStartedEvent(bot_id="bot-1", account_id="acc-001"))

        assert stream_client.subscribed_symbols == {"005930", "035720"}
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_subscription_sync_removes_symbols(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """스탑 주문이 취소된 뒤 봇 종료 이벤트가 오면 그 종목의 구독이 풀린다."""
    stop_id = await _register_stop(stop_order_manager, "ord-1", "005930")
    await integration.start()
    try:
        await eventbus.publish(BotStartedEvent(bot_id="bot-1", account_id="acc-001"))
        assert stream_client.subscribed_symbols == {"005930"}

        assert stop_order_manager.cancel(stop_id) is True
        await eventbus.publish(BotStoppedEvent(bot_id="bot-1", account_id="acc-001"))

        assert stream_client.subscribed_symbols == set()
    finally:
        await integration.stop()


# ── 시작/종료 라이프사이클 테스트 ──────────────────────


@pytest.mark.asyncio
async def test_start_connects_stream(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
) -> None:
    """start 시 스트림 클라이언트가 연결된다."""
    assert not stream_client.is_connected

    await integration.start()
    try:
        assert stream_client.is_connected
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_stop_disconnects_stream(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
) -> None:
    """stop 시 스트림 클라이언트가 해제된다."""
    await integration.start()
    assert stream_client.is_connected

    await integration.stop()
    assert not stream_client.is_connected


@pytest.mark.asyncio
async def test_double_start_is_idempotent(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
) -> None:
    """중복 start 호출은 무해하다."""
    await integration.start()
    try:
        await integration.start()  # 두 번째 호출 — 에러 없이 무시
        assert stream_client.is_connected
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_stop_without_start_is_safe(
    integration: StreamIntegration,
) -> None:
    """start 없이 stop 호출은 안전하다."""
    await integration.stop()  # 에러 없이 완료


@pytest.mark.asyncio
async def test_fallback_not_started_without_gateway(
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
) -> None:
    """APIGateway 없이 생성된 경우 폴백이 시작되지 않는다."""
    integration = StreamIntegration(
        stream_client=stream_client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        gateway=None,
    )
    await integration.start()
    try:
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-001", broker="kis", reason="test")
        )
        await asyncio.sleep(0.05)

        assert not integration.is_fallback_active
    finally:
        await integration.stop()


# ── account_id 보강 / strict OrderFilledEvent 회귀 (#1240 review) ──


@pytest.mark.asyncio
async def test_construction_without_account_id_raises(
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
) -> None:
    """SPLIT-3 (#1242): StreamIntegration 은 account_id 가 required 이며,
    빈 문자열로 생성하려 하면 InvalidAccountIdError 가 raise 된다.

    SPLIT-1 의 ``test_execution_without_account_id_skips_event`` 는 lifecycle
    account_id 가 없는 상태로 인스턴스를 만들 수 있다는 가정에 의존했으나,
    SPLIT-3 에서 ctor 가 require_account_id 로 fallback 을 차단했다. broker
    payload 만 없을 때 lifecycle account_id 로 fallback 하는 흐름은
    ``test_execution_uses_lifecycle_account_id_when_payload_missing`` 가 검증
    한다.
    """
    from ante.account.errors import InvalidAccountIdError

    with pytest.raises(InvalidAccountIdError):
        StreamIntegration(
            stream_client=stream_client,
            cache=cache,
            eventbus=eventbus,
            account_id="",
        )


@pytest.mark.asyncio
async def test_execution_uses_lifecycle_account_id_when_payload_missing(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    fill_applier: FakeFillApplier,
) -> None:
    """broker payload에 account_id가 없으면 lifecycle account_id로 fallback
    하여 FillApplier 라우팅 account_id 가 lifecycle 값이 된다 (#1946)."""
    await integration.start()
    try:
        # broker payload에 account_id 없음 → integration._account_id="acc-001" 사용
        await integration._on_execution(
            {
                "symbol": "005930",
                "order_id": "ord-1",
                "side": "buy",
                "quantity": 10.0,
                "price": 70000.0,
            }
        )

        assert len(fill_applier.calls) == 1
        assert fill_applier.calls[0]["account_id"] == "acc-001"
        assert fill_applier.calls[0]["broker_order_id"] == "ord-1"
    finally:
        await integration.stop()


@pytest.mark.asyncio
async def test_execution_payload_account_id_overrides_lifecycle(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    fill_applier: FakeFillApplier,
) -> None:
    """broker payload의 account_id가 lifecycle account_id를 오버라이드한다 (#1946)."""
    await integration.start()
    try:
        await integration._on_execution(
            {
                "symbol": "005930",
                "order_id": "ord-2",
                "side": "buy",
                "quantity": 10.0,
                "price": 70000.0,
                "account_id": "acc-other",
            }
        )

        assert len(fill_applier.calls) == 1
        assert fill_applier.calls[0]["account_id"] == "acc-other"
    finally:
        await integration.stop()


# ── multi_account_pool 회귀 (#1242 SPLIT-3) ────────────────────────


@pytest.mark.asyncio
async def test_multi_account_pool_disconnect_does_not_cross_fallback(
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    gateway_mock: MagicMock,
) -> None:
    """SPLIT-3 (#1242): multi-account StreamIntegration pool 에서 한 계좌의
    StreamDisconnectedEvent 가 다른 계좌의 fallback 을 켜지 않는다.
    """
    client_a = FakeStreamClient()
    client_b = FakeStreamClient()

    integration_a = StreamIntegration(
        stream_client=client_a,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-a",
        stop_order_manager=stop_order_manager,
        gateway=gateway_mock,
        fallback_poll_interval=0.1,
        sync_interval=0.1,
    )
    integration_b = StreamIntegration(
        stream_client=client_b,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-b",
        stop_order_manager=stop_order_manager,
        gateway=gateway_mock,
        fallback_poll_interval=0.1,
        sync_interval=0.1,
    )

    await integration_a.start()
    await integration_b.start()

    try:
        assert not integration_a.is_fallback_active
        assert not integration_b.is_fallback_active

        # acc-a 의 stream 만 disconnect 발생
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-a", broker="kis", reason="test")
        )
        await asyncio.sleep(0.05)

        # acc-a 만 fallback 활성, acc-b 는 영향 없음
        assert integration_a.is_fallback_active
        assert not integration_b.is_fallback_active

        # acc-a reconnect 시 acc-a 만 fallback 종료
        await eventbus.publish(
            StreamConnectedEvent(account_id="acc-a", broker="kis", url="ws://a")
        )
        await asyncio.sleep(0.05)

        assert not integration_a.is_fallback_active
        assert not integration_b.is_fallback_active
    finally:
        await integration_a.stop()
        await integration_b.stop()


@pytest.mark.asyncio
async def test_multi_account_pool_monitored_symbols_are_isolated(
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    gateway_mock: MagicMock,
) -> None:
    """SPLIT-3 (#1242): 각 StreamIntegration 은 자기 account 의 StopOrder
    종목만 모니터링 종목으로 수집한다."""
    client_a = FakeStreamClient()
    client_b = FakeStreamClient()

    await _register_stop(stop_order_manager, "ord-a", "005930", account_id="acc-a")
    await _register_stop(stop_order_manager, "ord-b", "000660", account_id="acc-b")

    integration_a = StreamIntegration(
        stream_client=client_a,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-a",
        stop_order_manager=stop_order_manager,
        gateway=gateway_mock,
        fallback_poll_interval=0.1,
        sync_interval=0.1,
    )
    integration_b = StreamIntegration(
        stream_client=client_b,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-b",
        stop_order_manager=stop_order_manager,
        gateway=gateway_mock,
        fallback_poll_interval=0.1,
        sync_interval=0.1,
    )

    # 각 instance 가 자기 account 의 스탑 주문 종목만 수집해야 한다.
    symbols_a = integration_a._get_monitored_symbols()
    symbols_b = integration_b._get_monitored_symbols()

    assert symbols_a == {"005930"}
    assert symbols_b == {"000660"}


async def test_execution_callback_does_not_publish_order_filled_directly(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    fill_applier: FakeFillApplier,
    eventbus: EventBus,
) -> None:
    """스트림 체결은 FillApplier 로만 보내고 OrderFilledEvent 를 직접 내지 않는다."""
    filled: list[OrderFilledEvent] = []
    eventbus.subscribe(OrderFilledEvent, lambda e: filled.append(e))
    await integration.start()
    try:
        await integration._on_execution(
            {
                "symbol": "005930",
                "order_id": "ord-1",
                "side": "buy",
                "quantity": 10.0,
                "price": 70000.0,
            }
        )
    finally:
        await integration.stop()

    assert len(fill_applier.calls) == 1
    assert filled == []


async def test_other_account_stream_connected_does_not_stop_own_fallback(
    integration: StreamIntegration,
    eventbus: EventBus,
) -> None:
    """다른 계좌의 StreamConnectedEvent 는 자기 계좌의 폴백을 멈추지 않는다."""
    await integration.start()
    try:
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-001", broker="kis", reason="test")
        )
        assert integration.is_fallback_active

        await eventbus.publish(
            StreamConnectedEvent(account_id="acc-other", broker="kis", url="ws://x")
        )

        assert integration.is_fallback_active
    finally:
        await integration.stop()


async def test_subscription_sync_excludes_other_account_stop_orders(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    stop_order_manager: StopOrderManager,
    eventbus: EventBus,
) -> None:
    """다른 계좌의 stop 주문 종목은 이 계좌 스트림 구독에 넣지 않는다."""
    for order_id, symbol, account_id in [
        ("ord-own", "035720", "acc-001"),
        ("ord-other", "000660", "acc-other"),
    ]:
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await stop_order_manager.register(
                order_id=order_id,
                bot_id="bot-1",
                strategy_id="stg-1",
                symbol=symbol,
                side="buy",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id=account_id,
            )

    await integration.start()
    try:
        await eventbus.publish(BotStartedEvent(bot_id="bot-1", account_id="acc-001"))
        assert stream_client.subscribed_symbols == {"035720"}
    finally:
        await integration.stop()


async def test_subscription_sync_excludes_triggered_and_expired_stop_orders(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    stop_order_manager: StopOrderManager,
    eventbus: EventBus,
) -> None:
    """같은 계좌라도 트리거되거나 만료된 stop 주문의 종목은 구독에 넣지 않는다."""

    async def _register(order_id: str, symbol: str) -> str:
        return await stop_order_manager.register(
            order_id=order_id,
            bot_id="bot-1",
            strategy_id="stg-1",
            symbol=symbol,
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=100000.0,
            account_id="acc-001",
        )

    with patch("ante.broker.fill_scheduler.business_date_kst", return_value="20260619"):
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            triggered = await _register("ord-trig", "035720")
            expired = await _register("ord-exp", "000660")
            await stop_order_manager.on_price_update(
                "035720", 100000.0, account_id="acc-001", is_exchange_tick=True
            )
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await stop_order_manager.check_session_expiry()
            active = await _register("ord-active", "005380")

    assert stop_order_manager.get_order(triggered).triggered is True
    assert stop_order_manager.get_order(expired).expired is True
    assert [o.stop_order_id for o in stop_order_manager.active_orders] == [active]

    await integration.start()
    try:
        await eventbus.publish(BotStartedEvent(bot_id="bot-1", account_id="acc-001"))
        assert stream_client.subscribed_symbols == {"005380"}
    finally:
        await integration.stop()


async def test_subscription_targets_only_active_stop_orders(
    integration: StreamIntegration,
    stop_order_manager: StopOrderManager,
) -> None:
    """구독 대상은 이 계좌의 활성 스탑 주문의 종목뿐이다 (#3107)."""
    assert integration._get_monitored_symbols() == set()

    await stop_order_manager.register(
        order_id="ord-1",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol="035720",
        side="sell",
        quantity=5.0,
        order_type="stop",
        stop_price=90000.0,
        account_id="acc-001",
    )

    assert integration._get_monitored_symbols() == {"035720"}


# ── 실제 스트림 클라이언트의 여러 건 프레임 (#3106) ──────────


@pytest.mark.parametrize(
    "manual_clock", [datetime(2026, 11, 27, 1, 0, tzinfo=UTC)], indirect=True
)
async def test_multi_record_frame_triggers_sell_stop_through_real_stream(
    manual_clock,
    monkeypatch: pytest.MonkeyPatch,
    kis_stream_external_guard,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """100 → 95 → 89가 묶인 한 프레임에서 매도 스탑(발동가 90)이 89로 한 번 발동한다."""
    from ante.broker.kis_stream import KISStreamClient
    from ante.eventbus.events import OrderRequestEvent, StopOrderTriggeredEvent
    from tests.unit._kis_stream_helpers import (
        FakeSocket,
        FakeWebsockets,
        price_frame,
        price_record,
    )

    monkeypatch.setattr(
        KISStreamClient,
        "_connect_and_recv",
        kis_stream_external_guard.original_connect_and_recv,
    )
    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="key",
        app_secret="secret",
        approval_key="approval",
        eventbus=eventbus,
        account_id="acc-001",
    )
    frame = price_frame(
        price_record("005930", 100),
        price_record("005930", 95),
        price_record("005930", 89),
    )
    sock = FakeSocket([frame])
    FakeWebsockets([sock], []).install(monkeypatch)

    triggered: list[StopOrderTriggeredEvent] = []
    requests: list[OrderRequestEvent] = []

    async def _on_triggered(event: StopOrderTriggeredEvent) -> None:
        triggered.append(event)

    async def _on_request(event: OrderRequestEvent) -> None:
        requests.append(event)

    eventbus.subscribe(StopOrderTriggeredEvent, _on_triggered)
    eventbus.subscribe(OrderRequestEvent, _on_request)

    seen: list[float] = []
    original_update = stop_order_manager.on_price_update

    async def _spy(symbol: str, price: float, **kwargs: Any) -> None:
        seen.append(price)
        await original_update(symbol, price, **kwargs)

    monkeypatch.setattr(stop_order_manager, "on_price_update", _spy)

    await stop_order_manager.register(
        order_id="ord-1",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol="005930",
        side="sell",
        quantity=10.0,
        order_type="stop",
        stop_price=90.0,
        account_id="acc-001",
    )

    integration = StreamIntegration(
        stream_client=client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        stop_order_manager=stop_order_manager,
        sync_interval=60.0,
    )
    await integration.start()
    try:
        await asyncio.wait_for(sock.drained.wait(), 2.0)
    finally:
        await integration.stop()

    assert seen == [100.0, 95.0, 89.0]
    assert [e.trigger_price for e in triggered] == [89.0]
    assert len(requests) == 1
    assert requests[0].side == "sell"
    assert stop_order_manager.active_orders == []
    assert cache.get("acc-001:price:005930") == 89.0


# ── 유효하지 않은 시세 버리기 (#3160) ──────────

_IN_SESSION = [datetime(2026, 11, 27, 1, 0, tzinfo=UTC)]
_BAD_PRICES = [0.0, -100.0, float("nan"), float("inf"), float("-inf")]


async def _register_side_stop(
    stop_order_manager: StopOrderManager, side: str, symbol: str = "005930"
) -> None:
    await stop_order_manager.register(
        order_id=f"ord-{side}-{symbol}",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol=symbol,
        side=side,
        quantity=10.0,
        order_type="stop",
        stop_price=70000.0,
        account_id="acc-001",
    )


def _collect_stop_events(eventbus: EventBus) -> tuple[list, list]:
    from ante.eventbus.events import OrderRequestEvent, StopOrderTriggeredEvent

    triggered: list = []
    requests: list = []

    async def _on_triggered(event: StopOrderTriggeredEvent) -> None:
        triggered.append(event)

    async def _on_request(event: OrderRequestEvent) -> None:
        requests.append(event)

    eventbus.subscribe(StopOrderTriggeredEvent, _on_triggered)
    eventbus.subscribe(OrderRequestEvent, _on_request)
    return triggered, requests


@pytest.mark.parametrize("manual_clock", _IN_SESSION, indirect=True)
@pytest.mark.parametrize("side", ["sell", "buy"])
@pytest.mark.parametrize("bad", _BAD_PRICES, ids=repr)
async def test_invalid_stream_price_is_dropped(
    manual_clock,
    side: str,
    bad: float,
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """불량 시세는 스탑을 발동하지 않고 캐시·거래일 표시에 닿지 않는다."""
    triggered, requests = _collect_stop_events(eventbus)
    await _register_side_stop(stop_order_manager, side)
    cache.set("acc-001:price:005930", 70500.0, ttl=5)

    await integration.start()
    try:
        await stream_client.fire_price("005930", bad)
    finally:
        await integration.stop()

    assert triggered == []
    assert requests == []
    [order] = stop_order_manager.active_orders
    assert order.entered_session is False
    assert stop_order_manager._session_tick_marked == set()
    assert cache.get("acc-001:price:005930") == 70500.0


@pytest.mark.parametrize("manual_clock", _IN_SESSION, indirect=True)
@pytest.mark.parametrize(
    ("side", "price"), [("sell", 69000.0), ("buy", 71000.0), ("buy", 1e300)]
)
async def test_valid_stream_price_still_triggers_same_stop(
    manual_clock,
    side: str,
    price: float,
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """유효한 시세(아주 큰 유한값 포함)는 같은 스탑을 지금처럼 발동시킨다."""
    triggered, requests = _collect_stop_events(eventbus)
    await _register_side_stop(stop_order_manager, side)

    await integration.start()
    try:
        await stream_client.fire_price("005930", price)
    finally:
        await integration.stop()

    assert [e.trigger_price for e in triggered] == [price]
    assert [r.side for r in requests] == [side]
    assert stop_order_manager.active_orders == []
    assert cache.get("acc-001:price:005930") == price


@pytest.mark.parametrize("manual_clock", _IN_SESSION, indirect=True)
async def test_valid_tick_after_invalid_tick_is_processed(
    manual_clock,
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """불량 틱 뒤의 정상 틱은 거래일을 표시하고 정상으로 처리된다."""
    triggered, requests = _collect_stop_events(eventbus)
    await _register_side_stop(stop_order_manager, "sell")

    await integration.start()
    try:
        await stream_client.fire_price("005930", 0.0)
        await stream_client.fire_price("005930", 70500.0)
        [order] = stop_order_manager.active_orders
        assert order.entered_session is True
        await stream_client.fire_price("005930", 69500.0)
    finally:
        await integration.stop()

    assert [e.trigger_price for e in triggered] == [69500.0]
    assert [r.side for r in requests] == ["sell"]
    assert cache.get("acc-001:price:005930") == 69500.0


async def test_invalid_price_warns_once_per_integration(
    integration: StreamIntegration,
    stream_client: FakeStreamClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """불량 시세의 경고는 연동마다 한 번이고, 싣는 종목은 한 줄로 80자까지다."""
    long_symbol = "A\n" * 100
    caplog.set_level(logging.DEBUG, logger="ante.gateway.stream_integration")

    await integration.start()
    try:
        await stream_client.fire_price(long_symbol, 0.0)
        await stream_client.fire_price("005930", float("nan"))
        await stream_client.fire_price("000660", -1.0)
    finally:
        await integration.stop()

    dropped = [r for r in caplog.records if "버린다" in r.getMessage()]
    assert [r.levelno for r in dropped] == [
        logging.WARNING,
        logging.DEBUG,
        logging.DEBUG,
    ]
    first = dropped[0].getMessage()
    assert "\n" not in first
    assert repr(long_symbol[:80]) in first
    assert repr(long_symbol[:81]) not in first


@pytest.mark.parametrize("bad", _BAD_PRICES, ids=repr)
async def test_fallback_poll_does_not_pass_invalid_price_to_stop_orders(
    confirmed_session: None,
    bad: float,
    integration: StreamIntegration,
    eventbus: EventBus,
    gateway_mock: MagicMock,
    stop_order_manager: StopOrderManager,
) -> None:
    """REST 폴백이 받은 불량 가격은 스탑 주문에 넘기지 않는다."""
    await _register_side_stop(stop_order_manager, "sell")
    gateway_mock.get_current_price = AsyncMock(return_value=bad)

    spy = AsyncMock()
    with patch.object(stop_order_manager, "on_price_update", spy):
        await integration.start()
        try:
            await eventbus.publish(
                StreamDisconnectedEvent(
                    account_id="acc-001", broker="kis", reason="test"
                )
            )
            await asyncio.sleep(0.3)
        finally:
            await integration.stop()

    gateway_mock.get_current_price.assert_awaited()
    spy.assert_not_awaited()


@pytest.mark.parametrize("manual_clock", _IN_SESSION, indirect=True)
async def test_zero_price_record_through_real_stream_does_not_trigger_sell_stop(
    manual_clock,
    monkeypatch: pytest.MonkeyPatch,
    kis_stream_external_guard,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """실제 스트림 클라이언트의 0원·-inf 레코드는 버리고 뒤의 정상 레코드로 발동한다."""
    from ante.broker.kis_stream import KISStreamClient
    from tests.unit._kis_stream_helpers import (
        FakeSocket,
        FakeWebsockets,
        price_frame,
        price_record,
    )

    monkeypatch.setattr(
        KISStreamClient,
        "_connect_and_recv",
        kis_stream_external_guard.original_connect_and_recv,
    )
    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="key",
        app_secret="secret",
        approval_key="approval",
        eventbus=eventbus,
        account_id="acc-001",
    )
    frame = price_frame(
        price_record("005930", 0),
        price_record("005930", "-inf"),
        price_record("005930", 69900),
    )
    sock = FakeSocket([frame])
    FakeWebsockets([sock], []).install(monkeypatch)
    triggered, requests = _collect_stop_events(eventbus)

    seen: list[float] = []
    original_update = stop_order_manager.on_price_update

    async def _spy(symbol: str, price: float, **kwargs: Any) -> None:
        seen.append(price)
        await original_update(symbol, price, **kwargs)

    monkeypatch.setattr(stop_order_manager, "on_price_update", _spy)
    await _register_side_stop(stop_order_manager, "sell")

    integration = StreamIntegration(
        stream_client=client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        stop_order_manager=stop_order_manager,
        sync_interval=60.0,
    )
    await integration.start()
    try:
        await asyncio.wait_for(sock.drained.wait(), 2.0)
    finally:
        await integration.stop()

    assert seen == [69900.0]
    assert [e.trigger_price for e in triggered] == [69900.0]
    assert len(requests) == 1
    assert cache.get("acc-001:price:005930") == 69900.0


# ── 스탑 주문의 등록·발동·만료 때 곧바로 구독 동기화 (#3161) ──────────


class GatedStreamClient(FakeStreamClient):
    """전송을 문(``gate``)에서 기다린 뒤 집합을 고치는 대역 — 실제 클라이언트의 순서."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.gate.set()
        self.entered = asyncio.Event()
        self.sent: list[tuple[str, str]] = []
        self.fail_next_subscribe = False

    async def subscribe(self, symbol: str) -> bool:
        if symbol in self._subscribed:
            return True
        if self.fail_next_subscribe:
            self.fail_next_subscribe = False
            raise ConnectionError("send failed")
        self.entered.set()
        await self.gate.wait()
        self.sent.append(("sub", symbol))
        self._subscribed.add(symbol)
        return True

    async def unsubscribe(self, symbol: str) -> None:
        if symbol not in self._subscribed:
            return
        self.entered.set()
        await self.gate.wait()
        self.sent.append(("unsub", symbol))
        self._subscribed.discard(symbol)


@pytest.fixture
def gated_client() -> GatedStreamClient:
    return GatedStreamClient()


@pytest.fixture
def slow_integration(
    gated_client: GatedStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> StreamIntegration:
    return StreamIntegration(
        stream_client=gated_client,  # type: ignore[arg-type]
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        stop_order_manager=stop_order_manager,
        sync_interval=60.0,
    )


async def _drain_event_syncs(integration: StreamIntegration) -> None:
    tasks = getattr(integration, "_event_sync_tasks", set())
    while pending := [t for t in tasks if not t.done()]:
        await asyncio.gather(*pending, return_exceptions=True)


async def _register_bot_stop(
    stop_order_manager: StopOrderManager,
    order_id: str,
    *,
    bot_id: str = "bot-1",
    account_id: str = "acc-001",
    stop_price: float = 70000.0,
) -> str:
    return await stop_order_manager.register(
        order_id=order_id,
        bot_id=bot_id,
        strategy_id="stg-1",
        symbol="005930",
        side="sell",
        quantity=10.0,
        order_type="stop",
        stop_price=stop_price,
        account_id=account_id,
    )


async def test_register_subscribes_without_waiting_for_periodic_sync(
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """주기가 60초여도 등록 직후 그 종목의 구독 요청이 한 번 나간다."""
    await slow_integration.start()
    try:
        await _register_bot_stop(stop_order_manager, "ord-1")
        await _drain_event_syncs(slow_integration)

        assert gated_client.sent == [("sub", "005930")]
    finally:
        await slow_integration.stop()


async def test_other_account_register_does_not_sync(
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """다른 계좌의 스탑 주문 이벤트로는 동기화 작업을 띄우지 않는다."""
    await slow_integration.start()
    try:
        await _register_bot_stop(stop_order_manager, "ord-1", account_id="acc-other")

        assert not getattr(slow_integration, "_event_sync_tasks", set())
        await _drain_event_syncs(slow_integration)
        assert gated_client.sent == []
    finally:
        await slow_integration.stop()


@pytest.mark.parametrize("manual_clock", _IN_SESSION, indirect=True)
@pytest.mark.parametrize("other_active", [False, True])
async def test_trigger_unsubscribes_unless_other_stop_remains(
    manual_clock,
    other_active: bool,
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """발동 뒤 같은 종목에 다른 활성 스탑이 없으면 구독이 곧바로 풀린다."""
    await slow_integration.start()
    try:
        await _register_bot_stop(stop_order_manager, "ord-1", stop_price=70000.0)
        if other_active:
            await _register_bot_stop(stop_order_manager, "ord-2", stop_price=60000.0)
        await _drain_event_syncs(slow_integration)

        await stop_order_manager.on_price_update(
            "005930", 69000.0, account_id="acc-001", is_exchange_tick=True
        )
        await _drain_event_syncs(slow_integration)

        expected = [("sub", "005930")]
        if not other_active:
            expected.append(("unsub", "005930"))
        assert gated_client.sent == expected
    finally:
        await slow_integration.stop()


@pytest.mark.parametrize("other_active", [False, True])
async def test_expire_unsubscribes_unless_other_stop_remains(
    other_active: bool,
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """만료 뒤 같은 종목에 다른 활성 스탑이 없으면 구독이 곧바로 풀린다."""
    await slow_integration.start()
    try:
        await _register_bot_stop(stop_order_manager, "ord-1")
        if other_active:
            await _register_bot_stop(stop_order_manager, "ord-2", bot_id="bot-2")
        await _drain_event_syncs(slow_integration)

        await stop_order_manager.expire_for_bot("bot-1", "bot_stopped")
        await _drain_event_syncs(slow_integration)

        expected = [("sub", "005930")]
        if not other_active:
            expected.append(("unsub", "005930"))
        assert gated_client.sent == expected
    finally:
        await slow_integration.stop()


async def test_overlapping_syncs_send_one_subscribe(
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """이벤트 동기화와 직접 동기화가 겹쳐도 같은 구독 요청은 한 번이다."""
    await slow_integration.start()
    try:
        gated_client.gate.clear()
        await asyncio.wait_for(_register_bot_stop(stop_order_manager, "ord-1"), 1.0)
        direct = asyncio.create_task(slow_integration._sync_subscriptions())
        await asyncio.wait_for(gated_client.entered.wait(), 1.0)

        gated_client.gate.set()
        await _drain_event_syncs(slow_integration)
        await direct

        assert gated_client.sent == [("sub", "005930")]
    finally:
        await slow_integration.stop()


async def test_register_returns_while_send_is_blocked(
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """구독 전송이 막혀 있어도 스탑 주문의 등록은 곧 돌아온다."""
    await slow_integration.start()
    try:
        gated_client.gate.clear()
        await asyncio.wait_for(_register_bot_stop(stop_order_manager, "ord-1"), 1.0)
        assert gated_client.sent == []
    finally:
        gated_client.gate.set()
        await slow_integration.stop()


@pytest.mark.parametrize("manual_clock", _IN_SESSION, indirect=True)
async def test_triggered_order_request_does_not_wait_for_send(
    manual_clock,
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
    eventbus: EventBus,
) -> None:
    """발동한 스탑의 주문 요청은 구독 해제의 전송을 기다리지 않고 나온다."""
    _, requests = _collect_stop_events(eventbus)
    await slow_integration.start()
    try:
        await _register_bot_stop(stop_order_manager, "ord-1")
        await _drain_event_syncs(slow_integration)
        assert gated_client.sent == [("sub", "005930")]

        gated_client.gate.clear()
        await asyncio.wait_for(
            stop_order_manager.on_price_update(
                "005930", 69000.0, account_id="acc-001", is_exchange_tick=True
            ),
            1.0,
        )

        assert len(requests) == 1
        assert gated_client.sent == [("sub", "005930")]
    finally:
        gated_client.gate.set()
        await slow_integration.stop()


async def test_stop_cancels_pending_event_syncs(
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
) -> None:
    """정지는 막힌 이벤트 동기화 작업을 정리하고, 그 뒤 구독 요청은 나가지 않는다."""
    await slow_integration.start()
    gated_client.gate.clear()
    await asyncio.wait_for(_register_bot_stop(stop_order_manager, "ord-1"), 1.0)
    await asyncio.wait_for(gated_client.entered.wait(), 1.0)
    pending = set(getattr(slow_integration, "_event_sync_tasks", set()))
    assert pending

    await asyncio.wait_for(slow_integration.stop(), 1.0)

    assert all(t.done() for t in pending)
    assert not slow_integration._event_sync_tasks
    gated_client.gate.set()
    await asyncio.sleep(0)
    assert gated_client.sent == []


async def test_event_sync_error_is_logged_and_next_event_syncs(
    slow_integration: StreamIntegration,
    gated_client: GatedStreamClient,
    stop_order_manager: StopOrderManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """작업 안의 예외는 로그로 남고, 다음 이벤트의 동기화는 다시 돈다."""
    await slow_integration.start()
    try:
        gated_client.fail_next_subscribe = True
        with caplog.at_level(logging.ERROR, logger="ante.gateway.stream_integration"):
            await _register_bot_stop(stop_order_manager, "ord-1")
            await _drain_event_syncs(slow_integration)
        assert any(
            r.exc_info and isinstance(r.exc_info[1], ConnectionError)
            for r in caplog.records
        )
        assert gated_client.sent == []

        await _register_bot_stop(stop_order_manager, "ord-2", bot_id="bot-2")
        await _drain_event_syncs(slow_integration)
        assert gated_client.sent == [("sub", "005930")]
    finally:
        await slow_integration.stop()


async def test_register_sends_one_subscribe_frame_through_real_stream(
    monkeypatch: pytest.MonkeyPatch,
    kis_stream_external_guard,
    cache: ResponseCache,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """실제 스트림 클라이언트로도 연결 뒤 등록하면 구독 프레임이 한 번 나간다."""
    import json

    from ante.broker.kis_stream import CHANNEL_PRICE, KISStreamClient
    from tests.unit._kis_stream_helpers import FakeSocket, FakeWebsockets

    monkeypatch.setattr(
        KISStreamClient,
        "_connect_and_recv",
        kis_stream_external_guard.original_connect_and_recv,
    )
    client = KISStreamClient(
        websocket_url="ws://ops.koreainvestment.com:31000",
        app_key="key",
        app_secret="secret",
        approval_key="approval",
        eventbus=eventbus,
        account_id="acc-001",
    )
    sock = FakeSocket([])
    FakeWebsockets([sock], []).install(monkeypatch)
    connected = asyncio.Event()

    async def _on_connected(event: StreamConnectedEvent) -> None:
        connected.set()

    eventbus.subscribe(StreamConnectedEvent, _on_connected)
    integration = StreamIntegration(
        stream_client=client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        stop_order_manager=stop_order_manager,
        sync_interval=60.0,
    )
    await integration.start()
    try:
        await asyncio.wait_for(connected.wait(), 2.0)
        await asyncio.wait_for(sock.drained.wait(), 2.0)
        await _register_bot_stop(stop_order_manager, "ord-1")
        await _drain_event_syncs(integration)
    finally:
        await integration.stop()

    frames = [json.loads(m) for m in sock.sent]
    subscribes = [
        f
        for f in frames
        if f["header"]["tr_type"] == "1"
        and f["body"]["input"] == {"tr_id": CHANNEL_PRICE, "tr_key": "005930"}
    ]
    assert len(subscribes) == 1


_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
_SPECIFIER = re.compile(r"%(?:%|[-#0 +]*\d*(?:\.\d+)?[sdrf])")
_ACCOUNT_ARGS = {"self._account_id", "account_id"}


def _placeholders(template: str) -> list[re.Match[str]]:
    rest = _SPECIFIER.sub("", template)
    assert "%" not in rest, f"세지 못하는 서식 자리: {template!r}"
    return [m for m in _SPECIFIER.finditer(template) if m.group() != "%%"]


def test_placeholder_counter_skips_literal_percent_and_rejects_uncountable() -> None:
    """#3289: ``%%``는 자리가 아니고, 이름 붙은 자리·별표 폭은 세지 않고 실패한다."""
    assert len(_placeholders("100%% %5.1f %r (account=%s)")) == 3
    for template in ("%(name)s (account=%s)", "%*d (account=%s)"):
        with pytest.raises(AssertionError):
            _placeholders(template)


@pytest.mark.parametrize(
    "module_name", ["ante.gateway.stream_integration", "ante.broker.kis_stream"]
)
def test_every_stream_log_call_carries_the_account(module_name: str) -> None:
    """#3289: 두 모듈의 모든 로그 호출이 ``account=%s`` 자리에 계좌를 싣는다."""
    tree = ast.parse(inspect.getsource(importlib.import_module(module_name)))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _LOG_METHODS
    ]
    assert calls
    for call in calls:
        where = f"{module_name}:{call.lineno}"
        assert isinstance(call.func, ast.Attribute)
        assert ast.unparse(call.func.value) == "logger", where
        assert not any(isinstance(a, ast.Starred) for a in call.args), where
        args = call.args[1:] if call.func.attr == "log" else call.args
        template_node, values = args[0], args[1:]
        assert isinstance(template_node, ast.Constant), where
        assert isinstance(template_node.value, str), where
        template = template_node.value
        found = _placeholders(template)
        assert len(found) == len(values), where
        assert template.count("account=%s") == 1, where
        start = template.index("account=%s") + len("account=")
        index = [m.start() for m in found].index(start)
        assert ast.unparse(values[index]) in _ACCOUNT_ARGS, where


def _two_integrations(
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    gateways: dict[str, Any],
) -> dict[str, StreamIntegration]:
    return {
        account: StreamIntegration(
            stream_client=FakeStreamClient(),
            cache=ResponseCache(),
            eventbus=eventbus,
            account_id=account,
            stop_order_manager=stop_order_manager,
            gateway=gateways.get(account),
            fallback_poll_interval=0.01,
            sync_interval=60.0,
        )
        for account in ("acc-A", "acc-B")
    }


def _records(caplog: pytest.LogCaptureFixture, text: str) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "ante.gateway.stream_integration" and text in r.getMessage()
    ]


async def test_disconnect_records_name_only_that_account(
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3289: 한 계좌의 끊김·재연결 레코드는 그 계좌만 싣는다."""
    caplog.set_level(logging.DEBUG, logger="ante.gateway.stream_integration")
    pair = _two_integrations(eventbus, stop_order_manager, {})
    for integration in pair.values():
        await integration.start()
    try:
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-B", broker="kis", reason="test")
        )
        await asyncio.sleep(0.03)
        await eventbus.publish(
            StreamConnectedEvent(account_id="acc-B", broker="kis", url="ws://b")
        )
    finally:
        for integration in pair.values():
            await integration.stop()

    for text, level in (
        ("스트림 연결 해제", logging.WARNING),
        ("APIGateway 미설정", logging.WARNING),
        ("스트림 연결됨", logging.INFO),
    ):
        (record,) = _records(caplog, text)
        assert record.levelno == level
        assert "account=acc-B" in record.getMessage()
        assert "acc-A" not in record.getMessage()
    for text in ("StreamIntegration 시작", "StreamIntegration 중지"):
        messages = sorted(r.getMessage() for r in _records(caplog, text))
        assert len(messages) == 2
        assert "account=acc-A" in messages[0]
        assert "account=acc-B" in messages[1]


async def test_fallback_poll_failure_names_only_that_account(
    confirmed_session: None,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3289: 한 계좌의 REST 폴링 실패 레코드는 그 계좌만 싣고 트레이스백을 둔다."""
    caplog.set_level(logging.DEBUG, logger="ante.gateway.stream_integration")
    healthy = MagicMock()
    healthy.get_current_price = AsyncMock(return_value=50000.0)
    broken = MagicMock()
    broken.get_current_price = AsyncMock(side_effect=ConnectionError("boom"))
    for account in ("acc-A", "acc-B"):
        await stop_order_manager.register(
            order_id=f"ord-{account}",
            bot_id="bot-1",
            strategy_id="stg-1",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=60000.0,
            account_id=account,
        )
    pair = _two_integrations(
        eventbus, stop_order_manager, {"acc-A": healthy, "acc-B": broken}
    )
    for integration in pair.values():
        await integration.start()
    try:
        await eventbus.publish(
            StreamDisconnectedEvent(account_id="acc-B", broker="kis", reason="test")
        )

        async def _failure_logged() -> None:
            while not _records(caplog, "REST 폴링 실패"):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_failure_logged(), 2.0)
    finally:
        for integration in pair.values():
            await integration.stop()

    failures = _records(caplog, "REST 폴링 실패")
    assert failures
    for record in failures:
        assert record.levelno == logging.WARNING
        assert record.exc_info is not None
        assert "account=acc-B" in record.getMessage()
        assert "acc-A" not in record.getMessage()


def _transition_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == "ante.gateway.stream_integration"
        and r.levelno >= logging.INFO
        and not r.getMessage().startswith("StreamIntegration ")
    ]


async def _publish_sequence(eventbus: EventBus, kinds: list[str]) -> None:
    for kind in kinds:
        if kind == "connect":
            event: Any = StreamConnectedEvent(
                account_id="acc-001", broker="kis", url="ws://test"
            )
        else:
            event = StreamDisconnectedEvent(
                account_id="acc-001", broker="kis", reason="test"
            )
        await eventbus.publish(event)
        await asyncio.sleep(0.03)


_NO_FALLBACK = (
    "스트림 연결 해제 — APIGateway 미설정으로 REST 폴링 폴백 없음, "
    "재연결까지 스탑 주문 시세 없음 (account=acc-001)"
)


async def test_without_gateway_logs_follow_actual_fallback_state(
    stream_client: FakeStreamClient,
    cache: ResponseCache,
    eventbus: EventBus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3292: 게이트웨이 없이 끊기면 폴백 없음 경고 한 줄, 연결은 「연결됨」만."""
    caplog.set_level(logging.DEBUG, logger="ante.gateway.stream_integration")
    integration = StreamIntegration(
        stream_client=stream_client,
        cache=cache,
        eventbus=eventbus,
        account_id="acc-001",
        gateway=None,
        sync_interval=60.0,
    )
    await integration.start()
    try:
        await _publish_sequence(
            eventbus, ["connect", "disconnect", "disconnect", "connect"]
        )
        assert not integration.is_fallback_active
    finally:
        await integration.stop()

    assert _transition_lines(caplog) == [
        (logging.INFO, "스트림 연결됨 (account=acc-001)"),
        (logging.WARNING, _NO_FALLBACK),
        (logging.WARNING, _NO_FALLBACK),
        (logging.INFO, "스트림 연결됨 (account=acc-001)"),
    ]
    for text in ("폴백 시작", "폴백 중지", "폴백 불가"):
        assert not [r for r in caplog.records if text in r.getMessage()], text


async def test_with_gateway_logs_start_continue_and_stop(
    integration: StreamIntegration,
    eventbus: EventBus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#3292: 폴백이 돌 때만 「시작」·「중지」, 이미 돌던 중의 끊김은 「계속」."""
    caplog.set_level(logging.DEBUG, logger="ante.gateway.stream_integration")
    await integration.start()
    try:
        await _publish_sequence(
            eventbus, ["connect", "disconnect", "disconnect", "connect"]
        )
        assert not integration.is_fallback_active
    finally:
        await integration.stop()

    assert _transition_lines(caplog) == [
        (logging.INFO, "스트림 연결됨 (account=acc-001)"),
        (logging.WARNING, "스트림 연결 해제 — REST 폴링 폴백 시작 (account=acc-001)"),
        (logging.WARNING, "스트림 연결 해제 — REST 폴링 폴백 계속 (account=acc-001)"),
        (logging.INFO, "스트림 연결됨 — REST 폴링 폴백 중지 (account=acc-001)"),
    ]


# ── 시작이 끝까지 가지 못한 연동의 되돌리기 (#3337) ─────────────────────────────


def _bus_handlers_of(eventbus: EventBus, owner: object) -> dict[type, int]:
    """이벤트 버스에 ``owner`` 의 메서드로 걸린 처리기 수(이벤트 종류별)."""
    counts: dict[type, int] = {}
    for event_type, handlers in eventbus._handlers.items():
        n = sum(1 for _, h in handlers if getattr(h, "__self__", None) is owner)
        if n:
            counts[event_type] = n
    return counts


class _FailingConnectClient(FakeStreamClient):
    async def connect(self) -> None:
        raise RuntimeError("접속 승인 키 요청 실패 (가짜)")


class _BlockingConnectClient(FakeStreamClient):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()

    async def connect(self) -> None:
        self.entered.set()
        await asyncio.Event().wait()


def _bare_integration(
    client: FakeStreamClient, eventbus: EventBus, **options: Any
) -> Any:
    return StreamIntegration(
        stream_client=client,  # type: ignore[arg-type]
        cache=ResponseCache(),
        eventbus=eventbus,
        account_id="acc-001",
        **options,
    )


async def test_failed_start_leaves_no_handler_on_bus(eventbus: EventBus) -> None:
    """접속이 실패한 시작은 처리기를 남기지 않고 실행 중으로 남지 않는다."""
    integration = _bare_integration(_FailingConnectClient(), eventbus)

    with pytest.raises(RuntimeError):
        await integration.start()

    assert _bus_handlers_of(eventbus, integration) == {}
    assert integration._running is False


async def test_cancelled_start_leaves_no_handler_on_bus(eventbus: EventBus) -> None:
    """접속 중에 취소된 시작도 처리기를 남기지 않는다."""
    client = _BlockingConnectClient()
    integration = _bare_integration(client, eventbus)
    task = asyncio.create_task(integration.start())
    await asyncio.wait_for(client.entered.wait(), timeout=5.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert _bus_handlers_of(eventbus, integration) == {}
    assert integration._running is False


async def test_start_failing_after_connect_disconnects_client(
    eventbus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """접속이 돌아온 뒤 시작이 끝나지 못하면 처리기를 풀고 클라이언트를 끊는다."""
    client = FakeStreamClient()
    integration = _bare_integration(client, eventbus)

    def _broken_sync_loop() -> Any:
        raise RuntimeError("동기화 시작 실패 (가짜)")

    monkeypatch.setattr(integration, "_subscription_sync_loop", _broken_sync_loop)

    with pytest.raises(RuntimeError):
        await integration.start()

    assert _bus_handlers_of(eventbus, integration) == {}
    assert integration._running is False
    assert not client.is_connected


async def test_started_integration_holds_one_handler_per_event_and_stop_frees_them(
    eventbus: EventBus,
) -> None:
    """성공한 시작은 이벤트 종류마다 처리기 하나, 멈추면 모두 풀린다."""
    integration = _bare_integration(FakeStreamClient(), eventbus)

    await integration.start()
    try:
        counts = _bus_handlers_of(eventbus, integration)
        assert len(counts) == 7
        assert set(counts.values()) == {1}
    finally:
        await integration.stop()

    assert _bus_handlers_of(eventbus, integration) == {}


# ── 끊긴 동안의 가격 공급: 알림·확인된 거래일·폴링의 대상·발동의 보호 (#3400) ──

_PAPER_DISCONNECT = (
    "계좌 acc-001의 실시간 시세 연결이 {at}에 끊겼습니다. "
    "다시 연결될 때까지 이 계좌의 스탑 주문은 발동하지 않습니다. "
    "다시 연결돼 1분 이상 유지되면 복구를 알립니다."
)
_LIVE_DISCONNECT = (
    "계좌 acc-001의 실시간 시세 연결이 {at}에 끊겼습니다. "
    "다시 연결될 때까지, 오늘 거래가 확인된 세션에서는 REST 조회로 "
    "스탑 주문의 가격을 확인합니다. "
    "다시 연결돼 1분 이상 유지되면 복구를 알립니다."
)
_OUTAGE_AT = datetime(2026, 11, 27, 1, 15, 3, tzinfo=UTC)
_WEEKDAY_SESSION = datetime(2026, 11, 27, 1, 0, tzinfo=UTC)
_WEEKEND_SESSION = datetime(2026, 11, 28, 1, 0, tzinfo=UTC)
_WEEKDAY_NIGHT = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def _disconnected(account_id: str = "acc-001") -> StreamDisconnectedEvent:
    return StreamDisconnectedEvent(account_id=account_id, broker="kis", reason="t")


def _connected(account_id: str = "acc-001") -> StreamConnectedEvent:
    return StreamConnectedEvent(account_id=account_id, broker="kis", url="ws://t")


def _disconnect_notes(eventbus: EventBus) -> list[Any]:
    from ante.eventbus.events import NotificationEvent

    notes: list[Any] = []

    def _collect(event: NotificationEvent) -> None:
        if event.title == "실시간 시세 끊김":
            notes.append(event)

    eventbus.subscribe(NotificationEvent, _collect)
    return notes


async def _stop_at(
    mgr: StopOrderManager, symbol: str = "005930", stop_price: float = 70000.0
) -> Any:
    await mgr.register(
        order_id=f"ord-{symbol}",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol=symbol,
        side="sell",
        quantity=1.0,
        order_type="stop",
        stop_price=stop_price,
        account_id="acc-001",
    )
    return next(o for o in mgr.active_orders if o.symbol == symbol)


def _triggered(eventbus: EventBus) -> list[Any]:
    from ante.eventbus.events import StopOrderTriggeredEvent

    seen: list[Any] = []
    eventbus.subscribe(StopOrderTriggeredEvent, seen.append)
    return seen


@pytest.mark.parametrize("manual_clock", [_OUTAGE_AT], indirect=True)
async def test_paper_disconnect_alert_once_per_outage(
    manual_clock: ManualClock, eventbus: EventBus
) -> None:
    """게이트웨이 없는 연동은 끊김의 한 구간에 「실시간 시세 끊김」을 한 번 낸다."""
    notes = _disconnect_notes(eventbus)
    integration = _bare_integration(FakeStreamClient(), eventbus)
    await integration.start()
    try:
        for event in (_disconnected(), _disconnected(), _connected()):
            await eventbus.publish(event)
        manual_clock.advance(61)
        await integration._notify_recovery()
        await eventbus.publish(_disconnected())
    finally:
        await integration.stop()

    assert len(notes) == 2
    for note, at in zip(notes, ("10:15:03", "10:16:04"), strict=True):
        assert note.level == "warning"
        assert note.category == "system"
        assert note.message == _PAPER_DISCONNECT.format(at=at)
    assert integration.is_fallback_active is False


async def test_other_account_events_neither_alert_nor_rearm(eventbus: EventBus) -> None:
    """다른 계좌의 끊김은 알리지 않고, 다른 계좌의 연결은 알림을 다시 열지 않는다."""
    notes = _disconnect_notes(eventbus)
    integration = _bare_integration(FakeStreamClient(), eventbus)
    await integration.start()
    try:
        await eventbus.publish(_disconnected("acc-002"))
        assert notes == []
        await eventbus.publish(_disconnected())
        await eventbus.publish(_connected("acc-002"))
        await eventbus.publish(_disconnected())
    finally:
        await integration.stop()

    assert len(notes) == 1


@pytest.mark.parametrize("manual_clock", [_OUTAGE_AT], indirect=True)
async def test_live_disconnect_alert_once_per_outage(
    manual_clock: ManualClock, integration: StreamIntegration, eventbus: EventBus
) -> None:
    """게이트웨이가 있는 연동도 끊김의 한 구간에 한 번, 실전의 문구로 알린다."""
    notes = _disconnect_notes(eventbus)
    await integration.start()
    try:
        for event in (_disconnected(), _disconnected(), _connected()):
            await eventbus.publish(event)
        manual_clock.advance(61)
        await integration._notify_recovery()
        await eventbus.publish(_disconnected())
    finally:
        await integration.stop()

    assert [n.message for n in notes] == [
        _LIVE_DISCONNECT.format(at="10:15:03"),
        _LIVE_DISCONNECT.format(at="10:16:04"),
    ]
    assert {n.level for n in notes} == {"warning"}
    assert {n.category for n in notes} == {"system"}


async def test_no_alert_after_failed_start_or_stop(eventbus: EventBus) -> None:
    """시작이 실패한 연동과 멈춘 연동은 끊김을 알리지 않는다."""
    notes = _disconnect_notes(eventbus)
    failed = _bare_integration(_FailingConnectClient(), eventbus)
    with pytest.raises(RuntimeError):
        await failed.start()
    await eventbus.publish(_disconnected())

    stopped = _bare_integration(FakeStreamClient(), eventbus)
    await stopped.start()
    await stopped.stop()
    await eventbus.publish(_disconnected())

    assert notes == []


def _live_tasks() -> set[asyncio.Task[Any]]:
    current = asyncio.current_task()
    return {t for t in asyncio.all_tasks() if t is not current and not t.done()}


@pytest.mark.parametrize("manual_clock", [_WEEKDAY_SESSION], indirect=True)
async def test_reconnect_ends_poll_task_and_stop_leaves_no_task(
    manual_clock: Any,
    integration: StreamIntegration,
    eventbus: EventBus,
    stop_order_manager: StopOrderManager,
) -> None:
    """재연결이 폴링 태스크를 끝내고, ``stop()`` 뒤에는 연동의 태스크가 남지 않는다."""
    before = _live_tasks()
    await _stop_at(stop_order_manager, stop_price=1.0)
    await stop_order_manager.on_price_update(
        "000660", 100.0, account_id="acc-002", is_exchange_tick=True
    )
    await integration.start()
    await eventbus.publish(_disconnected())
    poll_task = integration._fallback_task
    assert poll_task is not None
    await asyncio.sleep(0.05)

    await eventbus.publish(_connected())
    assert poll_task.done()
    await eventbus.publish(_disconnected())
    await asyncio.sleep(0.05)
    await integration.stop()

    assert _live_tasks() - before == set()


@pytest.mark.parametrize("manual_clock", [_WEEKEND_SESSION], indirect=True)
async def test_fallback_price_does_not_trigger_on_unconfirmed_day(
    manual_clock: Any, eventbus: EventBus, stop_order_manager: StopOrderManager
) -> None:
    """주말의 시계상 세션에 오늘의 키가 없으면 폴링의 가격으로 발동하지 않는다."""
    seen = _triggered(eventbus)
    order = await _stop_at(stop_order_manager)

    await stop_order_manager.on_price_update(
        "005930", 60000.0, account_id="acc-001", is_exchange_tick=False
    )

    assert seen == []
    assert order in stop_order_manager.active_orders


@pytest.mark.parametrize("manual_clock", [_WEEKEND_SESSION], indirect=True)
async def test_fallback_price_triggers_after_any_account_exchange_tick(
    manual_clock: Any, eventbus: EventBus, stop_order_manager: StopOrderManager
) -> None:
    """같은 시각에 다른 계좌의 웹소켓 틱이 한 번 오면 폴링의 가격으로 발동한다."""
    seen = _triggered(eventbus)
    await _stop_at(stop_order_manager)

    await stop_order_manager.on_price_update(
        "000660", 100.0, account_id="acc-002", is_exchange_tick=True
    )
    await stop_order_manager.on_price_update(
        "005930", 60000.0, account_id="acc-001", is_exchange_tick=False
    )

    assert [e.account_id for e in seen] == ["acc-001"]


@pytest.mark.parametrize("manual_clock", [_WEEKEND_SESSION], indirect=True)
async def test_yesterday_key_does_not_confirm_today(
    manual_clock: Any, eventbus: EventBus, stop_order_manager: StopOrderManager
) -> None:
    """어제의 키만 있으면 오늘 폴링의 가격으로 발동하지 않는다."""
    seen = _triggered(eventbus)
    await stop_order_manager.on_price_update(
        "000660", 100.0, account_id="acc-002", is_exchange_tick=True
    )
    manual_clock.advance(24 * 3600)
    await _stop_at(stop_order_manager)

    await stop_order_manager.on_price_update(
        "005930", 60000.0, account_id="acc-001", is_exchange_tick=False
    )

    assert seen == []


@pytest.mark.parametrize("manual_clock", [_WEEKEND_SESSION], indirect=True)
async def test_fallback_price_makes_no_mark(
    manual_clock: Any, stop_order_manager: StopOrderManager
) -> None:
    """폴링의 가격은 세션 진입 표시도 거래일의 키도 만들지 않는다."""
    order = await _stop_at(stop_order_manager)

    await stop_order_manager.on_price_update(
        "005930", 80000.0, account_id="acc-001", is_exchange_tick=False
    )

    assert order.entered_session is False
    assert stop_order_manager._session_tick_marked == set()


@pytest.mark.parametrize(
    ("manual_clock", "tick_first"),
    [(_WEEKDAY_NIGHT, True), (_WEEKEND_SESSION, False)],
    indirect=["manual_clock"],
)
async def test_fallback_poll_skips_out_of_session_or_unconfirmed(
    manual_clock: Any,
    tick_first: bool,
    integration: StreamIntegration,
    eventbus: EventBus,
    gateway_mock: MagicMock,
    stop_order_manager: StopOrderManager,
) -> None:
    """세션 밖이나 확인되지 않은 날에는 폴링이 시세를 조회하지 않는다."""
    await _stop_at(stop_order_manager)
    if tick_first:
        await stop_order_manager.on_price_update(
            "000660", 100.0, account_id="acc-002", is_exchange_tick=True
        )
    await integration.start()
    try:
        await eventbus.publish(_disconnected())
        await asyncio.sleep(0.3)
        assert integration.is_fallback_active
    finally:
        await integration.stop()

    gateway_mock.get_current_price.assert_not_awaited()


@pytest.mark.parametrize("manual_clock", [_WEEKDAY_SESSION], indirect=True)
async def test_fallback_poll_targets_only_confirmed_session_symbols(
    manual_clock: Any,
    integration: StreamIntegration,
    eventbus: EventBus,
    gateway_mock: MagicMock,
    stop_order_manager: StopOrderManager,
) -> None:
    """폴링의 대상은 이 계좌의, 지금 세션 안이고 오늘 확인된 세션의 주문의 종목이다."""
    await _stop_at(stop_order_manager, "005930", 1.0)
    await stop_order_manager.register(
        order_id="ord-other",
        bot_id="bot-1",
        strategy_id="stg-1",
        symbol="035720",
        side="sell",
        quantity=1.0,
        order_type="stop",
        stop_price=1.0,
        account_id="acc-002",
    )
    await stop_order_manager.on_price_update(
        "000660", 100.0, account_id="acc-002", is_exchange_tick=True
    )
    await integration.start()
    try:
        await eventbus.publish(_disconnected())
        await asyncio.sleep(0.3)
    finally:
        await integration.stop()

    polled = {c.args[0] for c in gateway_mock.get_current_price.await_args_list}
    assert polled == {"005930"}


@pytest.mark.parametrize("manual_clock", [_WEEKDAY_SESSION], indirect=True)
async def test_reconnect_does_not_cut_order_triggered_by_poll(
    manual_clock: Any,
    integration: StreamIntegration,
    eventbus: EventBus,
    gateway_mock: MagicMock,
    stop_order_manager: StopOrderManager,
) -> None:
    """폴링의 가격으로 발동한 주문의 제출이 걸린 채 재연결돼도 제출은 끝까지 간다."""
    from ante.eventbus.events import OrderRequestEvent

    gate = asyncio.Event()
    entered = asyncio.Event()
    submitted: list[str] = []
    cancelled: list[str] = []

    async def _submit(event: OrderRequestEvent) -> None:
        entered.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.append(event.symbol)
            raise
        submitted.append(event.symbol)

    eventbus.subscribe(OrderRequestEvent, _submit)
    await _stop_at(stop_order_manager)
    await stop_order_manager.on_price_update(
        "000660", 100.0, account_id="acc-002", is_exchange_tick=True
    )
    await integration.start()
    try:
        await eventbus.publish(_disconnected())
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        await eventbus.publish(_connected())
        assert integration.is_fallback_active is False
        gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
    finally:
        await integration.stop()

    assert submitted == ["005930"]
    assert cancelled == []


@pytest.mark.parametrize("manual_clock", [_WEEKDAY_SESSION], indirect=True)
async def test_stop_waits_for_order_triggered_by_poll(
    manual_clock: Any,
    integration: StreamIntegration,
    eventbus: EventBus,
    gateway_mock: MagicMock,
    stop_order_manager: StopOrderManager,
) -> None:
    """폴링이 발동한 주문의 제출이 걸린 채 멈추면 그 제출이 끝나기를 기다린다."""
    from ante.eventbus.events import OrderRequestEvent

    gate = asyncio.Event()
    entered = asyncio.Event()
    submitted: list[str] = []

    async def _submit(event: OrderRequestEvent) -> None:
        entered.set()
        await gate.wait()
        submitted.append(event.symbol)

    eventbus.subscribe(OrderRequestEvent, _submit)
    await _stop_at(stop_order_manager)
    await stop_order_manager.on_price_update(
        "000660", 100.0, account_id="acc-002", is_exchange_tick=True
    )
    await integration.start()
    await eventbus.publish(_disconnected())
    await asyncio.wait_for(entered.wait(), timeout=5.0)

    stopping = asyncio.create_task(integration.stop())
    for _ in range(20):
        await asyncio.sleep(0)
    assert not stopping.done()
    gate.set()
    await asyncio.wait_for(stopping, timeout=5.0)

    assert submitted == ["005930"]


# ── 다시 연결돼 60초 유지되면 복구를 한 번 알린다 (#3814) ─────────────────────


class _RecordingAdapter:
    """보낸 알림의 제목을 차례로 적는 가짜 어댑터(외부 접속 없음)."""

    def __init__(self) -> None:
        self.titles: list[str] = []

    async def send_rich(
        self, level: Any, title: str, body: str, metadata: Any = None
    ) -> bool:
        self.titles.append(title)
        return True


@dataclass
class _Outage:
    """시작된 연동 하나와 그 연동이 낸 알림, 그리고 손으로 옮기는 시계."""

    integration: Any
    eventbus: EventBus
    time: ManualClock
    notes: list[Any]

    async def down(self, account_id: str = "acc-001") -> None:
        await self.eventbus.publish(_disconnected(account_id))

    async def up(self, account_id: str = "acc-001") -> None:
        await self.eventbus.publish(_connected(account_id))

    async def after(self, seconds: float) -> None:
        """시계를 옮긴 뒤 복구를 판정한다."""
        self.time.advance(seconds)
        await self.integration._notify_recovery()

    def of(self, title: str) -> list[Any]:
        return [n for n in self.notes if n.title == title]

    @property
    def recoveries(self) -> list[Any]:
        return self.of("실시간 시세 복구")


def _record_notes(eventbus: EventBus) -> list[Any]:
    from ante.eventbus.events import NotificationEvent

    notes: list[Any] = []
    eventbus.subscribe(NotificationEvent, notes.append)
    return notes


def _recovery_text(down: str, up: str, downtime: str) -> str:
    return (
        f"계좌 acc-001의 실시간 시세가 {down}에 끊긴 뒤 {up}에 다시 연결돼 "
        f"1분 이상 유지되고 있습니다. 끊겨 있던 시간은 모두 {downtime}입니다."
    )


@pytest.fixture
async def outage(
    manual_clock: ManualClock, eventbus: EventBus
) -> AsyncIterator[_Outage]:
    notes = _record_notes(eventbus)
    integration = _bare_integration(FakeStreamClient(), eventbus)
    await integration.start()
    try:
        yield _Outage(integration, eventbus, manual_clock, notes)
    finally:
        await integration.stop()


_at_outage = pytest.mark.parametrize("manual_clock", [_OUTAGE_AT], indirect=True)


@_at_outage
async def test_recovery_is_sent_once_after_connection_holds_60s(
    outage: _Outage,
) -> None:
    """연결 뒤 59초에는 복구가 없고 60초에 한 건이며, 더 판정해도 늘지 않는다."""
    await outage.down()
    outage.time.advance(65)
    await outage.up()
    await outage.after(0)
    await outage.after(59)
    assert outage.recoveries == []

    await outage.after(1)
    await outage.after(0)
    await outage.after(600)

    [note] = outage.recoveries
    assert note.level == "info"
    assert note.category == "system"
    assert note.message == _recovery_text("10:15:03", "10:16:08", "1분 5초")
    assert [n.title for n in outage.notes] == ["실시간 시세 끊김", "실시간 시세 복구"]


@_at_outage
async def test_flapping_is_one_outage_until_connection_holds(outage: _Outage) -> None:
    """60초 안의 되풀이는 끊김 한 건이고, 복구는 끊겨 있던 조각의 합을 적는다."""
    for down_seconds, up_seconds in ((10, 30), (5, 59), (20, 1)):
        await outage.down()
        await outage.after(down_seconds / 2)
        await outage.down()
        await outage.after(down_seconds / 2)
        await outage.up()
        await outage.after(up_seconds)
    assert [n.title for n in outage.notes] == ["실시간 시세 끊김"]

    await outage.after(59)

    assert [n.title for n in outage.notes] == ["실시간 시세 끊김", "실시간 시세 복구"]
    assert outage.recoveries[0].message == _recovery_text(
        "10:15:03", "10:17:07", "35초"
    )


async def test_next_outage_counts_from_zero(outage: _Outage) -> None:
    """복구를 알린 뒤의 새 끊김은 시작과 시간을 처음부터 센다."""
    for down_seconds in (40, 3):
        await outage.down()
        outage.time.advance(down_seconds)
        await outage.up()
        await outage.after(60)

    assert [n.message for n in outage.recoveries] == [
        _recovery_text("12:00:00", "12:00:40", "40초"),
        _recovery_text("12:01:40", "12:01:43", "3초"),
    ]


async def test_no_recovery_while_disconnected_again(outage: _Outage) -> None:
    """이미 다시 끊긴 뒤에는 60초가 지나도 복구가 나가지 않는다."""
    await outage.down()
    await outage.up()
    await outage.after(59)
    await outage.down()
    await outage.after(1)
    await outage.after(600)

    assert [n.title for n in outage.notes] == ["실시간 시세 끊김"]


@_at_outage
async def test_disconnect_handler_updates_state_before_it_waits(
    outage: _Outage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """끊김 처리기가 기다리는 동안의 판정은 복구를 내지 않고, 끊김의 시각은 그대로다."""
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def _blocked() -> None:
        entered.set()
        await gate.wait()

    monkeypatch.setattr(outage.integration, "_start_fallback", _blocked)

    async def _down_while(seconds: float) -> None:
        gate.clear()
        entered.clear()
        handling = asyncio.create_task(outage.down())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5.0)
            await outage.after(seconds)
        finally:
            gate.set()
            await asyncio.wait_for(handling, timeout=5.0)

    await _down_while(7)
    [note] = outage.notes
    assert note.message == _PAPER_DISCONNECT.format(at="10:15:03")

    await outage.up()
    outage.time.advance(60)
    await _down_while(0)
    assert outage.recoveries == []


def test_recovery_judgement_has_no_suspension_point() -> None:
    """판정부터 상태 비우기까지는 동기 함수 하나라 끊김이 끼지 않는다."""
    assert not inspect.iscoroutinefunction(StreamIntegration._take_recovery)


@pytest.mark.parametrize("defer", [False, True])
async def test_last_sent_alert_is_the_new_outage(
    manual_clock: ManualClock, eventbus: EventBus, defer: bool
) -> None:
    """끊김, 복구, 새 끊김이 중복 억제에 걸리지 않고 모두 전송된다.

    ``defer`` 는 전송이 밀려 두 끊김이 억제의 창 안에서 함께 나가는 경우다.
    """
    from ante.notification.service import NotificationService

    adapter = _RecordingAdapter()
    service = NotificationService(
        adapter=adapter,  # type: ignore[arg-type]
        eventbus=eventbus,
        dedup_window=60.0,
    )
    service.subscribe(defer=defer)
    integration = _bare_integration(FakeStreamClient(), eventbus)
    await integration.start()

    async def _drained() -> None:
        if service._drain_task is not None:
            await asyncio.wait_for(asyncio.shield(service._drain_task), timeout=5.0)

    try:
        await eventbus.publish(_disconnected())
        await _drained()
        await eventbus.publish(_connected())
        manual_clock.advance(60)
        await integration._notify_recovery()
        await _drained()
        await eventbus.publish(_disconnected())
        if defer:
            assert adapter.titles == []
            service.release()
        await _drained()
    finally:
        await integration.stop()
        await service.stop()

    assert adapter.titles == [
        "실시간 시세 끊김",
        "실시간 시세 복구",
        "실시간 시세 끊김",
    ]


async def test_first_connection_sends_no_recovery(outage: _Outage) -> None:
    """끊김을 알린 적 없는 첫 연결은 60초 유지돼도 복구를 내지 않는다."""
    await outage.up()
    await outage.after(60)
    await outage.after(600)

    assert outage.notes == []


async def test_other_account_connection_sends_no_recovery(outage: _Outage) -> None:
    """다른 계좌의 연결은 이 계좌의 복구로 치지 않는다."""
    await outage.down()
    await outage.up("acc-002")
    await outage.after(60)

    assert outage.recoveries == []


async def test_other_account_disconnect_keeps_hold_time(outage: _Outage) -> None:
    """다른 계좌의 끊김은 이 계좌의 유지 시간을 되돌리지 않는다."""
    await outage.down()
    await outage.up()
    await outage.after(30)
    await outage.down("acc-002")
    await outage.after(30)

    assert len(outage.recoveries) == 1


async def test_stopped_integration_sends_no_recovery(outage: _Outage) -> None:
    """유지를 기다리다 멈춘 연동은 멈춘 뒤에 판정해도 복구를 내지 않는다."""
    await outage.down()
    await outage.up()
    await outage.integration.stop()
    await outage.after(60)

    assert outage.recoveries == []


async def test_sync_loop_sends_recovery_even_if_sync_keeps_failing(
    manual_clock: ManualClock, eventbus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """구독 동기화가 늘 실패해도 그 주기의 루프가 복구를 낸다."""
    notes = _record_notes(eventbus)
    integration = _bare_integration(FakeStreamClient(), eventbus, sync_interval=0.005)
    monkeypatch.setattr(
        integration, "_sync_subscriptions", AsyncMock(side_effect=RuntimeError("t"))
    )
    recovered = asyncio.Event()

    def _seen(event: Any) -> None:
        if event.title == "실시간 시세 복구":
            recovered.set()

    from ante.eventbus.events import NotificationEvent

    eventbus.subscribe(NotificationEvent, _seen)
    await integration.start()
    try:
        await eventbus.publish(_disconnected())
        await eventbus.publish(_connected())
        manual_clock.advance(60)
        await asyncio.wait_for(recovered.wait(), timeout=3.0)
    finally:
        await integration.stop()

    assert [n.title for n in notes] == ["실시간 시세 끊김", "실시간 시세 복구"]


@pytest.mark.parametrize(
    "manual_clock", [datetime(2026, 12, 26, 14, 59, 50, tzinfo=UTC)], indirect=True
)
async def test_recovery_shows_dates_when_outage_crosses_midnight(
    outage: _Outage,
) -> None:
    """끊긴 날과 다시 연결된 날이 다르면 두 시각에 날짜를 붙인다."""
    await outage.down()
    outage.time.advance(20)
    await outage.up()
    await outage.after(60)

    assert [n.message for n in outage.recoveries] == [
        _recovery_text("12-26 23:59:50", "12-27 00:00:10", "20초")
    ]


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (-5, "1초 미만"),
        (0, "1초 미만"),
        (0.9, "1초 미만"),
        (1, "1초"),
        (42.9, "42초"),
        (59, "59초"),
        (60, "1분"),
        (65, "1분 5초"),
        (3599, "59분 59초"),
        (3600, "1시간"),
        (3605, "1시간"),
        (7380, "2시간 3분"),
        (86399, "23시간 59분"),
        (86400, "1일"),
        (100800, "1일 4시간"),
    ],
)
def test_downtime_text(seconds: float, text: str) -> None:
    from ante.gateway.stream_integration import _downtime_text

    assert _downtime_text(timedelta(seconds=seconds)) == text
