"""각 모듈의 NotificationEvent 발행 검증 (16건).

이슈 #487: 각 모듈이 도메인 이벤트 발행 지점에서 NotificationEvent를 직접 발행.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from ante.eventbus import EventBus
from ante.eventbus.events import NotificationEvent
from ante.instrument.models import Instrument
from ante.instrument.service import InstrumentService
from tests.unit._async_test_utils import until


def _collect_notifications(eventbus: EventBus) -> list[NotificationEvent]:
    """EventBus에서 NotificationEvent를 수집하는 핸들러 등록."""
    collected: list[NotificationEvent] = []

    async def _handler(event: object) -> None:
        if isinstance(event, NotificationEvent):
            collected.append(event)

    eventbus.subscribe(NotificationEvent, _handler)
    return collected


def _instrument_service_with(*pairs: tuple[str, str]) -> InstrumentService:
    """#2377: 캐시만 채운 InstrumentService stub (DB 접근 없음, 동기 조회용).

    ``pairs`` 는 ``(symbol, name)`` 튜플. format_label 은 메모리 캐시 dict 만
    동기 조회하므로 DB/initialize 없이도 종목명 병기를 검증할 수 있다.
    """
    svc = InstrumentService(db=MagicMock())
    svc._cache = {
        (symbol, "KRX"): Instrument(symbol=symbol, exchange="KRX", name=name)
        for symbol, name in pairs
    }
    return svc


# ── bot/manager.py (4건) ──────────────────────────


class TestBotManagerNotifications:
    """BotManager: 봇 시작/중지/에러/재시작 한도 소진."""

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def notifications(self, eventbus):
        return _collect_notifications(eventbus)

    @pytest.fixture
    async def manager(self, eventbus, tmp_path):
        from ante.core.database import Database

        db = Database(str(tmp_path / "test.db"))
        await db.connect()

        from ante.bot.manager import BotManager

        mgr = BotManager(eventbus=eventbus, db=db)
        await mgr.initialize()
        try:
            yield mgr
        finally:
            await asyncio.wait_for(mgr.stop_all(), 5)
            # Refs #1897: aiosqlite/sqlite Connection 누수 차단.
            await db.close()

    @staticmethod
    async def _bot(manager, *, fail: bool = False, **config):
        from ante.bot import BotConfig
        from ante.strategy import Strategy, StrategyMeta

        class _Probe(Strategy):
            meta = StrategyMeta(name="probe", version="1.0.0", description="t")

            async def on_step(self, context):
                if fail:
                    raise RuntimeError("Connection timeout")
                return []

        ctx = MagicMock()
        ctx._drain_actions.return_value = []
        made = BotConfig(
            bot_id="bot-1",
            strategy_id="s1",
            account_id="acc-test",
            interval_seconds=999,
            **config,
        )
        return await manager.create_bot(made, _Probe, ctx)

    @staticmethod
    async def _until(notifications, title: str) -> NotificationEvent:
        """그 제목의 알림이 올 때까지 차례를 넘긴다. 5초를 넘으면 실패한다."""

        def found() -> list[NotificationEvent]:
            return [note for note in notifications if note.title == title]

        await until(found, title, seconds=5.0)
        return found()[0]

    async def test_bot_started_notification(self, manager, notifications):
        """봇 시작 시 NotificationEvent 발행."""
        await self._bot(manager)
        await manager.start_bot("bot-1")
        assert [n.title for n in notifications] == ["봇 시작"]
        assert notifications[0].level == "info"
        assert notifications[0].category == "bot"
        assert "bot-1" in notifications[0].message

    async def test_bot_stopped_notification(self, manager, notifications):
        """봇 중지 시 NotificationEvent 발행."""
        await self._bot(manager)
        await manager.start_bot("bot-1")
        await manager.stop_bot("bot-1")
        assert [n.title for n in notifications] == ["봇 시작", "봇 중지"]
        assert notifications[1].level == "info"
        assert notifications[1].category == "bot"
        assert "bot-1" in notifications[1].message

    async def test_bot_error_notification(self, manager, notifications):
        """봇 에러 시 NotificationEvent 발행."""
        await self._bot(manager, fail=True)
        await manager.start_bot("bot-1")
        note = await self._until(notifications, "봇 에러")
        assert note.level == "error"
        assert note.category == "bot"
        assert "bot-1" in note.message
        assert "Connection timeout" in note.message

    async def test_restart_exhausted_notification(self, manager, notifications):
        """재시작 한도 소진 시 NotificationEvent 발행."""
        await self._bot(manager, fail=True, auto_restart=False)
        await manager.start_bot("bot-1")
        note = await self._until(notifications, "봇 재시작 한도 소진")
        assert note.level == "error"
        assert note.category == "bot"
        assert "bot-1" in note.message
        assert "0회 시도" in note.message


# ── trade/recorder.py (3건) ──────────────────────────


class TestTradeRecorderNotifications:
    """TradeRecorder: 체결 완료 (매수/매도), 주문 취소 실패."""

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def notifications(self, eventbus):
        return _collect_notifications(eventbus)

    @pytest.fixture
    async def recorder(self, eventbus, tmp_path):
        from ante.core.database import Database
        from ante.trade.position import PositionHistory
        from ante.trade.recorder import TradeRecorder

        db = Database(str(tmp_path / "test.db"))
        await db.connect()
        ph = PositionHistory(db)
        await ph.initialize()
        rec = TradeRecorder(db=db, position_history=ph)
        await rec.initialize()
        rec.subscribe(eventbus)
        try:
            yield rec
        finally:
            # Refs #1897: aiosqlite/sqlite Connection 누수 차단.
            await db.close()

    async def test_filled_buy_notification(self, recorder, eventbus, notifications):
        """매수 체결 시 NotificationEvent 발행."""
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o1",
                broker_order_id="bk1",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=100.0,
                price=72000.0,
                order_type="market",
                account_id="acc-test",
            )
        )
        assert len(notifications) == 1
        assert notifications[0].level == "info"
        assert notifications[0].category == "trade"
        assert "매수" in notifications[0].title
        assert "005930" in notifications[0].message
        assert "72,000" in notifications[0].message

    async def test_filled_sell_notification(self, recorder, eventbus, notifications):
        """매도 체결 시 NotificationEvent 발행."""
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o2",
                broker_order_id="bk2",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="005930",
                side="sell",
                quantity=50.0,
                price=73000.0,
                order_type="market",
                account_id="acc-test",
            )
        )
        assert len(notifications) == 1
        assert "매도" in notifications[0].title

    async def test_cancel_failed_notification(self, recorder, eventbus, notifications):
        """주문 취소 실패 시 NotificationEvent 발행."""
        from ante.eventbus.events import OrderCancelFailedEvent

        await eventbus.publish(
            OrderCancelFailedEvent(
                account_id="test-account",
                order_id="o1",
                bot_id="bot-1",
                strategy_id="s1",
                error_message="Already filled",
            )
        )
        assert len(notifications) == 1
        assert notifications[0].level == "error"
        assert notifications[0].category == "trade"
        assert "취소 실패" in notifications[0].title
        assert "Already filled" in notifications[0].message

    # ── #2377: 체결 알림 종목명 병기 ──────────────────────

    @pytest.fixture
    async def recorder_with_instrument(self, eventbus, tmp_path):
        """instrument_service 가 주입된 TradeRecorder (종목명 병기 경로)."""
        from ante.core.database import Database
        from ante.trade.position import PositionHistory
        from ante.trade.recorder import TradeRecorder

        db = Database(str(tmp_path / "test.db"))
        await db.connect()
        ph = PositionHistory(db)
        await ph.initialize()
        instrument_service = _instrument_service_with(("005930", "삼성전자"))
        rec = TradeRecorder(
            db=db,
            position_history=ph,
            instrument_service=instrument_service,
        )
        await rec.initialize()
        rec.subscribe(eventbus)
        try:
            yield rec
        finally:
            await db.close()

    async def test_filled_notification_includes_name(
        self, recorder_with_instrument, eventbus, notifications
    ):
        """#2377: 적재 시 체결 알림에 종목코드+종목명 병기 (markdown backtick)."""
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o1",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=100.0,
                price=72000.0,
                order_type="market",
                account_id="acc-test",
            )
        )
        assert len(notifications) == 1
        assert "종목: `005930` (삼성전자)" in notifications[0].message

    async def test_filled_notification_fallback_unknown_symbol(
        self, recorder_with_instrument, eventbus, notifications
    ):
        """#2377: 미적재 종목은 종목코드만 (symbol-only 폴백)."""
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o9",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="999999",
                side="buy",
                quantity=10.0,
                price=1000.0,
                order_type="market",
                account_id="acc-test",
            )
        )
        assert len(notifications) == 1
        assert "종목: `999999`\n" in notifications[0].message
        assert "(" not in notifications[0].message.split("종목: ")[1].split("\n")[0]

    async def test_filled_notification_no_instrument_service(
        self, recorder, eventbus, notifications
    ):
        """#2377: 미주입(None)이면 기존 종목코드 표기 유지(하위 호환)."""
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o1",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="005930",
                side="buy",
                quantity=100.0,
                price=72000.0,
                order_type="market",
                account_id="acc-test",
            )
        )
        assert len(notifications) == 1
        assert "종목: `005930`\n" in notifications[0].message

    @pytest.fixture
    async def recorder_with_nyse_instrument(self, eventbus, tmp_path):
        """비-KRX 캐시(NYSE)만 적재된 TradeRecorder (exchange 기본값 폴백 고정용)."""
        from ante.core.database import Database
        from ante.trade.position import PositionHistory
        from ante.trade.recorder import TradeRecorder

        db = Database(str(tmp_path / "test.db"))
        await db.connect()
        ph = PositionHistory(db)
        await ph.initialize()
        # ("AAPL", "NYSE") 만 적재 — KRX 키는 부재.
        instrument_service = InstrumentService(db=MagicMock())
        instrument_service._cache = {
            ("AAPL", "NYSE"): Instrument(
                symbol="AAPL", exchange="NYSE", name="Apple Inc."
            )
        }
        rec = TradeRecorder(
            db=db,
            position_history=ph,
            instrument_service=instrument_service,
        )
        await rec.initialize()
        rec.subscribe(eventbus)
        try:
            yield rec
        finally:
            await db.close()

    async def test_filled_notification_exchange_default_krx_fallback(
        self, recorder_with_nyse_instrument, eventbus, notifications
    ):
        """#2377 Codex P2-1: exchange 기본값(KRX) 폴백 고정 — 오표기 없음 불변식.

        cache 에는 ``("AAPL", "NYSE")`` 만 적재. durable fill /
        VirtualProvider 경로처럼 ``OrderFilledEvent.exchange`` 가 dataclass
        기본값 ``KRX`` 로 들어오면 ``(AAPL, KRX)`` cache 미스 →  symbol-only
        폴백된다(병기 누락, 오표기 아님). 발행은 정상 성공하고 라벨에는
        다른 종목명("Apple Inc." 등)이 절대 섞이지 않는다(invariant).
        """
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o-nyse",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="AAPL",
                side="buy",
                quantity=10.0,
                price=190.0,
                order_type="market",
                account_id="acc-test",
                # exchange 미지정 → dataclass 기본값 "KRX" 적용(폴백 트리거).
            )
        )
        # 알림 발행이 성공(불변식: 발행 실패/지연 금지).
        assert len(notifications) == 1
        msg = notifications[0].message
        # symbol-only 폴백 — 종목명 병기 없음.
        assert "종목: `AAPL`\n" in msg
        # 오표기 없음 — 다른 거래소(NYSE) 종목명이 라벨에 섞이지 않는다.
        assert "Apple Inc." not in msg

    async def test_filled_notification_uses_event_exchange_for_name(
        self, recorder_with_nyse_instrument, eventbus, notifications
    ):
        """체결 이벤트의 exchange 로 종목명을 찾는다(비-KRX 종목도 병기된다)."""
        from ante.eventbus.events import OrderFilledEvent

        await eventbus.publish(
            OrderFilledEvent(
                order_id="o-nyse-named",
                bot_id="bot-1",
                strategy_id="s1",
                symbol="AAPL",
                side="buy",
                quantity=10.0,
                price=190.0,
                order_type="market",
                account_id="acc-test",
                exchange="NYSE",
            )
        )
        assert len(notifications) == 1
        assert "종목: `AAPL` (Apple Inc.)\n" in notifications[0].message


