"""TestBrokerAdapter 및 PriceSimulator — 개발/검증용 테스트 브로커."""

from __future__ import annotations

import logging
import math
import random
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from ante.broker.base import BrokerAdapter, ensure_order_side, ensure_order_type
from ante.broker.exceptions import (
    BrokerError,
    ModifyNotAppliedError,
    OrderNotFoundError,
)
from ante.broker.models import CommissionInfo, LivingOrder, StopLimitTerms
from ante.core import clock

logger = logging.getLogger(__name__)

KRX_TRADING_SECONDS = 23_400

_SLIPPAGE_MIN = 0.001
_SLIPPAGE_MAX = 0.003
_PARTIAL_FILL_THRESHOLD = 100
_PARTIAL_FILL_PROBABILITY = 0.3
_PARTIAL_FILL_RATIO_MIN = 0.3
_PARTIAL_FILL_RATIO_MAX = 0.9


@dataclass(frozen=True)
class StockPreset:
    """가상 종목 프리셋."""

    symbol: str
    name: str
    base_price: float
    daily_vol: float


VIRTUAL_STOCK_PRESETS: dict[str, StockPreset] = {
    "000001": StockPreset("000001", "알파전자", 72_000, 0.018),
    "000002": StockPreset("000002", "베타반도체", 160_000, 0.025),
    "000003": StockPreset("000003", "감마소프트", 210_000, 0.022),
    "000004": StockPreset("000004", "델타플랫폼", 48_000, 0.028),
    "000005": StockPreset("000005", "엡실론모터스", 230_000, 0.015),
    "000006": StockPreset("000006", "제타에너지", 390_000, 0.020),
}


def _tick_size(price: float) -> int:
    """KRX 호가 단위 반환."""
    if price < 2_000:
        return 1
    if price < 5_000:
        return 5
    if price < 20_000:
        return 10
    if price < 50_000:
        return 50
    if price < 200_000:
        return 100
    if price < 500_000:
        return 500
    return 1_000


def tick_round(price: float) -> float:
    """KRX 호가 단위로 반올림."""
    tick = _tick_size(price)
    return float(round(price / tick) * tick)


class PriceSimulator:
    """GBM 기반 실시간 가격 시뮬레이션 엔진.

    시드 생성기의 GBM 로직을 재활용하되, 일봉이 아닌 틱(초) 단위
    변동을 지원한다.

    일변동성 → 초단위 스케일링:
        σ_tick = σ_daily / √(KRX 거래초수)

    동일 시드로 초기화하면 동일한 가격 시퀀스를 재현할 수 있다.
    """

    def __init__(
        self,
        presets: dict[str, StockPreset] | None = None,
        seed: int = 42,
    ) -> None:
        self._presets = presets or VIRTUAL_STOCK_PRESETS
        self._seed = seed
        self._rng = random.Random(seed)
        self._prices: dict[str, float] = {}
        self._tick_vols: dict[str, float] = {}
        self._initialize()

    def _initialize(self) -> None:
        """프리셋 기반 초기 가격 및 틱 변동성 설정."""
        sqrt_trading_seconds = math.sqrt(KRX_TRADING_SECONDS)
        for symbol, preset in self._presets.items():
            self._prices[symbol] = tick_round(preset.base_price)
            self._tick_vols[symbol] = preset.daily_vol / sqrt_trading_seconds
        logger.info(
            "PriceSimulator 초기화: %d종목, seed=%d",
            len(self._presets),
            self._seed,
        )

    def tick(self, symbol: str) -> float:
        """한 틱(초 단위) 진행 — GBM 변동 적용 후 현재가 반환.

        Returns:
            호가 단위로 반올림된 현재가.

        Raises:
            KeyError: 등록되지 않은 종목코드.
        """
        if symbol not in self._prices:
            msg = f"등록되지 않은 종목: {symbol}"
            raise KeyError(msg)

        current = self._prices[symbol]
        sigma = self._tick_vols[symbol]

        z = self._rng.gauss(0, 1)
        log_return = sigma * z
        new_price = current * math.exp(log_return)

        new_price = max(new_price, _tick_size(new_price))

        rounded = tick_round(new_price)
        self._prices[symbol] = rounded
        return rounded

    def get_price(self, symbol: str) -> float:
        """현재가 조회 (tick 진행 없이).

        Returns:
            현재가.

        Raises:
            KeyError: 등록되지 않은 종목코드.
        """
        if symbol not in self._prices:
            msg = f"등록되지 않은 종목: {symbol}"
            raise KeyError(msg)
        return self._prices[symbol]

    @property
    def symbols(self) -> list[str]:
        """등록된 종목코드 목록."""
        return list(self._presets.keys())

    @property
    def presets(self) -> dict[str, StockPreset]:
        """종목 프리셋 조회."""
        return dict(self._presets)


