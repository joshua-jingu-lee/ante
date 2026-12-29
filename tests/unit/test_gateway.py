"""API Gateway 모듈 단위 테스트."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Iterator
from datetime import UTC, datetime, tzinfo
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import ante.gateway.rate_limiter as rate_limiter_module
from ante.core import clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderSubmittedEvent,
)
from ante.gateway import (
    APIGateway,
    APIRequest,
    LiveDataProvider,
    RateLimitConfig,
    RateLimiter,
    RequestPriority,
    RequestQueue,
    ResponseCache,
)
from tests.unit._readiness_gate_helpers import make_account, ready_registry

# ── RateLimiter ────────────────────────────────────


class TestRateLimiter:
    async def test_acquire_within_limit(self):
        """제한 내 요청은 즉시 통과."""
        limiter = RateLimiter(RateLimitConfig(max_requests=5, window_seconds=60))
        for _ in range(5):
            await limiter.acquire()
        assert limiter.pending_count == 5

    async def test_acquire_blocks_at_limit(self):
        """제한 초과 시 대기."""
        limiter = RateLimiter(RateLimitConfig(max_requests=2, window_seconds=0.1))
        await limiter.acquire()
        await limiter.acquire()

        start = time.monotonic()
        await limiter.acquire()
        elapsed = time.monotonic() - start
        assert elapsed >= 0.05  # 일부 대기 발생

    async def test_pending_count(self):
        """윈도우 내 요청 수 추적."""
        limiter = RateLimiter(RateLimitConfig(max_requests=10, window_seconds=60))
        assert limiter.pending_count == 0
        await limiter.acquire()
        assert limiter.pending_count == 1


class _MonotonicOnlyClock:
    """단조 값만 손으로 움직이는 시계 대역."""

    def __init__(self) -> None:
        self.value = 1000.0

    def now(self, tz: tzinfo | None) -> datetime:
        return datetime(2026, 3, 4, tzinfo=UTC)

    def monotonic(self) -> float:
        return self.value


def _max_in_window(sends: list[float], window: float) -> int:
    return max(sum(1 for s in sends if t - window < s <= t) for t in sends)


class TestRateLimiterRecheck:
    """#3383: 한도 장치는 깬 뒤 창을 다시 보고 한도보다 더 통과시키지 않는다."""

    @pytest.fixture
    def fake_clock(self) -> Iterator[_MonotonicOnlyClock]:
        with clock.use_clock(_MonotonicOnlyClock()) as installed:
            yield installed

    async def _acquire_times(self, limiter: RateLimiter, n: int) -> list[float]:
        sends: list[float] = []
        for _ in range(n):
            await limiter.acquire()
            sends.append(clock.monotonic())
        return sends

    async def test_early_wakeup_rechecks_window(
        self, fake_clock: _MonotonicOnlyClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """요청보다 일찍 깨도 어느 1초 구간에도 3건 이하다."""
        original_sleep = asyncio.sleep
        slept: list[float] = []

        async def _early_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
            slept.append(delay)
            fake_clock.value += delay - 0.3 if delay > 0.3 else delay
            await original_sleep(0)

        monkeypatch.setattr(rate_limiter_module.asyncio, "sleep", _early_sleep)
        limiter = RateLimiter(RateLimitConfig(max_requests=3, window_seconds=1))

        sends = await self._acquire_times(limiter, 7)

        assert _max_in_window(sends, 1.0) <= 3
        assert len(slept) > 2

    async def test_wakeup_without_clock_progress_rechecks_window(
        self, fake_clock: _MonotonicOnlyClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """시계가 멈춘 채 깨면 창을 다시 보고 다시 잔다."""
        original_sleep = asyncio.sleep
        slept: list[float] = []

        async def _stalled_then_exact_sleep(
            delay: float, *args: Any, **kwargs: Any
        ) -> None:
            slept.append(delay)
            if len(slept) % 2 == 0:
                fake_clock.value += delay
            await original_sleep(0)

        monkeypatch.setattr(
            rate_limiter_module.asyncio, "sleep", _stalled_then_exact_sleep
        )
        limiter = RateLimiter(RateLimitConfig(max_requests=3, window_seconds=1))

        sends = await self._acquire_times(limiter, 4)

        assert _max_in_window(sends, 1.0) <= 3
        assert sends[3] - sends[0] == 1.0
        assert slept == [1.0, 1.0]

    async def test_send_at_exact_window_boundary_does_not_wait(
        self, fake_clock: _MonotonicOnlyClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """창의 경계 시각의 기록은 창 밖이라 경계에서 바로 나간다."""
        slept: list[float] = []

        async def _record_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
            slept.append(delay)

        monkeypatch.setattr(rate_limiter_module.asyncio, "sleep", _record_sleep)
        limiter = RateLimiter(RateLimitConfig(max_requests=3, window_seconds=1))
        sends = await self._acquire_times(limiter, 3)
        fake_clock.value += 1.0

        sends.extend(await self._acquire_times(limiter, 1))

        assert _max_in_window(sends, 1.0) <= 3
        assert slept == []
        assert sends[3] - sends[0] == 1.0

    def test_gateway_default_rate_config_is_three_per_second(self) -> None:
        """게이트웨이의 계좌별 기본 한도는 1초에 3회다."""
        gw = APIGateway(account_service=MagicMock(), eventbus=MagicMock())

        assert gw._default_rate_config == RateLimitConfig(
            max_requests=3, window_seconds=1
        )


# ── ResponseCache ──────────────────────────────────


class TestResponseCache:
    def test_set_and_get(self):
        """캐시 저장 및 조회."""
        cache = ResponseCache()
        cache.set("key1", {"price": 50000}, ttl=60)
        assert cache.get("key1") == {"price": 50000}

    def test_get_expired(self):
        """만료된 캐시는 None."""
        cache = ResponseCache()
        cache.set("key1", "data", ttl=0.001)
        import time

        time.sleep(0.01)
        assert cache.get("key1") is None

    def test_get_nonexistent(self):
        """존재하지 않는 키는 None."""
        cache = ResponseCache()
        assert cache.get("nonexistent") is None

    def test_invalidate_pattern(self):
        """패턴 매칭 무효화."""
        cache = ResponseCache()
        cache.set("price:005930", 50000, ttl=60)
        cache.set("price:000660", 30000, ttl=60)
        cache.set("balance", 1000000, ttl=60)

        cache.invalidate("price")
        assert cache.get("price:005930") is None
        assert cache.get("price:000660") is None
        assert cache.get("balance") == 1000000

    def test_invalidate_all(self):
        """전체 캐시 초기화."""
        cache = ResponseCache()
        cache.set("key1", "a", ttl=60)
        cache.set("key2", "b", ttl=60)

        cache.invalidate()
        assert cache.size == 0

    def test_make_key(self):
        """캐시 키 생성."""
        cache = ResponseCache()
        key = cache.make_key("price", {"symbol": "005930", "market": "J"})
        assert "price" in key
        assert "005930" in key

    def test_size(self):
        """캐시 크기."""
        cache = ResponseCache()
        assert cache.size == 0
        cache.set("k1", "v1", ttl=60)
        cache.set("k2", "v2", ttl=60)
        assert cache.size == 2


# ── RequestQueue ───────────────────────────────────


class TestRequestQueue:
    async def test_priority_ordering(self):
        """우선순위 순서로 요청 꺼냄."""
        q = RequestQueue()
        await q.put(
            APIRequest(priority=RequestPriority.PRICE, method="GET", endpoint="/price")
        )
        await q.put(
            APIRequest(priority=RequestPriority.ORDER, method="POST", endpoint="/order")
        )
        await q.put(
            APIRequest(
                priority=RequestPriority.BALANCE, method="GET", endpoint="/balance"
            )
        )

        req1 = await q.get()
        req2 = await q.get()
        req3 = await q.get()
        assert req1.endpoint == "/order"  # ORDER=0 최우선
        assert req2.endpoint == "/balance"  # BALANCE=10
        assert req3.endpoint == "/price"  # PRICE=20

    async def test_fifo_same_priority(self):
        """동일 우선순위는 FIFO."""
        q = RequestQueue()
        await q.put(
            APIRequest(priority=RequestPriority.PRICE, method="GET", endpoint="/price1")
        )
        await q.put(
            APIRequest(priority=RequestPriority.PRICE, method="GET", endpoint="/price2")
        )

        req1 = await q.get()
        req2 = await q.get()
        assert req1.endpoint == "/price1"
        assert req2.endpoint == "/price2"

    async def test_put_returns_future(self):
        """put은 Future를 반환."""
        q = RequestQueue()
        future = await q.put(
            APIRequest(priority=RequestPriority.PRICE, method="GET", endpoint="/price")
        )
        assert isinstance(future, asyncio.Future)

    async def test_empty_and_qsize(self):
        """비어있는지 확인 및 크기."""
        q = RequestQueue()
        assert q.empty() is True
        assert q.qsize == 0

        await q.put(
            APIRequest(priority=RequestPriority.PRICE, method="GET", endpoint="/p")
        )
        assert q.empty() is False
        assert q.qsize == 1

    def test_request_priority_values(self):
        """RequestPriority 값."""
        assert RequestPriority.ORDER < RequestPriority.ORDER_CANCEL
        assert RequestPriority.ORDER_CANCEL < RequestPriority.BALANCE
        assert RequestPriority.BALANCE < RequestPriority.PRICE
        assert RequestPriority.PRICE < RequestPriority.HISTORY


# ── APIGateway ─────────────────────────────────────


class TestAPIGateway:
    @pytest.fixture
    def broker(self):
        b = AsyncMock()
        b.get_current_price = AsyncMock(return_value=50000.0)
        b.get_positions = AsyncMock(
            return_value=[{"symbol": "005930", "quantity": 100}]
        )
        b.get_account_balance = AsyncMock(return_value={"cash": 5000000.0})
        b.place_order = AsyncMock(return_value="BROKER_ORD_001")
        b.cancel_order = AsyncMock(return_value=True)
        return b

    @pytest.fixture
    def account_service(self, broker):
        svc = AsyncMock()
        svc.get_broker = AsyncMock(return_value=broker)
        # #2398: gate/virtual 라우팅이 broker_type/trading_mode 를 조회한다.
        svc.get = AsyncMock(return_value=make_account("acc-001"))
        return svc

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def order_tracker(self):
        """OrderTracker mock — order_id → broker_order_id 변환용 (#2134).

        ``get("ORD001")`` → broker_order_id="BRK-ORD001", account_id="acc-001"
        레코드를 반환한다.
        """
        tracker = AsyncMock()
        tracker.is_past_day = MagicMock(return_value=False)
        tracker.current = lambda given: given
        record = MagicMock()
        record.number_unknown = False
        record.order_id = "ORD001"
        record.broker_order_id = "BRK-ORD001"
        record.account_id = "acc-001"
        tracker.get = AsyncMock(return_value=record)
        return tracker

    @pytest.fixture
    async def gateway(self, account_service, eventbus, order_tracker):
        gw = APIGateway(
            account_service=account_service,
            eventbus=eventbus,
            rate_config=RateLimitConfig(max_requests=100, window_seconds=60),
            order_tracker=order_tracker,
            # #2398: 계층3 gate — ready registry 로 기존 통과 동작 보존.
            runtime_readiness=ready_registry("acc-001"),
        )
        gw.start()
        return gw

    async def test_get_current_price(self, gateway, broker):
        """현재가 조회 — account_id 기반 브로커 라우팅."""
        price = await gateway.get_current_price("005930", account_id="acc-001")
        assert price == 50000.0
        broker.get_current_price.assert_called_once_with("005930")

    async def test_get_current_price_cached(self, gateway, broker):
        """현재가 캐시 적중 — 동일 account_id는 캐시 공유."""
        await gateway.get_current_price("005930", account_id="acc-001")
        await gateway.get_current_price("005930", account_id="acc-001")
        assert broker.get_current_price.call_count == 1

    async def test_get_current_price_different_accounts(
        self, gateway, broker, account_service
    ):
        """서로 다른 account_id는 캐시가 분리된다."""
        await gateway.get_current_price("005930", account_id="acc-001")
        await gateway.get_current_price("005930", account_id="acc-002")
        assert broker.get_current_price.call_count == 2

    async def test_get_current_price_rejects_exchange_argument(self, gateway, broker):
        """거래소는 계좌가 정하므로 ``exchange`` 인자를 받지 않는다 (#2713)."""
        assert (
            "exchange" not in inspect.signature(APIGateway.get_current_price).parameters
        )
        with pytest.raises(TypeError):
            await gateway.get_current_price(
                "005930", account_id="acc-001", exchange="NASDAQ"
            )
        broker.get_current_price.assert_not_awaited()

    async def test_get_positions(self, gateway, broker):
        """포지션 조회 — account_id로 라우팅."""
        positions = await gateway.get_positions(account_id="acc-001")
        assert len(positions) == 1
        assert positions[0]["symbol"] == "005930"

    async def test_get_positions_cached_per_account(self, gateway, broker):
        """포지션 캐시가 account_id별로 분리된다."""
        await gateway.get_positions(account_id="acc-001")
        await gateway.get_positions(account_id="acc-001")
        assert broker.get_positions.call_count == 1

        await gateway.get_positions(account_id="acc-002")
        assert broker.get_positions.call_count == 2

    async def test_get_account_balance(self, gateway, broker):
        """잔고 조회 — account_id로 라우팅."""
        balance = await gateway.get_account_balance(account_id="acc-001")
        assert balance["cash"] == 5000000.0

    async def test_get_account_balance_cached_per_account(self, gateway, broker):
        """잔고 캐시가 account_id별로 분리된다."""
        await gateway.get_account_balance(account_id="acc-001")
        await gateway.get_account_balance(account_id="acc-001")
        assert broker.get_account_balance.call_count == 1

        await gateway.get_account_balance(account_id="acc-002")
        assert broker.get_account_balance.call_count == 2

    async def test_submit_order(self, gateway, broker):
        """주문 제출 — account_id로 라우팅."""
        order_id = await gateway.submit_order(
            bot_id="bot1",
            symbol="005930",
            side="buy",
            quantity=10,
            account_id="acc-001",
        )
        assert order_id == "BROKER_ORD_001"
        broker.place_order.assert_called_once()

    async def test_cancel_order(self, gateway, broker):
        """주문 취소 — account_id 라우팅 + OrderTracker broker_order_id 변환 (#2134)."""
        result = await gateway.cancel_order("ORD001", account_id="acc-001")
        assert result is True
        # 내부 order_id 가 아니라 변환된 broker_order_id 로 broker 호출.
        broker.cancel_order.assert_called_once_with("BRK-ORD001")

    async def test_rate_limiter_per_account(self, gateway):
        """계좌별 독립 rate limiter 생성."""
        rl1 = gateway._get_rate_limiter("acc-001")
        rl2 = gateway._get_rate_limiter("acc-002")
        rl1_again = gateway._get_rate_limiter("acc-001")
        assert rl1 is not rl2
        assert rl1 is rl1_again

    async def test_account_service_get_broker_called(self, gateway, account_service):
        """AccountService.get_broker()가 호출된다."""
        await gateway.get_current_price("005930", account_id="acc-001")
        account_service.get_broker.assert_called_with("acc-001")

    async def test_get_current_price_rejects_empty_account_id(self, gateway):
        """SPLIT-3 (#1242): 빈 account_id 는 InvalidAccountIdError."""
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await gateway.get_current_price("005930", account_id="")

    async def test_get_ohlcv_rejects_empty_account_id(self, gateway):
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await gateway.get_ohlcv("005930", exchange="KRX", account_id="")

    async def test_get_positions_rejects_empty_account_id(self, gateway):
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await gateway.get_positions(account_id="")

    async def test_get_account_balance_rejects_empty_account_id(self, gateway):
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await gateway.get_account_balance(account_id="")

    async def test_submit_order_rejects_empty_account_id(self, gateway):
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await gateway.submit_order(
                bot_id="bot1",
                symbol="005930",
                side="buy",
                quantity=10,
                account_id="",
            )

    async def test_cancel_order_rejects_empty_account_id(self, gateway):
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await gateway.cancel_order("ORD001", account_id="")

    async def test_cancel_order_record_not_found_fail_closed(
        self, gateway, broker, order_tracker
    ):
        """#2134: OrderTracker 레코드 미발견 → False + broker 미호출."""
        order_tracker.get = AsyncMock(return_value=None)

        result = await gateway.cancel_order("UNKNOWN", account_id="acc-001")

        assert result is False
        broker.cancel_order.assert_not_called()

    async def test_cancel_order_no_tracker_fail_closed(
        self, account_service, eventbus, broker
    ):
        """#2134: order_tracker 미주입 → fail-closed (내부 order_id passthrough 금지).

        broker 를 호출하지 않고 False 를 반환한다 (P1 재발 방지).
        """
        gw = APIGateway(
            account_service=account_service,
            eventbus=eventbus,
            rate_config=RateLimitConfig(max_requests=100, window_seconds=60),
        )
        gw.start()

        result = await gw.cancel_order("ORD001", account_id="acc-001")

        assert result is False
        broker.cancel_order.assert_not_called()

    async def test_cancel_order_cross_account_blocked(
        self, gateway, broker, order_tracker
    ):
        """#2134: record.account_id ≠ 요청 account_id → False + broker 미호출."""
        record = MagicMock()
        record.number_unknown = False
        record.order_id = "ORD001"
        record.broker_order_id = "BRK-ORD001"
        record.account_id = "acc-OTHER"
        order_tracker.get = AsyncMock(return_value=record)

        result = await gateway.cancel_order("ORD001", account_id="acc-001")

        assert result is False
        broker.cancel_order.assert_not_called()


# ── APIGateway EventBus 통합 ──────────────────────


class TestAPIGatewayEvents:
    @pytest.fixture
    def broker(self):
        b = AsyncMock()
        b.place_order = AsyncMock(return_value="BROKER_ORD_001")
        b.cancel_order = AsyncMock(return_value=True)
        return b

    @pytest.fixture
    def account_service(self, broker):
        svc = AsyncMock()
        svc.get_broker = AsyncMock(return_value=broker)
        # #2398: gate/virtual 라우팅이 broker_type/trading_mode 를 조회한다.
        svc.get = AsyncMock(return_value=make_account("acc-001"))
        return svc

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def order_tracker(self):
        """OrderTracker mock — order_id="ord1" → broker_order_id="BRK-ord1" (#2134)."""
        tracker = AsyncMock()
        tracker.is_past_day = MagicMock(return_value=False)
        tracker.current = lambda given: given
        record = MagicMock()
        record.number_unknown = False
        record.order_id = "ord1"
        record.broker_order_id = "BRK-ord1"
        record.account_id = "acc-001"
        tracker.get = AsyncMock(return_value=record)
        return tracker

    @pytest.fixture
    async def gateway(self, account_service, eventbus, order_tracker):
        gw = APIGateway(
            account_service=account_service,
            eventbus=eventbus,
            rate_config=RateLimitConfig(max_requests=100, window_seconds=60),
            order_tracker=order_tracker,
            # #2398: 계층3 gate — ready registry 로 기존 통과 동작 보존.
            runtime_readiness=ready_registry("acc-001"),
        )
        gw.start()
        return gw

    async def test_order_approved_submits_with_account_id(
        self, gateway, eventbus, broker, account_service
    ):
        """OrderApprovedEvent → account_id로 브로커 라우팅 → OrderSubmittedEvent."""
        received = []
        eventbus.subscribe(OrderSubmittedEvent, lambda e: received.append(e))

        await eventbus.publish(
            OrderApprovedEvent(
                account_id="acc-001",
                order_id="ord1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                order_type="market",
                reserved_amount=500000.0,
            )
        )

        assert len(received) == 1
        assert received[0].broker_order_id == "BROKER_ORD_001"
        assert received[0].order_id == "ord1"
        assert received[0].account_id == "acc-001"
        account_service.get_broker.assert_called_with("acc-001")

    async def test_order_approved_failure(
        self, gateway, eventbus, broker, account_service
    ):
        """주문 제출 실패 → OrderFailedEvent에 account_id 포함."""
        broker.place_order = AsyncMock(side_effect=RuntimeError("broker error"))

        received = []
        eventbus.subscribe(OrderFailedEvent, lambda e: received.append(e))

        await eventbus.publish(
            OrderApprovedEvent(
                account_id="acc-001",
                order_id="ord1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                order_type="market",
                reserved_amount=500000.0,
            )
        )

        assert len(received) == 1
        assert "broker error" in received[0].error_message
        assert received[0].account_id == "acc-001"
        assert received[0].error_code == ""

    async def test_order_failure_with_api_error_code(
        self, gateway, eventbus, broker, account_service
    ):
        """APIError 주문 실패 → error_code 전달."""
        from ante.broker.exceptions import APIError

        broker.place_order = AsyncMock(
            side_effect=APIError(
                "잔고 부족",
                status_code=500,
                error_code="APBK0919",
                retryable=False,
            )
        )

        received: list[OrderFailedEvent] = []
        eventbus.subscribe(OrderFailedEvent, lambda e: received.append(e))

        await eventbus.publish(
            OrderApprovedEvent(
                account_id="acc-001",
                order_id="ord1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                order_type="market",
                reserved_amount=500000.0,
            )
        )

        assert len(received) == 1
        assert received[0].error_code == "APBK0919"
        assert "잔고 부족" in received[0].error_message

    async def test_plain_order_failure_sends_no_notification(
        self, gateway, eventbus, broker, account_service
    ):
        """KIS 코드가 붙은 일반 주문 실패는 알림을 내지 않는다(지금 동작)."""
        from ante.broker.exceptions import APIError

        broker.place_order = AsyncMock(
            side_effect=APIError("잔고 부족", status_code=500, error_code="APBK0919")
        )
        notifications: list[NotificationEvent] = []
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))

        await eventbus.publish(
            OrderApprovedEvent(
                account_id="acc-001",
                order_id="ord1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                order_type="market",
                reserved_amount=500000.0,
            )
        )

        assert notifications == []

    async def test_unknown_outcome_failure_notifies_once(
        self, gateway, eventbus, broker, account_service
    ):
        """접수 여부 미상 실패는 error_code 를 전달하고 ERROR 알림을 한 번 낸다."""
        from ante.broker.exceptions import APIError

        reason = "HTTP 503: <html>`busy_body`</html> " + "x" * 400
        broker.place_order = AsyncMock(
            side_effect=APIError(
                f"주문 접수 여부 미상 — 다시 보내지 않음: {reason}",
                status_code=503,
                error_code="order_outcome_unknown",
            )
        )
        failed: list[OrderFailedEvent] = []
        notifications: list[NotificationEvent] = []
        eventbus.subscribe(OrderFailedEvent, lambda e: failed.append(e))
        eventbus.subscribe(NotificationEvent, lambda e: notifications.append(e))

        await eventbus.publish(
            OrderApprovedEvent(
                account_id="acc-001",
                order_id="ord_with_underscore",
                bot_id="bot_a",
                strategy_id="s1",
                symbol="005930",
                side="sell",
                quantity=3.0,
                order_type="market",
                reserved_amount=0.0,
            )
        )

        assert len(failed) == 1
        assert failed[0].error_code == "order_outcome_unknown"
        assert len(notifications) == 1
        note = notifications[0]
        assert note.level == "error"
        assert note.category == "trade"
        assert note.title == "주문 접수 여부 미상"
        assert "`ord_with_underscore`" in note.message
        assert "`bot_a`" in note.message
        assert "`acc-001`" in note.message
        assert "매도 `005930` 3주" in note.message
        assert "다시 보내지 않았습니다" in note.message
        reason_line = note.message.splitlines()[-1]
        assert reason_line.startswith("사유: `")
        assert reason_line.endswith("…`")
        assert reason_line.count("`") == 2
        assert "busy_body" in reason_line
        assert len(reason_line) < 230

    async def test_order_cancel_event_with_account_id(
        self, gateway, eventbus, broker, account_service
    ):
        """OrderCancelEvent → account_id로 브로커 선택 → OrderCancelledEvent.

        #2134: 이벤트 경로도 cancel_order 를 통해 OrderTracker broker_order_id
        변환을 거친다 (내부 order_id "ord1" → broker_order_id "BRK-ord1").
        """
        received = []
        eventbus.subscribe(OrderCancelledEvent, lambda e: received.append(e))

        await eventbus.publish(
            OrderCancelEvent(
                account_id="acc-001",
                bot_id="bot1",
                strategy_id="s1",
                order_id="ord1",
                reason="test cancel",
            )
        )

        assert len(received) == 1
        assert received[0].order_id == "ord1"
        assert received[0].reason == "test cancel"
        assert received[0].account_id == "acc-001"
        account_service.get_broker.assert_called_with("acc-001")
        # broker 에는 변환된 broker_order_id 가 전달된다 (내부 order_id 아님).
        broker.cancel_order.assert_called_once_with("BRK-ord1")

    async def test_order_filled_invalidates_account_cache(
        self, gateway, eventbus, broker
    ):
        """체결 시 해당 account_id 범위 내 캐시만 무효화."""
        # acc-001 캐시
        gateway._cache.set("acc-001:balance", {"cash": 5000000}, ttl=60)
        gateway._cache.set("acc-001:positions", [], ttl=60)
        gateway._cache.set("acc-001:price:005930", 50000, ttl=60)
        # acc-002 캐시 (영향 받지 않아야 함)
        gateway._cache.set("acc-002:balance", {"cash": 3000000}, ttl=60)
        gateway._cache.set("acc-002:positions", [{"symbol": "000660"}], ttl=60)

        await eventbus.publish(
            OrderFilledEvent(
                account_id="acc-001",
                order_id="ord1",
                broker_order_id="bk1",
                bot_id="bot1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=10.0,
                price=50000.0,
                order_type="market",
            )
        )

        # acc-001 캐시 무효화 확인
        assert gateway._cache.get("acc-001:balance") is None
        assert gateway._cache.get("acc-001:positions") is None
        assert gateway._cache.get("acc-001:price:005930") is None
        # acc-002 캐시 유지 확인
        assert gateway._cache.get("acc-002:balance") == {"cash": 3000000}
        assert gateway._cache.get("acc-002:positions") == [{"symbol": "000660"}]


# ── LiveDataProvider ───────────────────────────────


class TestLiveDataProvider:
    async def test_get_current_price(self):
        """LiveDataProvider 현재가 조회."""
        mock_gateway = AsyncMock()
        mock_gateway.get_current_price = AsyncMock(return_value=50000.0)

        provider = LiveDataProvider(mock_gateway, account_id="acc-test", exchange="KRX")
        price = await provider.get_current_price("005930")
        assert price == 50000.0
        # SPLIT-3 (#1242): account_id 명시 전달
        mock_gateway.get_current_price.assert_called_once_with(
            "005930", account_id="acc-test"
        )

    async def test_get_ohlcv_delegates_to_gateway_without_store(self):
        """ParquetStore 미주입 시 gateway.get_ohlcv()를 호출한다."""
        import polars as pl

        mock_gateway = AsyncMock()
        mock_gateway.get_ohlcv = AsyncMock(return_value=[{"close": 50000.0}])
        provider = LiveDataProvider(mock_gateway, account_id="acc-test", exchange="KRX")
        result = await provider.get_ohlcv("005930")
        assert isinstance(result, pl.DataFrame)
        assert result.to_dicts() == [{"close": 50000.0}]
        mock_gateway.get_ohlcv.assert_called_once_with(
            "005930", timeframe="1d", limit=100, exchange="KRX", account_id="acc-test"
        )

    async def test_get_ohlcv_reads_from_parquet_store(self):
        """ParquetStore에 데이터가 있으면 ParquetStore에서 읽는다."""
        import polars as pl

        mock_gateway = AsyncMock()
        mock_store = MagicMock()
        df = pl.DataFrame(
            {
                "timestamp": ["2026-01-01"],
                "open": [49000.0],
                "high": [51000.0],
                "low": [48500.0],
                "close": [50000.0],
                "volume": [1000],
            }
        )
        mock_store.read = MagicMock(return_value=df)

        provider = LiveDataProvider(
            mock_gateway,
            parquet_store=mock_store,
            account_id="acc-test",
            exchange="KRX",
        )
        result = await provider.get_ohlcv("005930", timeframe="1d", limit=50)

        assert isinstance(result, pl.DataFrame)
        assert len(result) == 1
        assert result["close"][0] == 50000.0
        mock_store.read.assert_called_once_with(
            "005930", "1d", limit=50, exchange="KRX"
        )
        mock_gateway.get_ohlcv.assert_not_called()

    async def test_get_ohlcv_fallback_to_gateway_when_store_empty(self):
        """ParquetStore에 데이터가 없으면 APIGateway로 폴백한다."""
        import polars as pl

        mock_gateway = AsyncMock()
        mock_gateway.get_ohlcv = AsyncMock(return_value=[{"close": 50000.0}])
        mock_store = MagicMock()
        mock_store.read = MagicMock(return_value=pl.DataFrame())

        provider = LiveDataProvider(
            mock_gateway,
            parquet_store=mock_store,
            account_id="acc-test",
            exchange="KRX",
        )
        result = await provider.get_ohlcv("005930")

        assert isinstance(result, pl.DataFrame)
        assert result.to_dicts() == [{"close": 50000.0}]
        mock_store.read.assert_called_once()
        mock_gateway.get_ohlcv.assert_called_once()

    async def test_get_ohlcv_fallback_to_gateway_on_store_error(self):
        """ParquetStore 읽기 실패 시 APIGateway로 폴백한다."""
        import polars as pl

        mock_gateway = AsyncMock()
        mock_gateway.get_ohlcv = AsyncMock(return_value=[{"close": 50000.0}])
        mock_store = MagicMock()
        mock_store.read = MagicMock(side_effect=Exception("parquet read error"))

        provider = LiveDataProvider(
            mock_gateway,
            parquet_store=mock_store,
            account_id="acc-test",
            exchange="KRX",
        )
        result = await provider.get_ohlcv("005930")

        assert isinstance(result, pl.DataFrame)
        assert result.to_dicts() == [{"close": 50000.0}]
        mock_gateway.get_ohlcv.assert_called_once()

    async def test_get_indicator_returns_empty_when_no_ohlcv(self):
        """OHLCV 데이터 없을 때 빈 dict 반환."""
        mock_gateway = AsyncMock()
        mock_gateway.get_ohlcv = AsyncMock(return_value=[])
        provider = LiveDataProvider(mock_gateway, account_id="acc-test", exchange="KRX")
        result = await provider.get_indicator("005930", "sma")
        assert result == {}

    def test_construction_without_account_id_raises(self):
        """SPLIT-3 (#1242): account_id 가 빈 문자열이면 InvalidAccountIdError."""
        from ante.account.errors import InvalidAccountIdError

        mock_gateway = AsyncMock()
        with pytest.raises(InvalidAccountIdError):
            LiveDataProvider(mock_gateway, account_id="", exchange="KRX")

    async def test_per_bot_isolation_passes_distinct_account_ids(self):
        """SPLIT-3 (#1242): 봇별로 인스턴스를 만들면 각자의 account_id 가
        gateway 에 명시 전달되어 요청이 격리된다."""
        mock_gateway = AsyncMock()
        mock_gateway.get_current_price = AsyncMock(return_value=50000.0)

        provider_a = LiveDataProvider(mock_gateway, account_id="acc-a", exchange="KRX")
        provider_b = LiveDataProvider(mock_gateway, account_id="acc-b", exchange="KRX")

        await provider_a.get_current_price("005930")
        await provider_b.get_current_price("005930")

        calls = mock_gateway.get_current_price.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs["account_id"] == "acc-a"
        assert calls[1].kwargs["account_id"] == "acc-b"