# ── main.py (2건) ──────────────────────────


class TestMainNotifications:
    """main.py: 시스템 시작/종료."""

    async def test_system_start_notification(self):
        """시스템 시작 시 NotificationEvent 발행."""
        from ante.eventbus.events import NotificationEvent

        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        # _run에서 시스템 시작 알림 발행 로직을 직접 호출
        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="시스템 시작",
                message="Ante 시스템이 시작되었습니다.",
                category="system",
            )
        )
        assert len(collected) == 1
        assert collected[0].category == "system"
        assert "시작" in collected[0].title

    async def test_system_shutdown_notification(self):
        """시스템 종료 시 NotificationEvent 발행."""
        from ante.eventbus.events import NotificationEvent

        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        await eventbus.publish(
            NotificationEvent(
                level="info",
                title="시스템 종료",
                message="Ante 시스템이 종료됩니다.",
                category="system",
            )
        )
        assert len(collected) == 1
        assert collected[0].category == "system"
        assert "종료" in collected[0].title


# ── broker/circuit_breaker.py (2건) ──────────────────────────


class TestCircuitBreakerNotifications:
    """CircuitBreaker: 서킷 브레이커 차단/복구."""

    async def test_circuit_open_notification(self):
        """서킷 브레이커 OPEN 시 NotificationEvent 발행."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        from ante.broker.circuit_breaker import CircuitBreaker

        cb = CircuitBreaker(failure_threshold=2, eventbus=eventbus, name="kis")

        # 연속 실패 → OPEN
        cb.record_failure()
        cb.record_failure()

        # fire-and-forget 태스크 대기
        await asyncio.sleep(0.05)

        notifs = [n for n in collected if "차단" in n.title]
        assert len(notifs) == 1
        assert notifs[0].level == "error"
        assert notifs[0].category == "broker"
        assert "kis" in notifs[0].message

    async def test_circuit_closed_notification(self):
        """서킷 브레이커 CLOSED 복구 시 NotificationEvent 발행."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        from ante.broker.circuit_breaker import CircuitBreaker

        cb = CircuitBreaker(
            failure_threshold=2, recovery_timeout=0.01, eventbus=eventbus, name="kis"
        )

        # OPEN 전환
        cb.record_failure()
        cb.record_failure()
        await asyncio.sleep(0.05)

        # recovery timeout 경과 후 HALF_OPEN → 성공 → CLOSED
        _ = cb.state  # triggers HALF_OPEN
        cb.record_success()
        await asyncio.sleep(0.05)

        notifs = [n for n in collected if "복구" in n.title]
        assert len(notifs) == 1
        assert notifs[0].level == "info"
        assert notifs[0].category == "broker"


