"""TestBrokerAdapter 단위 테스트.

연결/시세/주문/체결/잔고/포지션/스트리밍/종목마스터/수수료 검증.
"""

from __future__ import annotations

import pytest

from ante.broker.exceptions import (
    BrokerError,
    ModifyNotAppliedError,
    OrderNotFoundError,
)
from ante.broker.models import CommissionInfo
from ante.broker.test import TestBrokerAdapter, tick_round

# ── Fixture ──────────────────────────────────────────────────


@pytest.fixture
def broker() -> TestBrokerAdapter:
    """기본 설정의 TestBrokerAdapter 인스턴스."""
    return TestBrokerAdapter({"seed": 42, "initial_cash": 100_000_000})


@pytest.fixture
async def connected_broker(broker: TestBrokerAdapter) -> TestBrokerAdapter:
    """연결된 TestBrokerAdapter 인스턴스."""
    await broker.connect()
    return broker


# ── 연결/해제 ────────────────────────────────────────────────


class TestConnection:
    """연결/해제 동작 검증."""

    @pytest.mark.asyncio
    async def test_connect(self, broker: TestBrokerAdapter) -> None:
        """connect() 후 is_connected가 True."""
        assert broker.is_connected is False
        await broker.connect()
        assert broker.is_connected is True

    @pytest.mark.asyncio
    async def test_disconnect(self, connected_broker: TestBrokerAdapter) -> None:
        """disconnect() 후 is_connected가 False."""
        await connected_broker.disconnect()
        assert connected_broker.is_connected is False

    def test_broker_metadata(self, broker: TestBrokerAdapter) -> None:
        """브로커 메타정보가 올바르다."""
        assert broker.broker_id == "test"
        assert broker.broker_name == "테스트 브로커"
        assert broker.broker_short_name == "TEST"


# ── 시세 조회 ────────────────────────────────────────────────


