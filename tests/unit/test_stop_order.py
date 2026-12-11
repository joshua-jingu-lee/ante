"""StopOrderManager 단위 테스트."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, tzinfo
from unittest.mock import AsyncMock, MagicMock, patch  # noqa: F811

import pytest

from ante.core import clock
from ante.eventbus.events import (
    OrderRequestEvent,
    StopOrderExpiredEvent,
    StopOrderRegisteredEvent,
    StopOrderTriggeredEvent,
)
from ante.gateway.stop_order import StopOrderManager


@pytest.fixture
def eventbus() -> MagicMock:
    """EventBus mock."""
    bus = MagicMock()
    bus.publish = AsyncMock()
    return bus


@pytest.fixture
def manager(eventbus: MagicMock) -> StopOrderManager:
    """StopOrderManager 인스턴스."""
    return StopOrderManager(eventbus)


class TestRegister:
    """스탑 주문 등록 테스트."""

    async def test_register_stop_order(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """스탑 주문 등록."""
        manager.start()
        stop_id = await manager.register(
            order_id="ord-001",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        assert stop_id.startswith("stop-")
        assert len(manager.active_orders) == 1
        assert "005930" in manager.monitored_symbols

        # 이벤트 발행 확인
        eventbus.publish.assert_called_once()
        event = eventbus.publish.call_args[0][0]
        assert isinstance(event, StopOrderRegisteredEvent)
        assert event.stop_price == 49000.0

    async def test_register_stop_limit_order(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """스탑 리밋 주문 등록."""
        manager.start()
        stop_id = await manager.register(
            order_id="ord-002",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="buy",
            quantity=5.0,
            order_type="stop_limit",
            stop_price=51000.0,
            limit_price=51500.0,
            account_id="acc-test",
        )

        order = manager.get_order(stop_id)
        assert order is not None
        assert order.order_type == "stop_limit"
        assert order.limit_price == 51500.0


class TestTrigger:
    """트리거 판단 테스트."""

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_sell_stop_triggered(
        self, _mock_session: MagicMock, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """매도 스탑: 현재가 <= stop_price 시 트리거."""
        manager.start()

        await manager.register(
            order_id="ord-001",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        eventbus.publish.reset_mock()

        # 가격이 stop_price 이하로 하락
        await manager.on_price_update("005930", 48500.0, account_id="acc-test")

        # StopOrderTriggeredEvent + OrderRequestEvent 발행
        assert eventbus.publish.call_count == 2

        triggered_event = eventbus.publish.call_args_list[0][0][0]
        assert isinstance(triggered_event, StopOrderTriggeredEvent)
        assert triggered_event.trigger_price == 48500.0
        assert triggered_event.converted_order_type == "market"

        order_event = eventbus.publish.call_args_list[1][0][0]
        assert isinstance(order_event, OrderRequestEvent)
        assert order_event.order_type == "market"
        assert order_event.side == "sell"

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_buy_stop_triggered(
        self, _mock_session: MagicMock, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """매수 스탑: 현재가 >= stop_price 시 트리거."""
        manager.start()

        await manager.register(
            order_id="ord-002",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=51000.0,
            account_id="acc-test",
        )

        eventbus.publish.reset_mock()
        await manager.on_price_update("005930", 51500.0, account_id="acc-test")

        assert eventbus.publish.call_count == 2
        triggered_event = eventbus.publish.call_args_list[0][0][0]
        assert isinstance(triggered_event, StopOrderTriggeredEvent)

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_stop_limit_converts_to_limit(
        self, _mock_session: MagicMock, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """stop_limit → limit 변환."""
        manager.start()

        await manager.register(
            order_id="ord-003",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="buy",
            quantity=5.0,
            order_type="stop_limit",
            stop_price=51000.0,
            limit_price=51500.0,
            account_id="acc-test",
        )

        eventbus.publish.reset_mock()
        await manager.on_price_update("005930", 51000.0, account_id="acc-test")

        order_event = eventbus.publish.call_args_list[1][0][0]
        assert isinstance(order_event, OrderRequestEvent)
        assert order_event.order_type == "limit"
        assert order_event.price == 51500.0

    async def test_not_triggered_below_threshold(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """트리거 조건 미충족 시 주문 유지."""
        manager.start()

        await manager.register(
            order_id="ord-004",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        eventbus.publish.reset_mock()
        await manager.on_price_update(
            "005930", 50000.0, account_id="acc-test"
        )  # > stop_price

        # 트리거 안 됨
        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 1

    async def test_different_symbol_ignored(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """다른 종목 시세는 무시."""
        manager.start()

        await manager.register(
            order_id="ord-005",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        eventbus.publish.reset_mock()
        await manager.on_price_update("000660", 48000.0, account_id="acc-test")

        assert eventbus.publish.call_count == 0

    async def test_not_running_ignores_price(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """매니저 정지 상태(_running=False)에서 시세 무시.

        #2405 (attempt2 P2): register 는 stopped 상태에서 raise 하므로(silent
        loss 제거), 먼저 start→등록 후 _running 을 False 로 내려 on_price_update
        의 정지 가드를 검증한다.
        """
        manager.start()
        stop_id = await manager.register(
            order_id="ord-006",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        # 등록 후 정지 상태로 전환(stop() 은 만료 이벤트를 내므로 직접 플래그만 내림).
        manager._running = False
        eventbus.publish.reset_mock()
        await manager.on_price_update("005930", 48000.0, account_id="acc-test")

        # running=False이므로 무시(트리거·세션 멤버십 마킹 모두 없음)
        assert eventbus.publish.call_count == 0
        order = manager.get_order(stop_id)
        assert order is not None
        assert order.entered_session is False


class TestCancel:
    """스탑 주문 취소 테스트."""

    async def test_cancel_active_order(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """활성 주문 취소."""
        manager.start()
        stop_id = await manager.register(
            order_id="ord-001",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        result = manager.cancel(stop_id)
        assert result is True
        assert len(manager.active_orders) == 0

    async def test_cancel_nonexistent(self, manager: StopOrderManager) -> None:
        """존재하지 않는 주문 취소."""
        result = manager.cancel("stop-nonexistent")
        assert result is False


class TestExpiry:
    """세션 종료 만료 테스트."""

    async def test_stop_expires_all_on_stop(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """매니저 중지 시 모든 주문 만료."""
        manager.start()

        await manager.register(
            order_id="ord-001",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )

        eventbus.publish.reset_mock()
        await manager.stop()

        # StopOrderExpiredEvent 발행
        assert eventbus.publish.call_count == 1
        event = eventbus.publish.call_args[0][0]
        assert isinstance(event, StopOrderExpiredEvent)
        assert event.reason == "manager_stopped"


class TestSessionExpiryA2:
    """#2405 (A2): 자신의 세션에 진입했던 미트리거 주문만 session_ended 로 만료된다.

    #2405 (attempt3 P1/P2): 멤버십을 per-order ``StopOrder.entered_session`` 으로
    추적한다. ``on_price_update`` 가 틱의 종목·계좌와 **무관하게(market-wide)** 그
    시점 in-session 인 **모든** active 주문을 마킹하므로, 거래일에 한 종목이라도
    틱이 흐르면 그 세션의 무틱 종목까지 멤버십을 얻어 함께 만료된다. ``_expire_order``
    가 만료 주문을 ``active_orders`` 에서 소비하므로 별도 reset 이 없다. 휴장일
    (전종목 무틱)에는 어떤 주문도 마킹되지 않아 사전 등록분이 보존된다. 시간
    의존은 ``_is_session_type_active_now`` patch 로 결정화한다(``_is_in_session``
    이 이 헬퍼에 위임하므로 한 번의 patch 로 일관 제어).
    """

    async def test_entered_then_left_session_expires(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """거래일 정상: in-session 틱으로 멤버십을 얻은 뒤 세션 종료 시 만료된다."""
        manager.start()

        # 세션 안에서 등록 + in-session 틱 → order.entered_session=True.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-in",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )

            order = manager.get_order(stop_id)
            assert order is not None
            # register 시점엔 세션 멤버십 미마킹.
            assert order.entered_session is False

            # in-session 틱(트리거 조건 미달 가격) → 세션 멤버십 마킹.
            eventbus.publish.reset_mock()
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            assert order.entered_session is True
            # 트리거 조건 미달이라 이벤트 미발행.
            assert eventbus.publish.call_count == 0

        eventbus.publish.reset_mock()

        # 세션 종료 후 sweep → 멤버십이 있었으므로 만료.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert eventbus.publish.call_count == 1
        event = eventbus.publish.call_args[0][0]
        assert isinstance(event, StopOrderExpiredEvent)
        assert event.reason == "session_ended"
        assert len(manager.active_orders) == 0

    async def test_never_entered_session_not_expired(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """세션 멤버십 없는(장 전 등록·무틱) 주문은 만료 안 됨(A1 회귀 방지)."""
        manager.start()

        # 세션 밖에서 등록, 틱 없음 → entered_session=False 유지.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            stop_id = await manager.register(
                order_id="ord-pre",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )

            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is False

            eventbus.publish.reset_mock()
            await manager.check_session_expiry()

        # 세션에 한 번도 진입 안 했으므로 만료 안 됨.
        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 1

    async def test_holiday_no_tick_pre_registered_not_expired(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 휴장일 안전: 무틱이면 사전 등록 stop 이 만료되지 않는다.

        시나리오: 사전 등록 후 ``on_price_update`` 를 **호출하지 않고**(무틱),
        out-of-session 시각이 아니라 **in-session 시각**(주말·공휴일의 '시장
        시간대')에 sweep 을 돌린다. 틱이 없었으므로 entered_session=False →
        sweep 비만료. (시각만으로 마킹하던 옛 설계라면 여기서 마킹돼 다음 세션
        종료에 오만료됐다 — 월요일 개장 전 사망.)
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            stop_id = await manager.register(
                order_id="ord-holiday",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )

        order = manager.get_order(stop_id)
        assert order is not None
        assert order.entered_session is False

        eventbus.publish.reset_mock()

        # 휴장일 '시장 시간대' sweep: 시각상 in-session 이지만 무틱 → 미마킹.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            await manager.check_session_expiry()
        assert order.entered_session is False
        assert eventbus.publish.call_count == 0

        # 이후 '세션 종료' sweep 에서도 멤버십 없어 만료 안 됨.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()
        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 1

    async def test_no_tick_symbol_expires_market_wide(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 핵심 회귀: 무틱 종목도 market-wide 마킹으로 만료된다.

        종목A 틱이 종목B(무틱) 포함 그 시점 in-session 전 active order 를
        마킹 → 세션 종료 시 **모두** 만료된다. (per-symbol 마킹이라면 종목B 가
        entered_session=False 로 남아 영구 미만료됐다 — 이 회귀 락.)
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            # 종목A — 틱이 들어올 종목.
            stop_a = await manager.register(
                order_id="ord-A",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            # 종목B — 세션 내내 무틱 종목.
            stop_b = await manager.register(
                order_id="ord-B",
                bot_id="bot-002",
                strategy_id="stg-002",
                symbol="000660",
                side="sell",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id="acc-test",
            )

            # 종목A 만 틱(트리거 미달 가격) → market-wide 멤버십 마킹.
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            order_a = manager.get_order(stop_a)
            order_b = manager.get_order(stop_b)
            assert order_a is not None and order_b is not None
            # 무틱 종목B 도 market-wide 로 마킹됨.
            assert order_a.entered_session is True
            assert order_b.entered_session is True

        assert len(manager.active_orders) == 2
        eventbus.publish.reset_mock()

        # 세션 종료 sweep → 종목A·종목B 둘 다 만료(무틱 종목 포함).
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert len(manager.active_orders) == 0
        # 두 주문 모두 session_ended 로 만료 이벤트 발행.
        assert eventbus.publish.call_count == 2
        reasons = {call.args[0].reason for call in eventbus.publish.call_args_list}
        assert reasons == {"session_ended"}
        symbols = {call.args[0].symbol for call in eventbus.publish.call_args_list}
        assert symbols == {"005930", "000660"}

    async def test_boundary_race_partial_unexpired_then_next_sweep_expires(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 (attempt3 P1) 경계 race 회귀 락.

        sweep 시점 일부 주문이 아직 윈도우 안(``_is_in_session`` True)이라 한
        sweep 에서 미만료돼도, entered_session 은 유지되므로 이후 완전 세션 밖
        sweep 에서 만료된다(누락 없음). (manager-level reset 설계에서는 첫 sweep
        의 reset 이 플래그를 내려 다음 sweep 도 대상에서 제외 → 다음 거래일까지
        생존하는 결함이 있었다.)
        """
        manager.start()

        # in-session 등록 + 틱 → 두 주문 모두 entered_session=True.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_1 = await manager.register(
                order_id="ord-1",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            stop_2 = await manager.register(
                order_id="ord-2",
                bot_id="bot-002",
                strategy_id="stg-002",
                symbol="000660",
                side="sell",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id="acc-test",
            )
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            order_1 = manager.get_order(stop_1)
            order_2 = manager.get_order(stop_2)
            assert order_1 is not None and order_2 is not None
            assert order_1.entered_session is True
            assert order_2.entered_session is True

        eventbus.publish.reset_mock()

        # 경계 sweep: 아직 윈도우 안이라 만료 없음(하지만 entered_session 유지).
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            await manager.check_session_expiry()
        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 2
        assert order_1.entered_session is True
        assert order_2.entered_session is True

        # 다음 sweep: 완전 세션 밖 → 두 주문 모두 만료(누락 없음).
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()
        assert len(manager.active_orders) == 0
        assert eventbus.publish.call_count == 2
        reasons = {call.args[0].reason for call in eventbus.publish.call_args_list}
        assert reasons == {"session_ended"}

    async def test_post_session_register_not_expired(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 (attempt3 P2) 종료후 등록 오만료 회귀 락.

        세션 중 다른 주문이 in-session 틱을 받아 entered_session=True 가 된
        상태에서, 세션 종료 후 **새 주문을 register** 한다. 새 주문은 세션 밖이라
        in-session 틱을 받지 못하므로 entered_session=False → check_session_expiry
        에서 만료되지 않는다(A2 사전등록 보존). (manager-level 플래그 설계에서는
        앞 주문이 _session_active[regular]=True 로 올려둔 상태라, 종료 직후 등록한
        주문이 진입한 적 없는데도 즉시 session_ended 로 오만료됐다.)
        """
        manager.start()

        # 세션 중: 주문1 등록 + 틱 → entered_session=True.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_existing = await manager.register(
                order_id="ord-existing",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            existing = manager.get_order(stop_existing)
            assert existing is not None
            assert existing.entered_session is True

        # 세션 종료 후: 새 주문2 등록(세션 밖, in-session 틱 못 받음).
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            stop_new = await manager.register(
                order_id="ord-new",
                bot_id="bot-002",
                strategy_id="stg-002",
                symbol="000660",
                side="sell",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id="acc-test",
            )
            new_order = manager.get_order(stop_new)
            assert new_order is not None
            assert new_order.entered_session is False

            # register 이벤트 발행 후 reset → check_session_expiry 만료만 관찰.
            eventbus.publish.reset_mock()
            await manager.check_session_expiry()

        # 주문1(멤버십 O)만 만료, 새 주문2(멤버십 X)는 보존.
        assert eventbus.publish.call_count == 1
        expired_event = eventbus.publish.call_args[0][0]
        assert isinstance(expired_event, StopOrderExpiredEvent)
        assert expired_event.reason == "session_ended"
        assert expired_event.symbol == "005930"
        remaining = manager.active_orders
        assert len(remaining) == 1
        assert remaining[0].order_id == "ord-new"

    async def test_session_reactivate_cycle(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405: 1일차 만료 후 2일차 신규 주문도 첫 틱으로 멤버십을 얻어 재만료된다.

        per-order 멤버십은 reset 이 없어도 만료가 active_orders 소비로 닫히고,
        다음 거래일 신규 주문은 entered_session=False 로 시작해 그날 첫 틱에
        다시 마킹된다(재만료 사이클).
        """
        manager.start()

        # 1일차: 틱 마킹 → 세션 종료 만료.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            await manager.register(
                order_id="ord-day1",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()
        assert len(manager.active_orders) == 0

        # 2일차: 새 주문 등록 → 첫 틱이 다시 마킹 → 재만료.
        eventbus.publish.reset_mock()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_day2 = await manager.register(
                order_id="ord-day2",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            order_day2 = manager.get_order(stop_day2)
            assert order_day2 is not None
            assert order_day2.entered_session is True

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()
        # 2일차 주문도 만료.
        assert len(manager.active_orders) == 0

    async def test_sweep_in_session_does_not_expire(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405: 세션이 아직 진행 중이면(윈도우 안) sweep 이 만료하지 않는다.

        entered_session 은 유지되지만 ``not _is_in_session`` 조건이 False 라
        만료되지 않는다(무틱 sweep 호출이어도 안전).
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-mid",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is True

            # 세션 진행 중 sweep → 윈도우 안이라 만료 없음.
            eventbus.publish.reset_mock()
            await manager.check_session_expiry()

        assert eventbus.publish.call_count == 0
        assert order.entered_session is True
        assert len(manager.active_orders) == 1

    async def test_session_expiry_idempotent(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 S4: 만료된 주문은 active_orders 에서 빠져 중복 sweep 무해."""
        manager.start()

        # in-session 틱으로 멤버십 마킹.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            await manager.register(
                order_id="ord-idem",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")

        eventbus.publish.reset_mock()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()
            await manager.check_session_expiry()  # 두 번째 sweep

        # 첫 sweep 만 발행(active_orders not-expired 필터가 소비된 주문 제외).
        assert eventbus.publish.call_count == 1

    async def test_late_register_in_confirmed_session_marked_then_expires(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 (attempt6 P2-B) 갭 락: 거래일 확인 세션 늦은 등록 + 이후 무틱.

        실 틱(is_exchange_tick=True)으로 세션이 거래일 확인된 뒤, 같은 세션에
        새 stop 을 등록하고 **이후 무틱**이면, market-wide 마킹 루프(다음 틱)가
        신규 주문을 못 보지만 register-time epoch 마킹이 등록 시점에
        entered_session=True 로 표시한다 → 장종료 sweep 에서 함께 만료된다.
        (수정 전: order2.entered_session=False 잔존 → 미만료 → 다음 세션 생존.)
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            # order1 등록 + 실 틱 → order1 마킹 + 세션 epoch 마킹.
            stop1 = await manager.register(
                order_id="ord-1",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order1 = manager.get_order(stop1)
            assert order1 is not None
            assert order1.entered_session is False
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )
            assert order1.entered_session is True

            # 이후 **무틱**으로 order2 등록 → register-time epoch 마킹.
            stop2 = await manager.register(
                order_id="ord-2",
                bot_id="bot-002",
                strategy_id="stg-002",
                symbol="000660",
                side="sell",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id="acc-test",
            )
            order2 = manager.get_order(stop2)
            assert order2 is not None
            # 갭 락: 수정 전에는 여기서 False 였다.
            assert order2.entered_session is True

        # 세션 종료 sweep → 두 주문 모두 session_ended.
        eventbus.publish.reset_mock()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert len(manager.active_orders) == 0
        reasons = {
            call.args[0].reason
            for call in eventbus.publish.call_args_list
            if isinstance(call.args[0], StopOrderExpiredEvent)
        }
        assert reasons == {"session_ended"}
        assert eventbus.publish.call_count == 2

    async def test_unconfirmed_session_register_not_marked(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 (attempt6 P2-B): 실 틱 0건 세션의 등록은 마킹되지 않는다.

        세션 시각이지만 실 틱이 한 번도 흐르지 않은(epoch 미확인) 상태에서
        등록하면 epoch 키가 set 에 없어 entered_session=False → 미만료(보존).
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-noconfirm",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None
            # 실 틱이 없었으므로 epoch 미확인 → 미마킹.
            assert order.entered_session is False

        eventbus.publish.reset_mock()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 1

    async def test_fallback_poll_then_register_not_marked(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 (attempt5×attempt6 교차): 휴장일 fallback poll 후 등록 보존.

        스트림 끊김 휴장일 '시장 시간대'에 fallback poll(is_exchange_tick=
        False)만 들어온 뒤 등록하면, fallback 은 epoch set 에 진입하지 않으므로
        (source chokepoint) 등록 주문이 마킹되지 않아 보존된다.
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            # fallback poll 만(실 틱 없음) → epoch 미진입.
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=False
            )
            stop_id = await manager.register(
                order_id="ord-holiday-fallback",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is False

        eventbus.publish.reset_mock()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 1

    async def test_session_reactivate_epoch_isolation(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#2405 (attempt6 P2-B): 1일차 epoch 가 2일차 신규 주문을 오마킹 안 함.

        epoch 키에 business_date 가 포함되므로, 1일차 실 틱으로 마킹된 epoch
        키는 2일차(다른 business_date)에는 매칭되지 않는다. 2일차 신규 주문은
        실 틱이 흐르기 전 등록 시 entered_session=False 로 시작한다(1일차
        epoch 누설로 오마킹되면 안 됨). business_date_kst 를 patch 해 거래일
        전환을 모사한다(``_session_epoch_key``/``check_session_expiry`` 의
        함수-로컬 import 대상인 ``ante.broker.fill_scheduler.business_date_kst``
        를 patch).
        """
        manager.start()

        # 1일차: 실 틱으로 epoch 마킹.
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=True
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )

        # 2일차(다른 business_date): 신규 주문 등록(실 틱 전).
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=True
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260620",
            ),
        ):
            stop_day2 = await manager.register(
                order_id="ord-day2",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="000660",
                side="sell",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id="acc-test",
            )
            order_day2 = manager.get_order(stop_day2)
            assert order_day2 is not None
            # 1일차 epoch(20260619)는 2일차 키(20260620)와 다르므로 미마킹.
            assert order_day2.entered_session is False

    async def test_tick_with_no_active_orders_marks_epoch_for_later_register(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """active order 가 하나도 없을 때의 실 틱도 세션 epoch 를 마킹한다."""
        manager.start()

        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=True
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            assert manager.active_orders == []
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )
            stop_id = await manager.register(
                order_id="ord-after-empty-tick",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="000660",
                side="sell",
                quantity=5.0,
                order_type="stop",
                stop_price=100000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is True

        eventbus.publish.reset_mock()
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=False
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            await manager.check_session_expiry()

        expired = [
            call.args[0]
            for call in eventbus.publish.call_args_list
            if isinstance(call.args[0], StopOrderExpiredEvent)
        ]
        assert [e.reason for e in expired] == ["session_ended"]
        assert manager.active_orders == []


class TestExpireShield:
    """#2405 (attempt6 P2-A): shutdown cancel race 의 in-flight terminal 보존.

    shutdown 이 stop_session_expiry_task 를 cancel 할 때 sweep 이
    StopOrderExpiredEvent(session_ended) publish 도중이면, _expire_order 의
    asyncio.shield 가 inner(_do_expire_order)를 background 에서 완주시켜
    terminal 유실을 막는다. half-expired order 는 manager.stop() 이
    manager_stopped 를 재발행하지 않아 terminal 이 정확히 1회다.
    """

    async def test_expire_terminal_survives_sweep_cancel(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """publish 도중 sweep task cancel → session_ended terminal 결국 발행."""
        manager.start()

        # in-session 등록 + 실 틱 마킹.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-shield",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )

        order = manager.get_order(stop_id)
        assert order is not None

        # publish 를 await 가능한 gate 로 막아 "publish 도중" 상태를 만든다.
        publish_entered = asyncio.Event()
        release_publish = asyncio.Event()
        published: list[StopOrderExpiredEvent] = []

        async def _slow_publish(event: object) -> None:
            if isinstance(event, StopOrderExpiredEvent):
                publish_entered.set()
                await release_publish.wait()
                published.append(event)

        eventbus.publish = AsyncMock(side_effect=_slow_publish)

        # 세션 종료 sweep 을 task 로 실행 → publish 진입까지 대기 → task cancel.
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            sweep_task = asyncio.create_task(manager.check_session_expiry())
            await asyncio.wait_for(publish_entered.wait(), timeout=1.0)

            # half-expired: publish 도중이라 expired=True 이미 set.
            assert order.expired is True
            # active_orders 에서 빠졌다.
            assert len(manager.active_orders) == 0

            sweep_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep_task

            # shield 된 inner 는 아직 살아 있다(inflight set 보관).
            assert len(manager._inflight_expires) == 1

            # publish 해제 → inner 완주 → terminal 발행.
            release_publish.set()
            await asyncio.gather(
                *list(manager._inflight_expires), return_exceptions=True
            )

        # session_ended terminal 이 결국 발행됐다(shield 보장).
        assert len(published) == 1
        assert published[0].reason == "session_ended"
        assert published[0].stop_order_id == stop_id

    async def test_half_expired_order_no_double_terminal_on_stop(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """half-expired order: manager.stop() 이 manager_stopped 재발행 안 함.

        sweep cancel 로 session_ended 가 in-flight 인 order 를 manager.stop()
        이 처리할 때, order.expired=True 라 active_orders 에서 빠져
        manager_stopped 가 발행되지 않는다 + session_ended 는 shield 로 1회 →
        terminal 정확히 1회.
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-half",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )

        publish_entered = asyncio.Event()
        release_publish = asyncio.Event()
        published: list[StopOrderExpiredEvent] = []

        async def _slow_publish(event: object) -> None:
            if isinstance(event, StopOrderExpiredEvent):
                publish_entered.set()
                await release_publish.wait()
                published.append(event)

        eventbus.publish = AsyncMock(side_effect=_slow_publish)

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            sweep_task = asyncio.create_task(manager.check_session_expiry())
            await asyncio.wait_for(publish_entered.wait(), timeout=1.0)
            sweep_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep_task

            # manager.stop() 은 half-expired order 를 active_orders 에서 못 봐
            # manager_stopped 를 발행하지 않고, in-flight session_ended 를 await.
            release_publish.set()
            await manager.stop()

        # terminal 정확히 1회 — session_ended 만, manager_stopped 없음.
        assert len(published) == 1
        assert published[0].reason == "session_ended"
        assert published[0].stop_order_id == stop_id
        # 만료 완료 후 inflight set 비었다.
        assert len(manager._inflight_expires) == 0


class TestRegisterStoppedGuard:
    """#2405 (attempt2 P2): stopped(_running=False) 상태에서 register 는
    StopOrderManagerStoppedError 로 거부된다(silent loss 제거)."""

    async def test_register_raises_when_stopped(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """stop() 후 register() 는 raise(이벤트 미발행, _orders 미추가)."""
        from ante.gateway.stop_order import StopOrderManagerStoppedError

        manager.start()
        await manager.stop()  # _running=False
        assert manager._running is False

        eventbus.publish.reset_mock()

        with pytest.raises(StopOrderManagerStoppedError):
            await manager.register(
                order_id="ord-late",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )

        # 등록 거부 — 주문 미추가, 이벤트 미발행.
        assert len(manager.active_orders) == 0
        assert manager.get_orders_for_account("acc-test") == []
        assert eventbus.publish.call_count == 0

    async def test_register_raises_before_start(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """start() 호출 전(_running=False)에도 register 는 raise(결정적)."""
        from ante.gateway.stop_order import StopOrderManagerStoppedError

        assert manager._running is False

        with pytest.raises(StopOrderManagerStoppedError):
            await manager.register(
                order_id="ord-pre-start",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )

        assert len(manager._orders) == 0
        assert eventbus.publish.call_count == 0

    async def test_register_stopped_still_rejects_invalid_account(
        self, manager: StopOrderManager
    ) -> None:
        """stopped 상태라도 invalid account_id 는 stopped 가드보다 먼저 거부된다.

        InvalidAccountIdError 가 StopOrderManagerStoppedError 보다 먼저 발생한다
        (account 검증이 가드 앞 — invalid 입력은 stopped 여부와 무관하게 거부).
        """
        from ante.account.errors import InvalidAccountIdError

        manager.start()
        await manager.stop()

        with pytest.raises(InvalidAccountIdError):
            await manager.register(
                order_id="ord-bad",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="",
            )


class TestBotOrders:
    """봇별 주문 조회 테스트."""

    async def test_get_orders_for_bot(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """봇별 활성 주문 필터링."""
        manager.start()
        await manager.register(
            order_id="ord-001",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-test",
        )
        await manager.register(
            order_id="ord-002",
            bot_id="bot-002",
            strategy_id="stg-002",
            symbol="000660",
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=100000.0,
            account_id="acc-test",
        )

        bot1_orders = manager.get_orders_for_bot("bot-001")
        assert len(bot1_orders) == 1
        assert bot1_orders[0].symbol == "005930"

    async def test_expire_for_bot(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """#3049: 그 봇의 활성 주문만 bot_stopped 로 한 번씩 만료하고 돌려준다."""
        manager.start()
        ids = {}
        for order_id, bot_id in (("ord-1", "bot-001"), ("ord-2", "bot-002")):
            ids[bot_id] = await manager.register(
                order_id=order_id,
                bot_id=bot_id,
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
        eventbus.publish.reset_mock()

        expired = await manager.expire_for_bot("bot-001", "bot_stopped")
        again = await manager.expire_for_bot("bot-001", "bot_stopped")

        assert [o.stop_order_id for o in expired] == [ids["bot-001"]]
        assert again == []
        events = [c.args[0] for c in eventbus.publish.call_args_list]
        assert [(type(e), e.stop_order_id, e.reason) for e in events] == [
            (StopOrderExpiredEvent, ids["bot-001"], "bot_stopped")
        ]
        assert [o.stop_order_id for o in manager.active_orders] == [ids["bot-002"]]


class TestAccountOrders:
    """계좌별 주문 조회 테스트 (#2124, get_orders_for_bot 동형)."""

    def test_get_orders_for_account_exists(self) -> None:
        """#2124 재현 해소: get_orders_for_account 메서드 존재."""
        assert hasattr(StopOrderManager, "get_orders_for_account")

    async def test_get_orders_for_account_isolates_by_account(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """여러 계좌 등록 시 해당 계좌 활성 주문만 반환 (타 계좌 격리)."""
        manager.start()
        await manager.register(
            order_id="ord-a1",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-a",
        )
        await manager.register(
            order_id="ord-a2",
            bot_id="bot-002",
            strategy_id="stg-002",
            symbol="000660",
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=100000.0,
            account_id="acc-a",
        )
        await manager.register(
            order_id="ord-b1",
            bot_id="bot-003",
            strategy_id="stg-003",
            symbol="035720",
            side="buy",
            quantity=3.0,
            order_type="stop",
            stop_price=50000.0,
            account_id="acc-b",
        )

        acc_a_orders = manager.get_orders_for_account("acc-a")
        assert len(acc_a_orders) == 2
        assert all(o.account_id == "acc-a" for o in acc_a_orders)
        assert {o.symbol for o in acc_a_orders} == {"005930", "000660"}

        acc_b_orders = manager.get_orders_for_account("acc-b")
        assert len(acc_b_orders) == 1
        assert acc_b_orders[0].account_id == "acc-b"
        assert acc_b_orders[0].symbol == "035720"

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_get_orders_for_account_excludes_triggered_and_expired(
        self,
        _mock_session: MagicMock,
        manager: StopOrderManager,
        eventbus: MagicMock,
    ) -> None:
        """triggered/expired 주문은 제외 (active_orders 기반)."""
        manager.start()

        # 트리거될 주문
        triggered_id = await manager.register(
            order_id="ord-trig",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-a",
        )
        # 만료시킬 주문
        expired_id = await manager.register(
            order_id="ord-exp",
            bot_id="bot-002",
            strategy_id="stg-002",
            symbol="000660",
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=100000.0,
            account_id="acc-a",
        )
        # 활성으로 유지될 주문
        await manager.register(
            order_id="ord-active",
            bot_id="bot-003",
            strategy_id="stg-003",
            symbol="035720",
            side="buy",
            quantity=3.0,
            order_type="stop",
            stop_price=200000.0,
            account_id="acc-a",
        )

        # triggered 주문 trigger 처리
        await manager.on_price_update("005930", 48500.0, account_id="acc-a")
        # expired 주문 만료 처리
        expired_order = manager.get_order(expired_id)
        assert expired_order is not None
        await manager._expire_order(expired_order, "session_ended")

        triggered_order = manager.get_order(triggered_id)
        assert triggered_order is not None
        assert triggered_order.triggered is True

        acc_a_orders = manager.get_orders_for_account("acc-a")
        assert len(acc_a_orders) == 1
        assert acc_a_orders[0].order_id == "ord-active"

    def test_get_orders_for_account_unknown_returns_empty(
        self, manager: StopOrderManager
    ) -> None:
        """미존재 account_id → 빈 리스트 (데이터 누출 없음)."""
        assert manager.get_orders_for_account("acc-unknown") == []

    async def test_get_orders_for_account_subset_of_active(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """get_orders_for_bot 과 교차 정합 — 같은 active set 의 부분집합."""
        manager.start()
        await manager.register(
            order_id="ord-1",
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-a",
        )
        await manager.register(
            order_id="ord-2",
            bot_id="bot-001",
            strategy_id="stg-002",
            symbol="000660",
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=100000.0,
            account_id="acc-b",
        )

        active = manager.active_orders
        acc_a_orders = manager.get_orders_for_account("acc-a")
        bot1_orders = manager.get_orders_for_bot("bot-001")

        # 두 조회 모두 active_orders 의 부분집합
        active_ids = {o.stop_order_id for o in active}
        assert {o.stop_order_id for o in acc_a_orders} <= active_ids
        assert {o.stop_order_id for o in bot1_orders} <= active_ids

        # acc-a 활성 주문 = bot-001 의 acc-a 주문 (ord-1) 한 건과 교차 정합
        acc_a_ids = {o.stop_order_id for o in acc_a_orders}
        bot1_ids = {o.stop_order_id for o in bot1_orders}
        assert acc_a_ids & bot1_ids == {
            o.stop_order_id
            for o in active
            if o.account_id == "acc-a" and o.bot_id == "bot-001"
        }


class TestSignalTradingSession:
    """Signal trading_session 필드 테스트."""

    def test_signal_default_session(self) -> None:
        """Signal 기본 trading_session은 regular."""
        from ante.strategy.base import Signal

        sig = Signal(symbol="005930", side="buy", quantity=10)
        assert sig.trading_session == "regular"

    def test_signal_extended_session(self) -> None:
        """Signal extended session 설정."""
        from ante.strategy.base import Signal

        sig = Signal(
            symbol="005930",
            side="buy",
            quantity=10,
            trading_session="extended",
        )
        assert sig.trading_session == "extended"


class TestCrossAccountIsolation:
    """SPLIT-3 (#1242): StopOrderManager는 같은 종목이라도 account_id 가
    다른 stop order 끼리 trigger를 격리한다.

    multi-account 환경에서는 account마다 별도의 KISStreamClient
    인스턴스가 ``account_id`` 명시 호출을 통해 ``on_price_update`` 를
    호출하므로, 시세가 들어온 account 의 stop order만 평가되어야 한다.
    """

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_register_requires_valid_account_id(
        self, _mock_session: MagicMock, manager: StopOrderManager
    ) -> None:
        """register 시 account_id 가 invalid 면 InvalidAccountIdError."""
        from ante.account.errors import InvalidAccountIdError

        with pytest.raises(InvalidAccountIdError):
            await manager.register(
                order_id="ord-bad",
                bot_id="bot-bad",
                strategy_id="stg-bad",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="",
            )

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_on_price_update_requires_account_id(
        self, _mock_session: MagicMock, manager: StopOrderManager
    ) -> None:
        """on_price_update 호출 시 account_id 가 invalid 면 거부."""
        from ante.account.errors import InvalidAccountIdError

        manager.start()

        with pytest.raises(InvalidAccountIdError):
            await manager.on_price_update("005930", 50000.0, account_id="")

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_cross_account_isolation_only_triggers_matching_account(
        self,
        _mock_session: MagicMock,
        manager: StopOrderManager,
        eventbus: MagicMock,
    ) -> None:
        """동일 symbol 이라도 account_id 가 다르면 trigger 되지 않는다."""
        manager.start()

        # acc-1 의 stop sell 주문 등록
        await manager.register(
            order_id="ord-acc1",
            bot_id="bot-acc1",
            strategy_id="stg-1",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-1",
        )
        # acc-2 의 stop sell 주문 등록 (same symbol, same trigger condition)
        await manager.register(
            order_id="ord-acc2",
            bot_id="bot-acc2",
            strategy_id="stg-2",
            symbol="005930",
            side="sell",
            quantity=10.0,
            order_type="stop",
            stop_price=49000.0,
            account_id="acc-2",
        )

        eventbus.publish.reset_mock()

        # acc-1 의 stream 에서 가격이 들어옴 → acc-1 주문만 trigger 되어야 한다
        await manager.on_price_update("005930", 48500.0, account_id="acc-1")

        # 1 trigger × 2 events (StopOrderTriggeredEvent + OrderRequestEvent)
        assert eventbus.publish.call_count == 2

        triggered_event = eventbus.publish.call_args_list[0][0][0]
        order_event = eventbus.publish.call_args_list[1][0][0]
        assert triggered_event.stop_order_id  # 첫 이벤트 stop order id 존재
        # OrderRequestEvent 는 acc-1 의 account_id 를 들고 발행되어야 한다.
        assert order_event.account_id == "acc-1"
        assert order_event.bot_id == "bot-acc1"

        # acc-2 의 주문은 여전히 active 로 남아 있다.
        active_for_acc2 = [o for o in manager.active_orders if o.account_id == "acc-2"]
        assert len(active_for_acc2) == 1

    @patch.object(StopOrderManager, "_is_in_session", return_value=True)
    async def test_cross_account_each_account_triggers_own_orders(
        self,
        _mock_session: MagicMock,
        manager: StopOrderManager,
        eventbus: MagicMock,
    ) -> None:
        """각 계좌 stream 에서 가격이 들어오면 각자의 주문만 trigger 된다."""
        manager.start()

        await manager.register(
            order_id="ord-acc1",
            bot_id="bot-acc1",
            strategy_id="stg-1",
            symbol="005930",
            side="buy",
            quantity=10.0,
            order_type="stop",
            stop_price=51000.0,
            account_id="acc-1",
        )
        await manager.register(
            order_id="ord-acc2",
            bot_id="bot-acc2",
            strategy_id="stg-2",
            symbol="005930",
            side="buy",
            quantity=5.0,
            order_type="stop",
            stop_price=51000.0,
            account_id="acc-2",
        )

        # acc-1 stream 가격
        await manager.on_price_update("005930", 51500.0, account_id="acc-1")
        # acc-2 stream 가격
        await manager.on_price_update("005930", 51500.0, account_id="acc-2")

        # 두 trigger × 2 events 씩 = 4 events
        order_events = [
            call.args[0]
            for call in eventbus.publish.call_args_list
            if call.args and type(call.args[0]).__name__ == "OrderRequestEvent"
        ]
        assert len(order_events) == 2
        accounts = sorted(e.account_id for e in order_events)
        assert accounts == ["acc-1", "acc-2"]


class TestExchangeTickSourceChokepoint:
    """#2405 (attempt5 P2): 거래일 멤버십 마킹은 실 WS 틱(``is_exchange_tick=True``)
    에 한정한다.

    REST fallback poll(``is_exchange_tick=False``)은 KIS ``inquire-price`` 가
    휴장일에도 직전 종가를 성공 반환하므로 거래일을 보증하지 못해 ``entered_session``
    마킹을 유발하지 않는다. 단, 트리거 평가는 출처와 무관하게 항상 수행한다(분리 락).
    """

    async def test_fallback_poll_no_marking_no_expiry(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """휴장일 fallback → 무마킹 → 무만료.

        in-session 시각에 등록 후 ``is_exchange_tick=False`` 가격을 받아도
        ``entered_session`` 은 False 로 남아, 세션 종료 sweep 에서 보존된다.
        (휴장일/주말의 시계상 세션 시간에 fallback poll 이 성공해 last-close 를
        반환하는 시나리오 — 마킹되면 장종료 sweep 에서 오만료된다.)
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-fallback",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is False

            # fallback poll 가격(트리거 미달) → is_exchange_tick=False → 무마킹.
            eventbus.publish.reset_mock()
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=False
            )
            assert order.entered_session is False
            assert eventbus.publish.call_count == 0

        # 세션 종료 sweep → 멤버십 없으므로 보존(not expired).
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert eventbus.publish.call_count == 0
        assert len(manager.active_orders) == 1
        assert order.entered_session is False

    async def test_exchange_tick_marks_and_expires(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """실 WS 틱 → 마킹 → 만료(비회귀).

        ``is_exchange_tick=True``(또는 default) 틱은 거래일 멤버십을 마킹하므로
        세션 종료 시 ``session_ended`` 로 만료된다(기존 동작 유지 회귀 락).
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-ws",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None

            # 실 WS 틱(트리거 미달) → 마킹.
            eventbus.publish.reset_mock()
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )
            assert order.entered_session is True

        eventbus.publish.reset_mock()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=False
        ):
            await manager.check_session_expiry()

        assert eventbus.publish.call_count == 1
        event = eventbus.publish.call_args[0][0]
        assert isinstance(event, StopOrderExpiredEvent)
        assert event.reason == "session_ended"
        assert len(manager.active_orders) == 0

    async def test_exchange_tick_default_marks(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """기본 인자(default ``is_exchange_tick=True``)도 마킹한다(하위호환 락)."""
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-default",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None

            # 키워드 미지정 → default True → 마킹.
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            assert order.entered_session is True

    async def test_fallback_poll_triggers_without_marking(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """fallback 트리거 유지 + 무마킹(분리 락).

        ``is_exchange_tick=False`` 라도 stop 조건을 충족하는 가격이면 트리거
        이벤트가 발행돼야 한다(스트림 hiccup 중 실거래일 stop 발동). 동시에
        ``entered_session`` 은 마킹되지 않아야 한다(만료와 트리거의 분리).
        """
        manager.start()

        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            stop_id = await manager.register(
                order_id="ord-fb-trig",
                bot_id="bot-001",
                strategy_id="stg-001",
                symbol="005930",
                side="sell",
                quantity=10.0,
                order_type="stop",
                stop_price=49000.0,
                account_id="acc-test",
            )
            order = manager.get_order(stop_id)
            assert order is not None
            # #3400: fallback 가격은 오늘 실 틱으로 확인된 세션에서만 발동한다.
            manager._session_tick_marked.add(
                manager._session_epoch_key(order.trading_session, order.registered_at)
            )

            # 트리거 조건 충족 가격(매도 stop: 현재가 <= stop_price) + fallback 출처.
            eventbus.publish.reset_mock()
            await manager.on_price_update(
                "005930", 48500.0, account_id="acc-test", is_exchange_tick=False
            )

        # 트리거 이벤트 발행(StopOrderTriggeredEvent + OrderRequestEvent).
        published = [call.args[0] for call in eventbus.publish.call_args_list]
        assert any(isinstance(e, StopOrderTriggeredEvent) for e in published)
        assert any(isinstance(e, OrderRequestEvent) for e in published)
        # 트리거됐지만 fallback 출처라 세션 멤버십은 미마킹(분리 락).
        assert order.entered_session is False


class TestSessionEpochPruneAndExpireOrdering:
    """sweep 의 epoch prune 범위와 만료 표시 순서."""

    @staticmethod
    async def _register(manager: StopOrderManager, order_id: str) -> str:
        return await manager.register(
            order_id=order_id,
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol="000660",
            side="sell",
            quantity=5.0,
            order_type="stop",
            stop_price=100000.0,
            account_id="acc-test",
        )

    async def test_in_session_sweep_keeps_today_epoch_for_later_register(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """세션 중 sweep 뒤 같은 날 등록한 주문도 멤버십을 얻어 종료 시 만료된다."""
        manager.start()
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=True
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )
            await manager.check_session_expiry()
            stop_id = await self._register(manager, "ord-after-sweep")
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is True

        eventbus.publish.reset_mock()
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=False
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            await manager.check_session_expiry()

        expired = [
            call.args[0]
            for call in eventbus.publish.call_args_list
            if isinstance(call.args[0], StopOrderExpiredEvent)
        ]
        assert [(e.stop_order_id, e.reason) for e in expired] == [
            (stop_id, "session_ended")
        ]

    async def test_sweep_prunes_epoch_keys_of_past_business_days(
        self, manager: StopOrderManager
    ) -> None:
        """다음 거래일 sweep 은 지난 거래일의 epoch 키를 지워 집합이 자라지 않는다."""
        manager.start()
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=True
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )
        assert manager._session_tick_marked
        assert all(k.startswith("20260619:") for k in manager._session_tick_marked)

        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=False
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260620",
            ),
        ):
            await manager.check_session_expiry()

        assert manager._session_tick_marked == set()

    async def test_order_leaves_active_orders_before_session_end_is_published(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """session_ended 를 발행하는 시점에 그 주문은 이미 활성 목록에 없다."""
        manager.start()
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=True
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            stop_id = await self._register(manager, "ord-ordering")
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )

        expired: list[tuple[str, str, bool]] = []

        async def _publish(event: object) -> None:
            if isinstance(event, StopOrderExpiredEvent):
                active_ids = {o.stop_order_id for o in manager.active_orders}
                expired.append(
                    (
                        event.stop_order_id,
                        event.reason,
                        event.stop_order_id in active_ids,
                    )
                )

        eventbus.publish = AsyncMock(side_effect=_publish)
        with (
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=False
            ),
            patch(
                "ante.broker.fill_scheduler.business_date_kst",
                return_value="20260619",
            ),
        ):
            await manager.check_session_expiry()

        assert expired == [(stop_id, "session_ended", False)]
        await manager.stop()
        assert len(expired) == 1


class _SteppingClock:
    """now 를 부를 때마다 step 만큼 가고 호출 수를 세는 시계."""

    def __init__(self, start: datetime, step: timedelta) -> None:
        self._at = start
        self._step = step
        self.now_calls = 0

    def now(self, tz: tzinfo | None) -> datetime:
        self.now_calls += 1
        current = self._at
        self._at = current + self._step
        if tz is None:
            return current.astimezone().replace(tzinfo=None)
        return current.astimezone(tz)

    def monotonic(self) -> float:
        return 1000.0


class TestSingleClockReadPerProcessing:
    """한 처리는 세션 판정과 등록 시각에 쓰는 시각을 한 번 읽는다 (#2785)."""

    _BOUNDARY = datetime(2026, 6, 19, 6, 29, 59, 500000, tzinfo=UTC)
    _MIDSESSION = datetime(2026, 6, 19, 2, 0, 0, tzinfo=UTC)

    @staticmethod
    async def _register_buy(
        manager: StopOrderManager, order_id: str, symbol: str = "005930"
    ) -> str:
        return await manager.register(
            order_id=order_id,
            bot_id="bot-001",
            strategy_id="stg-001",
            symbol=symbol,
            side="buy",
            quantity=1.0,
            order_type="stop",
            stop_price=50000.0,
            account_id="acc-test",
        )

    async def test_boundary_tick_marks_and_triggers_every_order(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """세션 끝 경계의 한 틱은 같은 종목·계좌의 두 주문을 똑같이 판정한다."""
        manager.start()
        first = await self._register_buy(manager, "ord-a")
        second = await self._register_buy(manager, "ord-b")
        eventbus.publish.reset_mock()

        with clock.use_clock(_SteppingClock(self._BOUNDARY, timedelta(seconds=1))):
            await manager.on_price_update(
                "005930", 50000.0, account_id="acc-test", is_exchange_tick=True
            )

        for stop_id in (first, second):
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.entered_session is True
            assert order.triggered is True
        requests = [
            c.args[0]
            for c in eventbus.publish.call_args_list
            if isinstance(c.args[0], OrderRequestEvent)
        ]
        assert len(requests) == 2

    async def test_register_uses_one_moment_for_session_and_registered_at(
        self, manager: StopOrderManager
    ) -> None:
        """등록은 세션 판정과 등록 시각에 같은 시각을 쓴다."""
        manager.start()
        manager._session_tick_marked.add("20260619:regular")

        with clock.use_clock(_SteppingClock(self._BOUNDARY, timedelta(seconds=1))):
            stop_id = await self._register_buy(manager, "ord-reg")

        order = manager.get_order(stop_id)
        assert order is not None
        assert order.entered_session is True
        assert order.registered_at == self._BOUNDARY

    async def test_boundary_sweep_judges_every_order_at_one_moment(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """세션 끝 경계의 sweep 은 세션 안의 두 주문을 만료하지 않는다."""
        manager.start()
        ids = [
            await self._register_buy(manager, "ord-x"),
            await self._register_buy(manager, "ord-y"),
        ]
        for stop_id in ids:
            order = manager.get_order(stop_id)
            assert order is not None
            order.entered_session = True
        eventbus.publish.reset_mock()

        with clock.use_clock(_SteppingClock(self._BOUNDARY, timedelta(seconds=1))):
            await manager.check_session_expiry()

        for stop_id in ids:
            order = manager.get_order(stop_id)
            assert order is not None
            assert order.expired is False
        eventbus.publish.assert_not_called()

    @pytest.mark.parametrize("is_exchange_tick", [True, False])
    async def test_price_update_without_trigger_reads_clock_once(
        self, manager: StopOrderManager, eventbus: MagicMock, is_exchange_tick: bool
    ) -> None:
        """발동이 없는 시세 처리는 주문 수와 무관하게 시계를 한 번 읽는다."""
        manager.start()
        for i in range(3):
            await self._register_buy(manager, f"ord-{i}")
        eventbus.publish.reset_mock()
        stepping = _SteppingClock(self._MIDSESSION, timedelta(seconds=1))

        with clock.use_clock(stepping):
            await manager.on_price_update(
                "005930",
                40000.0,
                account_id="acc-test",
                is_exchange_tick=is_exchange_tick,
            )

        assert stepping.now_calls == 1
        eventbus.publish.assert_not_called()

    async def test_sweep_without_expiry_reads_clock_once(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """만료가 없는 sweep 은 주문 수와 무관하게 시계를 한 번 읽는다."""
        manager.start()
        for i in range(3):
            stop_id = await self._register_buy(manager, f"ord-{i}")
            order = manager.get_order(stop_id)
            assert order is not None
            order.entered_session = True
        eventbus.publish.reset_mock()
        stepping = _SteppingClock(self._MIDSESSION, timedelta(seconds=1))

        with clock.use_clock(stepping):
            await manager.check_session_expiry()

        assert stepping.now_calls == 1
        eventbus.publish.assert_not_called()


class TestSingleTerminalPerOrder:
    """#2874: 한 스탑 주문의 종결(발동·만료·취소)은 한 번만 일어난다."""

    @staticmethod
    async def _register_two(manager: StopOrderManager) -> tuple[str, str]:
        ids = []
        for order_id in ("ord-x", "ord-y"):
            ids.append(
                await manager.register(
                    order_id=order_id,
                    bot_id="bot-001",
                    strategy_id="stg-001",
                    symbol="005930",
                    side="sell",
                    quantity=10.0,
                    order_type="stop",
                    stop_price=49000.0,
                    account_id="acc-test",
                )
            )
        return ids[0], ids[1]

    @staticmethod
    def _gated_publish(
        eventbus: MagicMock, gate_type: type, gate_id: str
    ) -> tuple[list[object], asyncio.Event, asyncio.Event]:
        published: list[object] = []
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _publish(event: object) -> None:
            published.append(event)
            if (
                isinstance(event, gate_type)
                and getattr(event, "stop_order_id", None) == gate_id
            ):
                entered.set()
                await release.wait()

        eventbus.publish = AsyncMock(side_effect=_publish)
        return published, entered, release

    @staticmethod
    def _count(published: list[object], event_type: type, stop_id: str) -> int:
        if event_type is OrderRequestEvent:
            return sum(
                1
                for e in published
                if isinstance(e, OrderRequestEvent)
                and e.reason == f"stop_triggered: {stop_id}"
            )
        return sum(
            1
            for e in published
            if isinstance(e, event_type)
            and getattr(e, "stop_order_id", None) == stop_id
        )

    async def test_two_price_updates_trigger_once(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """(a) 시세 처리 둘이 같은 주문을 목록에 담아도 발동은 하나."""
        manager.start()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            x_id, y_id = await self._register_two(manager)
            published, entered, release = self._gated_publish(
                eventbus, StopOrderTriggeredEvent, x_id
            )
            task_a = asyncio.create_task(
                manager.on_price_update("005930", 48000.0, account_id="acc-test")
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            await manager.on_price_update("005930", 48000.0, account_id="acc-test")
            release.set()
            await asyncio.wait_for(task_a, timeout=1.0)

        assert self._count(published, StopOrderTriggeredEvent, y_id) == 1
        assert self._count(published, OrderRequestEvent, y_id) == 1
        assert self._count(published, OrderRequestEvent, x_id) == 1

    async def test_expire_then_trigger_does_not_trigger(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """(b) 만료된 주문을 낡은 시세 목록이 발동하지 않는다."""
        manager.start()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            x_id, y_id = await self._register_two(manager)
            published, entered, release = self._gated_publish(
                eventbus, StopOrderTriggeredEvent, x_id
            )
            task_a = asyncio.create_task(
                manager.on_price_update("005930", 48000.0, account_id="acc-test")
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            order_y = manager.get_order(y_id)
            assert order_y is not None
            assert order_y.entered_session is True
            await manager._expire_order(order_y, "session_ended")
            release.set()
            await asyncio.wait_for(task_a, timeout=1.0)

        assert self._count(published, StopOrderExpiredEvent, y_id) == 1
        assert self._count(published, StopOrderTriggeredEvent, y_id) == 0
        assert self._count(published, OrderRequestEvent, y_id) == 0

    async def test_trigger_then_expire_does_not_expire(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """(c) 발동된 주문을 낡은 만료 목록이 만료하지 않는다."""
        manager.start()
        session = {"active": True}
        with patch.object(
            StopOrderManager,
            "_is_session_type_active_now",
            side_effect=lambda *_a, **_k: session["active"],
        ):
            x_id, y_id = await self._register_two(manager)
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
            published, entered, release = self._gated_publish(
                eventbus, StopOrderExpiredEvent, x_id
            )
            session["active"] = False
            sweep = asyncio.create_task(manager.check_session_expiry())
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            session["active"] = True
            await manager.on_price_update("005930", 48000.0, account_id="acc-test")
            session["active"] = False
            release.set()
            await asyncio.wait_for(sweep, timeout=1.0)
            await asyncio.wait_for(manager.stop(), timeout=1.0)

        assert self._count(published, StopOrderTriggeredEvent, y_id) == 1
        assert self._count(published, StopOrderExpiredEvent, y_id) == 0
        assert self._count(published, StopOrderExpiredEvent, x_id) == 1
        assert len(manager._inflight_expires) == 0

    async def test_cancel_then_trigger_does_not_trigger(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """(d) 취소된 주문을 낡은 시세 목록이 발동하지 않는다."""
        manager.start()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            x_id, y_id = await self._register_two(manager)
            published, entered, release = self._gated_publish(
                eventbus, StopOrderTriggeredEvent, x_id
            )
            task_a = asyncio.create_task(
                manager.on_price_update("005930", 48000.0, account_id="acc-test")
            )
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            assert manager.cancel(y_id) is True
            release.set()
            await asyncio.wait_for(task_a, timeout=1.0)

        assert self._count(published, StopOrderTriggeredEvent, y_id) == 0
        assert self._count(published, OrderRequestEvent, y_id) == 0

    async def test_scheduled_expire_then_stop_expires_once(
        self, manager: StopOrderManager, eventbus: MagicMock
    ) -> None:
        """(e) 예약만 된 세션 만료 뒤 정지가 와도 만료는 하나(session_ended)."""
        manager.start()
        with patch.object(
            StopOrderManager, "_is_session_type_active_now", return_value=True
        ):
            x_id, y_id = await self._register_two(manager)
            await manager.on_price_update("005930", 50000.0, account_id="acc-test")
        assert manager.cancel(y_id) is True
        order_x = manager.get_order(x_id)
        assert order_x is not None

        published: list[object] = []

        async def _publish(event: object) -> None:
            published.append(event)

        eventbus.publish = AsyncMock(side_effect=_publish)

        scheduled = asyncio.Event()
        original = manager._do_expire_order

        def _spy(order: object, reason: str) -> object:
            if reason == "session_ended":
                scheduled.set()
            return original(order, reason)  # type: ignore[arg-type]

        with (
            patch.object(manager, "_do_expire_order", new=_spy),
            patch.object(
                StopOrderManager, "_is_session_type_active_now", return_value=False
            ),
        ):
            sweep = asyncio.create_task(manager.check_session_expiry())
            await asyncio.wait_for(scheduled.wait(), timeout=1.0)
            assert order_x.expired is False
            sweep.cancel()
            await asyncio.wait_for(manager.stop(), timeout=1.0)
            with pytest.raises(asyncio.CancelledError):
                await sweep

        expired = [
            e
            for e in published
            if isinstance(e, StopOrderExpiredEvent) and e.stop_order_id == x_id
        ]
        assert [e.reason for e in expired] == ["session_ended"]
        assert len(manager._inflight_expires) == 0