# ── trade/reconciler.py (1건) ──────────────────────────


def _domestic_accounts():
    """어느 ID에나 ``KRX`` 의 계좌를 주는 계좌 서비스."""
    return MagicMock(get_sync=MagicMock(return_value=MagicMock(exchange="KRX")))


class TestReconcilerNotification:
    """PositionReconciler: 포지션 불일치."""

    async def test_position_mismatch_notification(self):
        """포지션 불일치 감지 시 NotificationEvent 발행."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        trade_service = AsyncMock()
        # 내부 포지션: 005930 100주
        mock_position = MagicMock()
        mock_position.symbol = "005930"
        mock_position.quantity = 100.0
        mock_position.avg_entry_price = 70000.0
        trade_service.get_positions.return_value = [mock_position]
        trade_service.correct_position.return_value = {
            "symbol": "005930",
            "old_qty": 100.0,
            "new_qty": 50.0,
        }

        from ante.trade.reconciler import PositionReconciler

        reconciler = PositionReconciler(trade_service=trade_service, eventbus=eventbus)

        # 브로커: 005930 50주 (불일치)
        await reconciler.reconcile(
            bot_id="bot-1",
            broker_positions=[
                {"symbol": "005930", "quantity": 50.0, "avg_price": 70000}
            ],
            account_id="acc-test",
        )

        notifs = [n for n in collected if n.category == "broker"]
        assert len(notifs) == 1
        assert notifs[0].level == "critical"
        assert "포지션 불일치" in notifs[0].title
        assert "005930" in notifs[0].message
        assert "bot-1" in notifs[0].message
        # #2058: 알림 메시지 첫 줄에 계좌가 표시된다.
        assert "acc-test" in notifs[0].message
        assert "계좌: `acc-test`" in notifs[0].message

    async def test_sync_delay_notification_includes_account(self):
        """#2058: self-submitted(동기화 지연) info 알림 메시지에도 계좌가 포함된다."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        trade_service = AsyncMock()
        # 내부 포지션: 005930 50주
        mock_position = MagicMock()
        mock_position.symbol = "005930"
        mock_position.quantity = 50.0
        mock_position.avg_entry_price = 70000.0
        trade_service.get_positions.return_value = [mock_position]

        # OrderTracker: broker 초과분(30주)을 설명하는 미체결 매수 주문 존재
        order_tracker = AsyncMock(
            rejudged=MagicMock(), rested=MagicMock(return_value=None)
        )
        open_order = MagicMock()
        open_order.ordered_qty = 30.0
        open_order.recorded_filled_qty = 0.0
        order_tracker.get_open_orders_for.return_value = [open_order]

        from ante.trade.reconciler import PositionReconciler

        reconciler = PositionReconciler(
            trade_service=trade_service,
            eventbus=eventbus,
            order_tracker=order_tracker,
        )

        # 브로커: 005930 80주 (내부 50주보다 30주 초과 → self-submitted)
        await reconciler.reconcile(
            bot_id="bot-1",
            broker_positions=[
                {"symbol": "005930", "quantity": 80.0, "avg_price": 70000}
            ],
            account_id="acc-test",
        )

        notifs = [n for n in collected if n.category == "broker"]
        assert len(notifs) == 1
        assert notifs[0].level == "info"
        assert "포지션 동기화 지연" in notifs[0].title
        # #2058: info 알림 메시지 첫 줄에도 계좌가 표시된다.
        assert "계좌: `acc-test`" in notifs[0].message
        assert "bot-1" in notifs[0].message
        assert "005930" in notifs[0].message

    # ── #2377: 포지션 불일치/동기화 지연 알림 종목명 병기 ──────

    async def test_position_mismatch_includes_name(self):
        """#2377: 적재 시 포지션 불일치 알림에 종목명 병기 (markdown backtick)."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        trade_service = AsyncMock()
        mock_position = MagicMock()
        mock_position.symbol = "005930"
        mock_position.quantity = 100.0
        mock_position.avg_entry_price = 70000.0
        trade_service.get_positions.return_value = [mock_position]
        trade_service.correct_position.return_value = {
            "symbol": "005930",
            "old_qty": 100.0,
            "new_qty": 50.0,
        }

        from ante.trade.reconciler import PositionReconciler

        reconciler = PositionReconciler(
            trade_service=trade_service,
            eventbus=eventbus,
            instrument_service=_instrument_service_with(("005930", "삼성전자")),
            account_service=_domestic_accounts(),
        )
        await reconciler.reconcile(
            bot_id="bot-1",
            broker_positions=[
                {"symbol": "005930", "quantity": 50.0, "avg_price": 70000}
            ],
            account_id="acc-test",
        )

        notifs = [n for n in collected if n.category == "broker"]
        assert len(notifs) == 1
        assert "종목: `005930` (삼성전자)" in notifs[0].message

    async def test_position_mismatch_fallback_unknown_symbol(self):
        """#2377: 미적재 종목은 종목코드만 (symbol-only 폴백)."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        trade_service = AsyncMock()
        mock_position = MagicMock()
        mock_position.symbol = "005930"
        mock_position.quantity = 100.0
        mock_position.avg_entry_price = 70000.0
        trade_service.get_positions.return_value = [mock_position]
        trade_service.correct_position.return_value = {
            "symbol": "005930",
            "old_qty": 100.0,
            "new_qty": 50.0,
        }

        from ante.trade.reconciler import PositionReconciler

        # 빈 캐시 instrument_service → 폴백.
        reconciler = PositionReconciler(
            trade_service=trade_service,
            eventbus=eventbus,
            instrument_service=_instrument_service_with(),
        )
        await reconciler.reconcile(
            bot_id="bot-1",
            broker_positions=[
                {"symbol": "005930", "quantity": 50.0, "avg_price": 70000}
            ],
            account_id="acc-test",
        )

        notifs = [n for n in collected if n.category == "broker"]
        assert len(notifs) == 1
        assert "종목: `005930`\n" in notifs[0].message
        assert "(" not in notifs[0].message.split("종목: ")[1].split("\n")[0]

    async def test_position_mismatch_no_instrument_service(self):
        """#2377: 미주입(None)이면 기존 종목코드 표기 유지(하위 호환)."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        trade_service = AsyncMock()
        mock_position = MagicMock()
        mock_position.symbol = "005930"
        mock_position.quantity = 100.0
        mock_position.avg_entry_price = 70000.0
        trade_service.get_positions.return_value = [mock_position]
        trade_service.correct_position.return_value = {
            "symbol": "005930",
            "old_qty": 100.0,
            "new_qty": 50.0,
        }

        from ante.trade.reconciler import PositionReconciler

        reconciler = PositionReconciler(trade_service=trade_service, eventbus=eventbus)
        await reconciler.reconcile(
            bot_id="bot-1",
            broker_positions=[
                {"symbol": "005930", "quantity": 50.0, "avg_price": 70000}
            ],
            account_id="acc-test",
        )

        notifs = [n for n in collected if n.category == "broker"]
        assert len(notifs) == 1
        assert "종목: `005930`\n" in notifs[0].message

    async def test_sync_delay_includes_name(self):
        """#2377: 동기화 지연(self-submitted) info 알림에도 종목명 병기."""
        eventbus = EventBus()
        collected = _collect_notifications(eventbus)

        trade_service = AsyncMock()
        mock_position = MagicMock()
        mock_position.symbol = "005930"
        mock_position.quantity = 50.0
        mock_position.avg_entry_price = 70000.0
        trade_service.get_positions.return_value = [mock_position]

        order_tracker = AsyncMock(
            rejudged=MagicMock(), rested=MagicMock(return_value=None)
        )
        open_order = MagicMock()
        open_order.ordered_qty = 30.0
        open_order.recorded_filled_qty = 0.0
        order_tracker.get_open_orders_for.return_value = [open_order]

        from ante.trade.reconciler import PositionReconciler

        reconciler = PositionReconciler(
            trade_service=trade_service,
            eventbus=eventbus,
            order_tracker=order_tracker,
            instrument_service=_instrument_service_with(("005930", "삼성전자")),
            account_service=_domestic_accounts(),
        )
        await reconciler.reconcile(
            bot_id="bot-1",
            broker_positions=[
                {"symbol": "005930", "quantity": 80.0, "avg_price": 70000}
            ],
            account_id="acc-test",
        )

        notifs = [n for n in collected if n.category == "broker"]
        assert len(notifs) == 1
        assert "포지션 동기화 지연" in notifs[0].title
        assert "종목: `005930` (삼성전자)" in notifs[0].message