class TestCurrentPrice:
    """get_current_price() 동작 검증."""

    @pytest.mark.asyncio
    async def test_returns_positive_price(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """현재가가 양수이다."""
        price = await connected_broker.get_current_price("000001")
        assert price > 0

    @pytest.mark.asyncio
    async def test_price_changes_on_each_call(self) -> None:
        """매 호출마다 가격이 변동될 수 있다 (GBM 적용)."""
        from ante.broker.test import PriceSimulator, StockPreset

        # 저가 종목(호가 1원)으로 변동이 반올림에 묻히지 않게 함
        custom = {"T01": StockPreset("T01", "테스트", 1_000, 0.03)}
        broker = TestBrokerAdapter({"seed": 42, "initial_cash": 1_000_000})
        broker._simulator = PriceSimulator(presets=custom, seed=42)
        await broker.connect()
        prices = [await broker.get_current_price("T01") for _ in range(50)]
        assert len(set(prices)) > 1

    @pytest.mark.asyncio
    async def test_unknown_symbol_raises(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """등록되지 않은 종목 조회 시 KeyError."""
        with pytest.raises(KeyError, match="등록되지 않은 종목"):
            await connected_broker.get_current_price("999999")

    @pytest.mark.asyncio
    async def test_price_conforms_to_tick_size(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """반환 가격이 KRX 호가 단위에 맞다."""
        for _ in range(100):
            price = await connected_broker.get_current_price("000001")
            assert price == tick_round(price)


# ── 계좌/포지션 ──────────────────────────────────────────────


class TestAccountBalance:
    """get_account_balance() 동작 검증."""

    @pytest.mark.asyncio
    async def test_initial_balance(self, connected_broker: TestBrokerAdapter) -> None:
        """초기 잔고가 설정값과 일치한다."""
        balance = await connected_broker.get_account_balance()
        assert balance["cash"] == 100_000_000
        assert balance["total_assets"] == 100_000_000
        assert balance["stock_value"] == 0

    @pytest.mark.asyncio
    async def test_balance_after_buy(self, connected_broker: TestBrokerAdapter) -> None:
        """매수 후 현금이 감소하고 stock_value가 증가한다."""
        await connected_broker.place_order("000001", "buy", 10)
        balance = await connected_broker.get_account_balance()
        assert balance["cash"] < 100_000_000
        assert balance["stock_value"] > 0


class TestBuyable:
    """get_buyable() 동작 검증 (#2384)."""

    @pytest.mark.asyncio
    async def test_get_buyable_cash_based(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """현금 기반 산정 — 금액=cash, 수량=floor(cash/단가) (#2384)."""
        result = await connected_broker.get_buyable("000001", price=50_000)
        assert result["order_buyable_amount"] == 100_000_000.0
        assert result["max_buyable_amount"] == 100_000_000.0
        assert result["order_cash"] == 100_000_000.0
        # cash=100_000_000, price=50_000 → qty=2000
        assert result["order_buyable_qty"] == 2000.0
        assert result["max_buyable_qty"] == 2000.0

    @pytest.mark.asyncio
    async def test_get_buyable_market_uses_internal_price(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """시장가/price=None이면 내부 시뮬레이션 가격을 단가로 사용 (#2384)."""
        result = await connected_broker.get_buyable("000001")
        assert result["order_buyable_amount"] == 100_000_000.0
        # 내부 가격이 양수이므로 수량은 양의 정수
        assert result["order_buyable_qty"] >= 0.0
        assert result["order_buyable_qty"] == float(int(result["order_buyable_qty"]))

    @pytest.mark.asyncio
    async def test_get_buyable_without_price_sizes_qty_by_current_price(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """price 가 없으면 현재가로 수량을 센다(0이 아니라 cash // 현재가)."""
        current = await connected_broker.get_current_price("000001")
        assert current > 0

        result = await connected_broker.get_buyable("000001")

        expected = float(int(100_000_000 // current))
        assert expected > 0
        assert result["order_buyable_qty"] == expected
        assert result["max_buyable_qty"] == expected


class TestPositions:
    """get_positions() / get_account_positions() 동작 검증."""

    @pytest.mark.asyncio
    async def test_no_positions_initially(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """초기에는 포지션이 없다."""
        positions = await connected_broker.get_positions()
        assert positions == []

    @pytest.mark.asyncio
    async def test_position_after_buy(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """매수 후 포지션이 생성된다."""
        await connected_broker.place_order("000001", "buy", 10)
        positions = await connected_broker.get_positions()
        assert len(positions) == 1
        assert positions[0]["symbol"] == "000001"
        assert positions[0]["quantity"] == 10

    @pytest.mark.asyncio
    async def test_account_positions_delegates(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """get_account_positions()이 get_positions()와 동일 결과를 반환한다."""
        await connected_broker.place_order("000001", "buy", 5)
        positions = await connected_broker.get_positions()
        account_positions = await connected_broker.get_account_positions()
        assert positions == account_positions


# ── 주문/체결 ────────────────────────────────────────────────


class TestPlaceOrder:
    """place_order() 동작 검증."""

    @pytest.mark.asyncio
    async def test_market_buy_returns_order_id(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """시장가 매수가 주문 ID를 반환한다."""
        order_id = await connected_broker.place_order("000001", "buy", 10)
        assert isinstance(order_id, str)
        assert len(order_id) > 0

    @pytest.mark.asyncio
    async def test_market_buy_updates_cash(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """시장가 매수 후 현금이 감소한다."""
        initial_balance = await connected_broker.get_account_balance()
        await connected_broker.place_order("000001", "buy", 10)
        after_balance = await connected_broker.get_account_balance()
        assert after_balance["cash"] < initial_balance["cash"]

    @pytest.mark.asyncio
    async def test_market_sell(self, connected_broker: TestBrokerAdapter) -> None:
        """매수 후 매도가 정상 동작한다."""
        await connected_broker.place_order("000001", "buy", 10)
        order_id = await connected_broker.place_order("000001", "sell", 5)
        positions = await connected_broker.get_positions()
        assert positions[0]["quantity"] == 5
        status = await connected_broker.get_order_status(order_id)
        assert status["side"] == "sell"

    @pytest.mark.asyncio
    async def test_sell_without_position_raises(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """포지션 없이 매도 시 BrokerError."""
        with pytest.raises(BrokerError, match="보유 수량 부족"):
            await connected_broker.place_order("000001", "sell", 10)

    @pytest.mark.asyncio
    async def test_buy_insufficient_cash_raises(
        self,
    ) -> None:
        """자금 부족 시 BrokerError."""
        broker = TestBrokerAdapter({"seed": 42, "initial_cash": 1.0})
        await broker.connect()
        with pytest.raises(BrokerError, match="자금 부족"):
            await broker.place_order("000001", "buy", 100)

    @pytest.mark.asyncio
    async def test_unknown_symbol_raises(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """등록되지 않은 종목 주문 시 BrokerError."""
        with pytest.raises(BrokerError, match="등록되지 않은 종목"):
            await connected_broker.place_order("999999", "buy", 10)

    @pytest.mark.asyncio
    async def test_slippage_applied_on_market_order(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """시장가 주문에 슬리피지가 적용된다."""
        # 동일 시드로 여러 번 주문하면 체결가가 현재가와 약간 다를 수 있다
        order_id = await connected_broker.place_order("000001", "buy", 10)
        status = await connected_broker.get_order_status(order_id)
        # 체결가가 호가 단위에 맞는지만 확인 (슬리피지 적용 여부는 확률적)
        assert status["price"] == tick_round(status["price"])


class TestLimitOrder:
    """지정가 주문 동작 검증."""

    @pytest.mark.asyncio
    async def test_limit_buy_unfillable(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """지정가 매수 — 현재가보다 낮은 가격이면 미체결."""
        # 현재가보다 훨씬 낮은 지정가
        order_id = await connected_broker.place_order(
            "000001", "buy", 10, order_type="limit", price=1_000.0
        )
        status = await connected_broker.get_order_status(order_id)
        assert status["status"] == "pending"
        assert status["filled_quantity"] == 0

    @pytest.mark.asyncio
    async def test_limit_buy_fillable(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """지정가 매수 — 현재가 이상이면 체결."""
        order_id = await connected_broker.place_order(
            "000001", "buy", 10, order_type="limit", price=999_999.0
        )
        status = await connected_broker.get_order_status(order_id)
        assert status["status"] in ("filled", "partially_filled")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("quantity", "draw", "expected_filled"),
        [(100, 0.29, 60.0), (100, 0.30, 100.0), (99, 0.0, 99.0)],
        ids=["at_threshold_below_prob", "at_threshold_at_prob", "below_threshold"],
    )
    async def test_partial_fill_needs_100_shares_and_draw_below_30_percent(
        self,
        connected_broker: TestBrokerAdapter,
        quantity: int,
        draw: float,
        expected_filled: float,
    ) -> None:
        """100주 이상이고 난수가 0.3 미만일 때만 부분 체결한다."""

        class _ScriptedRng:
            def random(self) -> float:
                return draw

            def uniform(self, low: float, high: float) -> float:
                return (low + high) / 2

        connected_broker._rng = _ScriptedRng()  # type: ignore[assignment]

        order_id = await connected_broker.place_order(
            "000001", "buy", quantity, order_type="limit", price=999_999.0
        )

        status = await connected_broker.get_order_status(order_id)
        assert status["filled_quantity"] == expected_filled

    @pytest.mark.asyncio
    async def test_limit_sell_unfillable(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """지정가 매도 — 현재가보다 높은 가격이면 미체결."""
        await connected_broker.place_order("000001", "buy", 10)
        order_id = await connected_broker.place_order(
            "000001", "sell", 5, order_type="limit", price=999_999.0
        )
        status = await connected_broker.get_order_status(order_id)
        assert status["status"] == "pending"


class TestCancelOrder:
    """cancel_order() 동작 검증."""

    @pytest.mark.asyncio
    async def test_cancel_pending_order(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """미체결 주문 취소 성공."""
        order_id = await connected_broker.place_order(
            "000001", "buy", 10, order_type="limit", price=1_000.0
        )
        result = await connected_broker.cancel_order(order_id)
        assert result is True
        status = await connected_broker.get_order_status(order_id)
        assert status["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_cancel_filled_order_fails(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """체결된 주문 취소 실패."""
        order_id = await connected_broker.place_order("000001", "buy", 10)
        status = await connected_broker.get_order_status(order_id)
        if status["status"] == "filled":
            result = await connected_broker.cancel_order(order_id)
            assert result is False

    @pytest.mark.asyncio
    async def test_cancel_nonexistent_order_raises(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """존재하지 않는 주문 취소 시 OrderNotFoundError."""
        with pytest.raises(OrderNotFoundError):
            await connected_broker.cancel_order("nonexistent")


class TestModifyOrder:
    """modify_order() 동작 검증 (#2391, v1=price-only)."""

    @pytest.mark.asyncio
    async def test_modify_pending_order_updates_price(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """미체결 지정가 주문 정정 → 새 번호의 주문이 새 가격이다(#3946)."""
        order_id = await connected_broker.place_order(
            "000001", "buy", 10, order_type="limit", price=1_000.0
        )
        status = await connected_broker.get_order_status(order_id)
        if status["status"] != "filled":
            result = await connected_broker.modify_order(
                order_id, quantity=10, price=900.0, order_type="limit"
            )
            assert isinstance(result, str) and result != order_id
            updated = await connected_broker.get_order_status(result)
            assert updated["price"] == 900.0
            assert await connected_broker.modify_order(order_id, price=800.0) is None
            assert await connected_broker.cancel_order(order_id) is False
            assert await connected_broker.cancel_order(result) is True

    @pytest.mark.asyncio
    async def test_modify_nonexistent_order_raises(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """존재하지 않는 주문 정정 시 ModifyNotAppliedError."""
        with pytest.raises(ModifyNotAppliedError):
            await connected_broker.modify_order("nonexistent", price=900.0)


# ── 주문 상태/이력 ───────────────────────────────────────────


class TestOrderStatus:
    """get_order_status() / get_pending_orders() / get_order_history() 검증."""

    @pytest.mark.asyncio
    async def test_order_status_fields(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """주문 상태에 필수 필드가 포함된다."""
        order_id = await connected_broker.place_order("000001", "buy", 10)
        status = await connected_broker.get_order_status(order_id)
        required_fields = {
            "order_id",
            "symbol",
            "side",
            "quantity",
            "filled_quantity",
            "price",
            "order_type",
            "status",
            "created_at",
        }
        assert required_fields.issubset(status.keys())

    @pytest.mark.asyncio
    async def test_nonexistent_order_raises(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """존재하지 않는 주문 조회 시 OrderNotFoundError."""
        with pytest.raises(OrderNotFoundError):
            await connected_broker.get_order_status("nonexistent")

    @pytest.mark.asyncio
    async def test_pending_orders_list(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """미체결 주문이 pending_orders에 포함된다."""
        await connected_broker.place_order(
            "000001", "buy", 10, order_type="limit", price=1_000.0
        )
        pending = await connected_broker.get_pending_orders()
        assert len(pending) >= 1
        assert pending[0]["status"] == "pending"

    @pytest.mark.asyncio
    async def test_order_history(self, connected_broker: TestBrokerAdapter) -> None:
        """주문 이력에 모든 주문이 포함된다."""
        await connected_broker.place_order("000001", "buy", 10)
        await connected_broker.place_order(
            "000002", "buy", 5, order_type="limit", price=1_000.0
        )
        history = await connected_broker.get_order_history()
        assert len(history) == 2


# ── 종목 마스터 ──────────────────────────────────────────────


class TestInstruments:
    """get_instruments() 검증."""

    @pytest.mark.asyncio
    async def test_returns_six_instruments(
        self, connected_broker: TestBrokerAdapter
    ) -> None:
        """6종의 가상 종목이 반환된다."""
        instruments = await connected_broker.get_instruments()
        assert len(instruments) == 6

    @pytest.mark.asyncio
    async def test_instrument_fields(self, connected_broker: TestBrokerAdapter) -> None:
        """종목 정보에 필수 필드가 포함된다."""
        instruments = await connected_broker.get_instruments()
        required_fields = {"symbol", "name", "name_en", "instrument_type", "listed"}
        for inst in instruments:
            assert required_fields.issubset(inst.keys())
            assert inst["instrument_type"] == "stock"
            assert inst["listed"] is True


# ── 수수료 ───────────────────────────────────────────────────


class TestCommission:
    """get_commission_info() 검증."""

    def test_returns_commission_info(self, broker: TestBrokerAdapter) -> None:
        """CommissionInfo 인스턴스를 반환한다."""
        info = broker.get_commission_info()
        assert isinstance(info, CommissionInfo)

    def test_default_rates(self, broker: TestBrokerAdapter) -> None:
        """테스트 브로커 기본 수수료율은 0 (무료)."""
        info = broker.get_commission_info()
        assert info.buy_commission_rate == 0.0
        assert info.sell_commission_rate == 0.0


# ── 시드 재현성 ──────────────────────────────────────────────


class TestSeedReproducibility:
    """동일 시드로 동일한 체결 결과 재현 검증."""

    @pytest.mark.asyncio
    async def test_same_seed_same_prices(self) -> None:
        """동일 시드의 두 브로커가 동일한 가격 시퀀스를 반환한다."""
        b1 = TestBrokerAdapter({"seed": 42})
        b2 = TestBrokerAdapter({"seed": 42})
        await b1.connect()
        await b2.connect()

        prices1 = [await b1.get_current_price("000001") for _ in range(20)]
        prices2 = [await b2.get_current_price("000001") for _ in range(20)]
        assert prices1 == prices2


# ── BrokerAdapter 인터페이스 준수 ────────────────────────────


class TestBrokerAdapterInterface:
    """BrokerAdapter ABC 전체 메서드 구현 검증."""

    def test_is_broker_adapter(self, broker: TestBrokerAdapter) -> None:
        """TestBrokerAdapter가 BrokerAdapter의 인스턴스이다."""
        from ante.broker.base import BrokerAdapter

        assert isinstance(broker, BrokerAdapter)

    def test_all_abstract_methods_implemented(self) -> None:
        """모든 추상 메서드가 구현되었다 (인스턴스 생성 가능 = ABC 충족)."""
        # ABC를 모두 구현하지 않으면 인스턴스 생성 시 TypeError
        broker = TestBrokerAdapter({"seed": 1})
        assert broker is not None


# ── side 거부 (#3056) ────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("order_type", ["market", "limit"])
@pytest.mark.parametrize("side", ["BUY", "hold", "", None, ["buy"]])
async def test_invalid_side_rejected_without_side_effects(
    connected_broker: TestBrokerAdapter, order_type: str, side: object
) -> None:
    """buy·sell이 아닌 side는 체결 시뮬레이션 전에 BrokerError로 거부된다."""
    await connected_broker.place_order("000001", "buy", 10)
    price = connected_broker._simulator.get_price("000001")
    positions = await connected_broker.get_positions()
    assert positions
    balance = await connected_broker.get_account_balance()
    orders = dict(connected_broker._orders)

    with pytest.raises(BrokerError):
        await connected_broker.place_order(
            "000001",
            side,  # type: ignore[arg-type]
            3,
            order_type,
            price if order_type == "limit" else None,
        )

    assert await connected_broker.get_positions() == positions
    assert await connected_broker.get_account_balance() == balance
    assert connected_broker._orders == orders