@dataclass
class _TestPosition:
    """인메모리 가상 포지션."""

    symbol: str
    quantity: float
    avg_price: float


@dataclass
class _TestOrder:
    """인메모리 주문 기록."""

    order_id: str
    symbol: str
    side: str
    quantity: float
    filled_quantity: float
    price: float
    order_type: str
    status: str
    created_at: datetime = field(default_factory=lambda: clock.now(UTC))
    original_order_id: str = ""


class TestBrokerAdapter(BrokerAdapter):
    """개발/검증용 테스트 브로커 어댑터.

    설정 옵션:
        seed: 시뮬레이션 시드 (기본 42, 재현 가능)
        initial_cash: 초기 현금 (기본 100_000_000)
        tick_interval: 스트리밍 가격 변동 간격 초 (기본 1.0)
        exchange: 거래소 코드 (기본 ``"TEST"``)
        currency: 통화 코드 (기본 ``"KRW"``)
    """

    broker_id: str = "test"
    broker_name: str = "테스트 브로커"
    broker_short_name: str = "TEST"
    purchasable_probe_symbol: str = "005930"

    def __init__(self, config: dict[str, Any]) -> None:
        config.setdefault("exchange", "TEST")
        config.setdefault("currency", "KRW")
        super().__init__(config)

        self._seed: int = config.get("seed", 42)
        self._initial_cash: float = config.get("initial_cash", 100_000_000.0)
        self._tick_interval: float = config.get("tick_interval", 1.0)

        self._simulator = PriceSimulator(seed=self._seed)
        self._rng = random.Random(self._seed)

        self._cash: float = self._initial_cash
        self._positions: dict[str, _TestPosition] = {}
        self._orders: dict[str, _TestOrder] = {}

        self._commission = CommissionInfo(
            buy_commission_rate=config.get("buy_commission_rate", 0.0),
            sell_commission_rate=config.get("sell_commission_rate", 0.0),
        )

    @classmethod
    def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> frozenset[str]:
        """시장가와 지정가. 가격의 조건을 흉내 내지 않는다."""
        return frozenset({"market", "limit"})

    async def connect(self) -> None:
        """Test 브로커 연결 (항상 성공). 멱등: 이미 연결됐으면 no-op."""
        if self.is_connected:
            return
        self.is_connected = True
        logger.info(
            "Test Broker 연결됨 (seed=%d, cash=%.0f)",
            self._seed,
            self._cash,
        )

    async def disconnect(self) -> None:
        """Test 브로커 연결 해제."""
        self.is_connected = False
        logger.info("Test Broker 연결 해제")

    async def get_current_price(self, symbol: str) -> float:
        """현재가 조회 — 매 호출마다 GBM 변동 적용."""
        return self._simulator.tick(symbol)

    async def get_account_balance(self) -> dict[str, float]:
        """가상 계좌 잔고 조회."""
        total_stock_value = sum(
            pos.quantity * self._simulator.get_price(pos.symbol)
            for pos in self._positions.values()
        )
        return {
            "cash": self._cash,
            "cash_d2": self._cash,
            "total_assets": self._cash + total_stock_value,
            "stock_value": total_stock_value,
        }

    async def get_buyable(
        self,
        symbol: str,
        price: float | None = None,
        order_type: str = "market",
    ) -> dict[str, float]:
        """매수가능 조회 — 보유 현금(``cash``) 기반 가상 산정.

        브로커 호출 없이 보유 현금으로 산정한다. ``price=None``이면 내부
        시뮬레이션 가격을 단가로 사용하며, 단가 0이면 수량은 0.0이다.
        """
        cash = self._cash
        unit_price = price if price is not None else self._simulator.get_price(symbol)
        qty = float(int(cash // unit_price)) if unit_price > 0 else 0.0
        return {
            "order_buyable_amount": cash,
            "max_buyable_amount": cash,
            "order_cash": cash,
            "order_buyable_qty": qty,
            "max_buyable_qty": qty,
        }

    async def get_positions(self) -> list[dict[str, Any]]:
        """보유 포지션 조회 — 현재 시뮬레이션 가격으로 평가손익 계산."""
        return [
            {
                "symbol": pos.symbol,
                "quantity": pos.quantity,
                "avg_price": pos.avg_price,
                "current_price": self._simulator.get_price(pos.symbol),
                "pnl": (self._simulator.get_price(pos.symbol) - pos.avg_price)
                * pos.quantity,
            }
            for pos in self._positions.values()
            if pos.quantity > 0
        ]

    async def get_account_positions(self) -> list[dict[str, Any]]:
        """증권사 실제 보유 잔고 (대사용) — get_positions() 위임."""
        return await self.get_positions()

    async def place_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str = "market",
        price: float | None = None,
        stop_price: float | None = None,
    ) -> str:
        """주문 접수 및 체결 시뮬레이션.

        시장가: 현재 시뮬레이션가 +/- 슬리피지로 즉시 체결.
        지정가: 지정가와 현재가를 비교하여 체결 가능 시 체결.
        대량 주문 시 부분 체결 확률 적용.
        """
        ensure_order_side(side)
        ensure_order_type(order_type, self.accepted_order_types(self.config))
        if symbol not in self._simulator.symbols:
            msg = f"등록되지 않은 종목: {symbol}"
            raise BrokerError(msg)

        order_id = str(uuid.uuid4())[:8]
        current_price = self._simulator.get_price(symbol)

        if order_type == "limit" and price is not None:
            if side == "buy" and current_price > price:
                order = _TestOrder(
                    order_id=order_id,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    filled_quantity=0.0,
                    price=price,
                    order_type=order_type,
                    status="pending",
                )
                self._orders[order_id] = order
                logger.info(
                    "Test 지정가 미체결: %s %s %s qty=%.1f @ %.0f (현재=%.0f)",
                    order_id,
                    side,
                    symbol,
                    quantity,
                    price,
                    current_price,
                )
                return order_id
            if side == "sell" and current_price < price:
                order = _TestOrder(
                    order_id=order_id,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    filled_quantity=0.0,
                    price=price,
                    order_type=order_type,
                    status="pending",
                )
                self._orders[order_id] = order
                logger.info(
                    "Test 지정가 미체결: %s %s %s qty=%.1f @ %.0f (현재=%.0f)",
                    order_id,
                    side,
                    symbol,
                    quantity,
                    price,
                    current_price,
                )
                return order_id
            exec_price = tick_round(price)
        else:
            exec_price = self._apply_slippage(current_price, side)

        fill_qty = self._calculate_fill_quantity(quantity)

        if side == "buy":
            required = fill_qty * exec_price
            if required > self._cash:
                msg = f"자금 부족: 필요 {required:.0f}, 보유 {self._cash:.0f}"
                raise BrokerError(msg)
        elif side == "sell":
            pos = self._positions.get(symbol)
            if pos is None or pos.quantity < fill_qty:
                available = pos.quantity if pos else 0.0
                msg = f"보유 수량 부족: {symbol} (보유: {available}, 매도: {fill_qty})"
                raise BrokerError(msg)

        order = _TestOrder(
            order_id=order_id,
            symbol=symbol,
            side=side,
            quantity=quantity,
            filled_quantity=0.0,
            price=exec_price,
            order_type=order_type,
            status="pending",
        )
        self._orders[order_id] = order

        self._execute_fill(order, fill_qty, exec_price)

        logger.info(
            "Test 주문 체결: %s %s %s qty=%.1f filled=%.1f @ %.0f",
            order_id,
            side,
            symbol,
            quantity,
            fill_qty,
            exec_price,
        )
        return order_id

    async def cancel_order(
        self,
        order_id: str,
        *,
        stop_limit: StopLimitTerms | None = None,
        once: bool = False,
    ) -> bool:
        """미체결 주문 취소."""
        order = self._orders.get(order_id)
        if order is None:
            raise OrderNotFoundError(f"주문을 찾을 수 없음: {order_id}")
        if order.status in ("filled", "cancelled", "modified"):
            return False
        order.status = "cancelled"
        return True

    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        price: float | None = None,
        order_type: str = "limit",
    ) -> str | None:
        """주문 정정 (v1=price-only). 남은 수량을 새 번호의 주문으로 옮긴다."""
        order = self._orders.get(order_id)
        if order is None:
            raise ModifyNotAppliedError(f"주문을 찾을 수 없음: {order_id}")
        if order.status in ("filled", "cancelled", "modified"):
            return None
        number = str(uuid.uuid4())[:8]
        self._orders[number] = replace(
            order,
            order_id=number,
            quantity=order.quantity - order.filled_quantity,
            filled_quantity=0.0,
            price=order.price if price is None else price,
            status="pending",
            created_at=clock.now(UTC),
            original_order_id=order_id,
        )
        order.status = "modified"
        return number

    async def living_orders(self) -> list[LivingOrder] | None:
        """미체결 주문."""
        return [
            LivingOrder(o.order_id, o.original_order_id, o.quantity - o.filled_quantity)
            for o in self._orders.values()
            if o.status in ("pending", "partially_filled")
        ]

    async def get_order_status(self, order_id: str) -> dict[str, Any]:
        """주문 상태 조회."""
        order = self._orders.get(order_id)
        if order is None:
            raise OrderNotFoundError(f"주문을 찾을 수 없음: {order_id}")
        return {
            "order_id": order.order_id,
            "symbol": order.symbol,
            "side": order.side,
            "quantity": order.quantity,
            "filled_quantity": order.filled_quantity,
            "price": order.price,
            "order_type": order.order_type,
            "status": order.status,
            "created_at": order.created_at.isoformat(),
        }

    async def get_pending_orders(self) -> list[dict[str, Any]]:
        """미체결 주문 목록."""
        results = []
        for order in self._orders.values():
            if order.status in ("pending", "partially_filled"):
                results.append(await self.get_order_status(order.order_id))
        return results

    async def get_order_history(
        self,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> list[dict[str, Any]]:
        """주문/체결 이력 조회."""
        results = []
        for order in self._orders.values():
            results.append(
                {
                    "order_id": order.order_id,
                    "symbol": order.symbol,
                    "side": order.side,
                    "quantity": order.quantity,
                    "filled_quantity": order.filled_quantity,
                    "price": order.price,
                    "status": order.status,
                    "timestamp": order.created_at.isoformat(),
                }
            )
        return results

    async def get_instruments(self, exchange: str = "KRX") -> list[dict[str, Any]]:
        """가상 종목 프리셋 목록 반환 (6종)."""
        return [
            {
                "symbol": preset.symbol,
                "name": preset.name,
                "name_en": "",
                "instrument_type": "stock",
                "listed": True,
            }
            for preset in self._simulator.presets.values()
        ]

    def get_commission_info(self) -> CommissionInfo:
        """설정이 준 수수료율."""
        return self._commission

    def _apply_slippage(self, price: float, side: str) -> float:
        """슬리피지 적용 — 매수 +0.1~0.3%, 매도 -0.1~0.3%."""
        slippage_rate = self._rng.uniform(_SLIPPAGE_MIN, _SLIPPAGE_MAX)
        if side == "buy":
            slipped = price * (1 + slippage_rate)
        else:
            slipped = price * (1 - slippage_rate)
        return tick_round(slipped)

    def _calculate_fill_quantity(self, quantity: float) -> float:
        """체결 수량 계산(100주 이상은 30% 확률로 부분 체결, 그 밖에는 전량)."""
        if quantity >= _PARTIAL_FILL_THRESHOLD:
            if self._rng.random() < _PARTIAL_FILL_PROBABILITY:
                ratio = self._rng.uniform(
                    _PARTIAL_FILL_RATIO_MIN, _PARTIAL_FILL_RATIO_MAX
                )
                return float(max(1, int(quantity * ratio)))
        return quantity

    def _execute_fill(
        self, order: _TestOrder, fill_qty: float, exec_price: float
    ) -> None:
        """체결 처리: 잔고 및 포지션 업데이트."""
        order.filled_quantity = fill_qty
        filled_value = fill_qty * exec_price
        commission = self._commission.calculate(order.side, filled_value)

        if order.side == "buy":
            self._cash -= filled_value + commission
            self._update_position_buy(order.symbol, fill_qty, exec_price)
        else:
            self._cash += filled_value - commission
            self._update_position_sell(order.symbol, fill_qty)

        if fill_qty >= order.quantity:
            order.status = "filled"
        else:
            order.status = "partially_filled"

    def _update_position_buy(self, symbol: str, quantity: float, price: float) -> None:
        """매수 시 포지션 업데이트."""
        pos = self._positions.get(symbol)
        if pos is None:
            self._positions[symbol] = _TestPosition(
                symbol=symbol, quantity=quantity, avg_price=price
            )
        else:
            total_qty = pos.quantity + quantity
            pos.avg_price = (
                pos.avg_price * pos.quantity + price * quantity
            ) / total_qty
            pos.quantity = total_qty

    def _update_position_sell(self, symbol: str, quantity: float) -> None:
        """매도 시 포지션 업데이트."""
        pos = self._positions.get(symbol)
        if pos is None:
            msg = f"매도할 포지션 없음: {symbol}"
            raise BrokerError(msg)
        if pos.quantity < quantity:
            msg = f"보유 수량 부족: {symbol} (보유: {pos.quantity}, 매도: {quantity})"
            raise BrokerError(msg)
        pos.quantity -= quantity