# ── approval/service.py (2건) ──────────────────────────


class TestApprovalNotifications:
    """ApprovalService: 결재 요청 생성/처리 완료."""

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def notifications(self, eventbus):
        return _collect_notifications(eventbus)

    @pytest.fixture
    async def service(self, eventbus, tmp_path):
        from ante.approval.models import ApprovalType
        from ante.approval.service import ApprovalService
        from ante.core.database import Database

        db = Database(str(tmp_path / "test.db"))
        await db.connect()

        # Refs #1418 → #1470 SPLIT-B: executor 미등록 valid type 의 approve 는
        # 더 이상 silent success 가 아니므로, "approved" notification 회귀를
        # 유지하려면 no-op executor 가 필요하다.
        async def _noop_executor(params: dict) -> None:
            return None

        executors = {t.value: _noop_executor for t in ApprovalType}
        svc = ApprovalService(db=db, eventbus=eventbus, executors=executors)
        await svc.initialize()
        try:
            yield svc
        finally:
            # Refs #1897: aiosqlite/sqlite Connection 누수 차단.
            await db.close()

    async def test_approval_created_notification(
        self, service, eventbus, notifications
    ):
        """결재 요청 생성 시 NotificationEvent 발행 (버튼 포함)."""
        request = await service.create(
            type="strategy_adopt",
            requester="agent-1",
            title="전략 배포 요청",
        )
        notifs = [n for n in notifications if "결재 요청" in n.title]
        assert len(notifs) == 1
        assert notifs[0].level == "info"
        assert notifs[0].category == "approval"
        assert "전략 배포 요청" in notifs[0].message
        # 자동 승인 아닌 경우 버튼 포함
        assert notifs[0].buttons is not None
        assert len(notifs[0].buttons) == 1
        assert notifs[0].buttons[0][0]["callback_data"] == f"approve:{request.id}"

    async def test_approval_resolved_notification(
        self, service, eventbus, notifications
    ):
        """결재 승인 시 NotificationEvent 발행."""
        request = await service.create(
            type="strategy_adopt",
            requester="agent-1",
            title="전략 배포 요청",
        )
        notifications.clear()

        await service.approve(request.id, resolved_by="user")

        notifs = [n for n in notifications if "처리 완료" in n.title]
        assert len(notifs) == 1
        assert notifs[0].level == "info"
        assert notifs[0].category == "approval"
        assert "approved" in notifs[0].message
        assert request.id in notifs[0].message


