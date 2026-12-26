"""StreamIntegration — KISStreamClient와 APIGateway 실시간 시세 연동."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from ante.broker.circuit_breaker import cb_exempt
from ante.core import clock
from ante.core.price import is_valid_price
from ante.eventbus.events import NotificationEvent

if TYPE_CHECKING:
    from ante.broker.kis_stream import KISStreamClient
    from ante.eventbus.bus import EventBus
    from ante.gateway.cache import ResponseCache
    from ante.gateway.gateway import APIGateway
    from ante.gateway.stop_order import StopOrderManager
    from ante.trade.fill_applier import FillApplier

logger = logging.getLogger(__name__)

DEFAULT_FALLBACK_POLL_INTERVAL = 5.0

DEFAULT_SYNC_INTERVAL = 10.0

RECOVERY_HOLD_SECONDS = 60.0

_KST = timezone(timedelta(hours=9))


def _downtime_text(downtime: timedelta) -> str:
    """끊겨 있던 시간을 큰 단위부터 둘까지 적는다(0인 둘째 단위는 뺀다)."""
    rest = int(downtime.total_seconds())
    if rest < 1:
        return "1초 미만"
    counts = []
    for unit, size in (("일", 86400), ("시간", 3600), ("분", 60), ("초", 1)):
        count, rest = divmod(rest, size)
        counts.append((count, unit))
    first = next(i for i, (count, _) in enumerate(counts) if count)
    return " ".join(f"{n}{unit}" for n, unit in counts[first : first + 2] if n)


class StreamIntegration:
    """KISStreamClient ↔ APIGateway 실시간 시세 연동 관리자.

    - 시세 콜백: cache.set + stop_order.on_price_update
    - 체결 통보: 구독하지 않고 처리기도 등록하지 않는다(체결은 백스톱 폴)
    - 활성 스탑 주문 종목 구독/해제: 봇 이벤트·스탑 주문 이벤트·주기마다
    - 스트림 해제 시 REST 폴백
    """

    def __init__(
        self,
        stream_client: KISStreamClient,
        cache: ResponseCache,
        eventbus: EventBus,
        *,
        account_id: str,
        stop_order_manager: StopOrderManager | None = None,
        gateway: APIGateway | None = None,
        fill_applier: FillApplier | None = None,
        fallback_poll_interval: float = DEFAULT_FALLBACK_POLL_INTERVAL,
        sync_interval: float = DEFAULT_SYNC_INTERVAL,
        down_since: datetime | None = None,
    ) -> None:
        """``down_since``는 연동이 서기 전에 「연결 실패」를 알린 시각이다."""
        from ante.account.scoping import require_account_id

        require_account_id(account_id, context="stream_integration.__init__")

        self._stream = stream_client
        self._cache = cache
        self._eventbus = eventbus
        self._account_id = account_id
        self._stop_order_manager = stop_order_manager
        self._gateway = gateway
        self._fill_applier = fill_applier
        self._fallback_poll_interval = fallback_poll_interval
        self._sync_interval = sync_interval

        self._running = False
        self._fallback_task: asyncio.Task[None] | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._sync_lock = asyncio.Lock()
        self._event_sync_tasks: set[asyncio.Task[None]] = set()
        self._fallback_active = False
        self._invalid_price_warned = False
        self._outage_notified = False
        self._outage_since = down_since
        self._down_since = down_since
        self._downtime = timedelta()
        self._reconnected: tuple[datetime, float] | None = None
        self._inflight_updates: set[asyncio.Task[None]] = set()

    @property
    def is_stream_connected(self) -> bool:
        """스트림 연결 상태."""
        return self._stream.is_connected

    @property
    def is_fallback_active(self) -> bool:
        """REST 폴링 폴백 활성 여부."""
        return self._fallback_active

    async def start(self) -> None:
        """연동 시작: 콜백 등록 → 스트림 연결 → 구독 동기화 시작."""
        if self._running:
            return

        self._running = True
        started = False
        connected = False
        try:
            self._stream.on_price(self._on_price)
            for event_type, handler in self._event_handlers():
                self._eventbus.subscribe(event_type, handler)

            await self._stream.connect()
            connected = True

            self._sync_task = asyncio.create_task(
                self._subscription_sync_loop(),
                name="stream-subscription-sync",
            )
            started = True
        finally:
            if not started:
                self._running = False
                self._unsubscribe_handlers()
                if connected:
                    await self._stream.disconnect()

        logger.info("StreamIntegration 시작 (account=%s)", self._account_id)

    def _event_handlers(self) -> list[tuple[type[Any], Any]]:
        """이 연동이 이벤트 버스에 거는 (이벤트 종류, 처리기) 목록."""
        from ante.eventbus.events import (
            BotStartedEvent,
            BotStoppedEvent,
            StopOrderExpiredEvent,
            StopOrderRegisteredEvent,
            StopOrderTriggeredEvent,
            StreamConnectedEvent,
            StreamDisconnectedEvent,
        )

        return [
            (StreamConnectedEvent, self._on_stream_connected),
            (StreamDisconnectedEvent, self._on_stream_disconnected),
            (BotStartedEvent, self._on_bot_changed),
            (BotStoppedEvent, self._on_bot_changed),
            (StopOrderRegisteredEvent, self._on_stop_order_changed),
            (StopOrderTriggeredEvent, self._on_stop_order_changed),
            (StopOrderExpiredEvent, self._on_stop_order_changed),
        ]

    def _unsubscribe_handlers(self) -> None:
        """``_event_handlers`` 의 처리기를 이벤트 버스에서 모두 푼다."""
        for event_type, handler in self._event_handlers():
            self._eventbus.unsubscribe(event_type, handler)

    async def stop(self) -> None:
        """연동 중지: 처리기 해제 → 폴백 중지 → 동기화 중지 → 스트림 해제."""
        if not self._running:
            return

        self._running = False
        self._unsubscribe_handlers()

        await self._stop_fallback()
        if self._inflight_updates:
            await asyncio.gather(*list(self._inflight_updates), return_exceptions=True)

        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()
            try:
                await self._sync_task
            except asyncio.CancelledError:
                pass
            self._sync_task = None

        pending = list(self._event_sync_tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._event_sync_tasks.clear()

        await self._stream.disconnect()

        logger.info("StreamIntegration 중지 (account=%s)", self._account_id)

    async def _on_price(self, symbol: str, price: float) -> None:
        """실시간 시세 수신 콜백."""
        if not self._usable_price(symbol, price):
            return
        cache_key = f"{self._account_id}:price:{symbol}"
        self._cache.set(cache_key, price, ttl=5)

        if self._stop_order_manager:
            try:
                await self._stop_order_manager.on_price_update(
                    symbol,
                    price,
                    account_id=self._account_id,
                    is_exchange_tick=True,
                )
            except Exception:
                logger.exception(
                    "StopOrderManager 시세 전달 오류: %s (account=%s)",
                    symbol,
                    self._account_id,
                )

    def _usable_price(self, symbol: str, price: float) -> bool:
        """``price`` 가 유효하면 참, 아니면 연동마다 처음 한 번만 경고하고 거짓."""
        if is_valid_price(price):
            return True
        level = logging.DEBUG if self._invalid_price_warned else logging.WARNING
        self._invalid_price_warned = True
        logger.log(
            level,
            "유효하지 않은 시세를 버린다: %r %r (account=%s)",
            symbol[:80],
            price,
            self._account_id,
        )
        return False

    async def _on_execution(self, execution: dict[str, Any]) -> None:
        """실시간 체결 통보 콜백 (빠른 경로)."""
        from ante.broker.fill_scheduler import business_date_kst

        symbol = execution.get("symbol", "")
        account_id = execution.get("account_id", "") or self._account_id

        if account_id:
            self._cache.invalidate(f"{account_id}:balance")
            self._cache.invalidate(f"{account_id}:positions")
            if symbol:
                self._cache.invalidate(f"{account_id}:price:{symbol}")

        if not account_id:
            logger.warning(
                "체결 통보에 account_id가 없어 FillApplier 라우팅을 skip합니다: "
                "symbol=%s order_id=%s side=%s (account=%s)",
                symbol,
                execution.get("order_id", ""),
                execution.get("side", ""),
                account_id,
            )
            return

        if self._fill_applier is None:
            logger.debug(
                "FillApplier 미설정 — 스트림 체결은 백스톱 폴이 복구: "
                "%s %s (account=%s)",
                symbol,
                execution.get("order_id", ""),
                account_id,
            )
            return

        broker_order_id = str(execution.get("order_id", ""))
        increment = float(execution.get("quantity", 0.0) or 0.0)
        avg_price = float(execution.get("price", 0.0) or 0.0)
        if not broker_order_id or increment <= 0:
            return

        ts = execution.get("timestamp")
        submitted_date = (
            business_date_kst(ts) if isinstance(ts, datetime) else business_date_kst()
        )
        try:
            await self._fill_applier.apply_stream_increment(
                account_id=account_id,
                broker_order_id=broker_order_id,
                increment=increment,
                avg_price=avg_price,
                submitted_date=submitted_date,
            )
        except Exception:
            logger.exception(
                "스트림 체결 FillApplier 라우팅 실패: %s %s (account=%s)",
                symbol,
                broker_order_id,
                account_id,
            )

        logger.debug(
            "체결 통보 처리: %s %s (account=%s)",
            symbol,
            execution.get("side", ""),
            account_id,
        )

    async def _on_stream_connected(self, event: object) -> None:
        """자기 계좌(``self._account_id``)의 스트림 연결 성공 시 폴백 중지."""
        event_account_id = getattr(event, "account_id", "")
        if event_account_id != self._account_id:
            return
        if self._down_since is not None:
            now = clock.now(_KST)
            self._downtime += now - self._down_since
            self._down_since = None
            self._reconnected = (now, clock.monotonic())
        was_active = self._fallback_active
        await self._stop_fallback()
        if was_active:
            logger.info(
                "스트림 연결됨 — REST 폴링 폴백 중지 (account=%s)", self._account_id
            )
        else:
            logger.info("스트림 연결됨 (account=%s)", self._account_id)

    async def _on_stream_disconnected(self, event: object) -> None:
        """자기 계좌의 스트림 연결 해제 시 REST 폴링 폴백 시작(``_running`` 일 때만)."""
        if not self._running:
            return
        event_account_id = getattr(event, "account_id", "")
        if event_account_id != self._account_id:
            return
        self._reconnected = None
        now = clock.now(_KST)
        if self._down_since is None:
            self._down_since = now
        if self._outage_since is None:
            self._outage_since = now
        was_active = self._fallback_active
        await self._start_fallback()
        if was_active:
            logger.warning(
                "스트림 연결 해제 — REST 폴링 폴백 계속 (account=%s)", self._account_id
            )
        elif self._fallback_active:
            logger.warning(
                "스트림 연결 해제 — REST 폴링 폴백 시작 (account=%s)", self._account_id
            )
        else:
            logger.warning(
                "스트림 연결 해제 — APIGateway 미설정으로 REST 폴링 폴백 없음, "
                "재연결까지 스탑 주문 시세 없음 (account=%s)",
                self._account_id,
            )
        await self._notify_outage(now)

    async def _notify_outage(self, at: datetime) -> None:
        """끊김의 한 구간에 한 번 「실시간 시세 끊김」 알림을 낸다."""
        if self._outage_notified:
            return
        self._outage_notified = True
        lead = (
            f"계좌 {self._account_id}의 실시간 시세 연결이 {at:%H:%M:%S}에 끊겼습니다."
        )
        if self._gateway is None:
            impact = "다시 연결될 때까지 이 계좌의 스탑 주문은 발동하지 않습니다."
        else:
            impact = (
                "다시 연결될 때까지, 오늘 거래가 확인된 세션에서는 REST 조회로 "
                "스탑 주문의 가격을 확인합니다."
            )
        await self._eventbus.publish(
            NotificationEvent(
                level="warning",
                title="실시간 시세 끊김",
                message=(
                    f"{lead} {impact} 다시 연결돼 1분 이상 유지되면 복구를 알립니다."
                ),
                category="system",
            )
        )

    def _take_recovery(self) -> str | None:
        """다시 연결된 접속이 60초 유지됐으면 구간을 비우고 복구의 본문을 돌려준다."""
        if not self._running or self._outage_since is None or self._reconnected is None:
            return None
        up, held_from = self._reconnected
        if clock.monotonic() - held_from < RECOVERY_HOLD_SECONDS:
            return None
        down = self._outage_since.astimezone(_KST)
        form = "%H:%M:%S" if down.date() == up.date() else "%m-%d %H:%M:%S"
        downtime = _downtime_text(self._downtime)
        self._outage_notified = False
        self._outage_since = None
        self._downtime = timedelta()
        self._reconnected = None
        return (
            f"계좌 {self._account_id}의 실시간 시세가 {down:{form}}에 끊긴 뒤 "
            f"{up:{form}}에 다시 연결돼 1분 이상 유지되고 있습니다. "
            f"끊겨 있던 시간은 모두 {downtime}입니다."
        )

    async def _notify_recovery(self) -> None:
        """복구로 판정되면 「실시간 시세 복구」 알림을 낸다."""
        message = self._take_recovery()
        if message is None:
            return
        await self._eventbus.publish(
            NotificationEvent(
                level="info",
                title="실시간 시세 복구",
                message=message,
                category="system",
            )
        )

    async def _start_fallback(self) -> None:
        """REST 폴링 폴백 시작."""
        if self._fallback_active:
            return
        if not self._gateway:
            return

        self._fallback_active = True
        self._fallback_task = asyncio.create_task(
            self._fallback_poll_loop(),
            name="stream-fallback-poll",
        )

    async def _stop_fallback(self) -> None:
        """REST 폴링 폴백 중지."""
        self._fallback_active = False
        if self._fallback_task and not self._fallback_task.done():
            self._fallback_task.cancel()
            try:
                await self._fallback_task
            except asyncio.CancelledError:
                pass
            self._fallback_task = None

    async def _fallback_poll_loop(self) -> None:
        """스트림 해제 시 REST API로 시세 폴링."""
        if self._gateway is None:
            return
        gateway = self._gateway
        while self._fallback_active and self._running:
            try:
                symbols = self._fallback_symbols()
                for symbol in symbols:
                    if not self._fallback_active or not self._running:
                        return
                    try:
                        token = cb_exempt.set(True)
                        try:
                            price = await gateway.get_current_price(
                                symbol, account_id=self._account_id
                            )
                        finally:
                            cb_exempt.reset(token)
                        if not self._usable_price(symbol, price):
                            continue
                        cache_key = f"{self._account_id}:price:{symbol}"
                        self._cache.set(cache_key, price, ttl=5)
                        await self._shielded_update(symbol, price)
                    except Exception:
                        logger.warning(
                            "REST 폴링 실패: %s (account=%s)",
                            symbol,
                            self._account_id,
                            exc_info=True,
                        )

                await asyncio.sleep(self._fallback_poll_interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "REST 폴링 폴백 루프 오류 (account=%s)", self._account_id
                )
                await asyncio.sleep(self._fallback_poll_interval)

    def _fallback_symbols(self) -> set[str]:
        """폴링의 대상: 지금 세션 안이고 오늘 확인된 세션의 자기 계좌 스탑의 종목."""
        if self._stop_order_manager is None:
            return set()
        return self._stop_order_manager.fallback_poll_symbols(self._account_id)

    async def _shielded_update(self, symbol: str, price: float) -> None:
        """폴링의 가격을 스탑 주문에 넘기는 호출을 취소에서 지킨다."""
        if self._stop_order_manager is None:
            return
        inner = asyncio.ensure_future(
            self._stop_order_manager.on_price_update(
                symbol, price, account_id=self._account_id, is_exchange_tick=False
            )
        )
        self._inflight_updates.add(inner)
        try:
            await asyncio.shield(inner)
        finally:
            if inner.done():
                self._inflight_updates.discard(inner)
            else:
                inner.add_done_callback(self._inflight_updates.discard)

    async def _on_bot_changed(self, event: object) -> None:
        """봇 시작/종료 시 종목 구독 즉시 동기화."""
        await self._sync_subscriptions()

    async def _on_stop_order_changed(self, event: object) -> None:
        """자기 계좌의 스탑 주문 등록·발동·만료 시 동기화 작업만 띄우고 돌아간다."""
        if not self._running or getattr(event, "account_id", "") != self._account_id:
            return
        task = asyncio.create_task(
            self._run_event_sync(), name="stream-subscription-event-sync"
        )
        self._event_sync_tasks.add(task)
        task.add_done_callback(self._event_sync_tasks.discard)

    async def _run_event_sync(self) -> None:
        """이벤트로 띄운 동기화 한 번 — 예외는 로그로 남긴다."""
        try:
            await self._sync_subscriptions()
        except Exception:
            logger.exception(
                "스탑 주문 이벤트의 종목 구독 동기화 오류 (account=%s)",
                self._account_id,
            )

    async def _subscription_sync_loop(self) -> None:
        """주기마다 복구를 판정하고, 활성 스탑 주문 종목과 스트림 구독을 맞춘다."""
        while self._running:
            try:
                await asyncio.sleep(self._sync_interval)
                await self._notify_recovery()
                await self._sync_subscriptions()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("종목 구독 동기화 오류 (account=%s)", self._account_id)

    async def _sync_subscriptions(self) -> None:
        """활성 스탑 주문 종목을 스트림에 구독/해제(한 번에 하나씩)."""
        async with self._sync_lock:
            desired = self._get_monitored_symbols()
            current = self._stream.subscribed_symbols

            to_subscribe = desired - current
            to_unsubscribe = current - desired

            for symbol in to_subscribe:
                success = await self._stream.subscribe(symbol)
                if success:
                    logger.debug(
                        "종목 구독 추가: %s (account=%s)", symbol, self._account_id
                    )

            for symbol in to_unsubscribe:
                await self._stream.unsubscribe(symbol)
                logger.debug(
                    "종목 구독 해제: %s (account=%s)", symbol, self._account_id
                )

    def _get_monitored_symbols(self) -> set[str]:
        """자기 계좌의 활성 스탑 주문 종목 수집."""
        symbols: set[str] = set()

        if self._stop_order_manager:
            for order in self._stop_order_manager.active_orders:
                if order.account_id == self._account_id:
                    symbols.add(order.symbol)

        return symbols