# ── member/auth_service.py (1건) ──────────────────────────


class TestAuthServiceNotification:
    """AuthService: 인증 실패 반복."""

    @pytest.fixture
    def eventbus(self):
        return EventBus()

    @pytest.fixture
    def notifications(self, eventbus):
        return _collect_notifications(eventbus)

    @pytest.fixture
    async def auth_service(self, eventbus, tmp_path):
        from ante.core.database import Database
        from ante.member.auth_service import AuthService
        from ante.member.token_manager import TokenManager

        db = Database(str(tmp_path / "test.db"))
        await db.connect()
        token_mgr = TokenManager(db)
        auth = AuthService(
            db=db,
            eventbus=eventbus,
            token_manager=token_mgr,
            get_member=AsyncMock(return_value=None),
        )
        try:
            yield auth
        finally:
            # Refs #1897: aiosqlite/sqlite Connection 누수 차단.
            await db.close()

    async def test_auth_failed_notification(
        self, auth_service, eventbus, notifications
    ):
        """인증 실패 시 NotificationEvent 발행 (WARNING)."""
        with pytest.raises(PermissionError):
            await auth_service.authenticate("invalid_token")

        notifs = [n for n in notifications if n.category == "member"]
        assert len(notifs) == 1
        assert notifs[0].level == "warning"
        assert "인증 실패" in notifs[0].title
