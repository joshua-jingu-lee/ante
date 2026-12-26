"""규칙의 한도 0은 가장 엄한 한도이고 매도와 취소를 막지 않는다 (#3765).

스펙: ``docs/specs/rule-engine/06-rule-catalog.md`` 「한도 0」. 판정의 표
(유형마다의 값과 주문의 종류마다의 칸)를 그대로 칸으로 둔다. 주문의 길은 실제 규칙
엔진, 자금 관리, 추적기, 스탑 관리자, 게이트웨이와 SQLite DB 위에서 보고 증권사만
가짜다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.core import clock
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderModifyEvent,
    OrderRequestEvent,
)
from ante.gateway import APIGateway, RateLimitConfig
from ante.gateway.stop_order import StopOrderManager
from ante.rule.base import RuleContext, RuleResult
from ante.rule.config_update import update_account_rule_config
from ante.rule.engine import RULE_REGISTRY, RuleEngine
from tests.unit import test_strategy_rules_persisted as persisted
from tests.unit._readiness_gate_helpers import ready_registry
from tests.unit.test_bot_delete_pending_submit import SubmitRig
from tests.unit.test_bot_gateway_refusal import ORDER
from tests.unit.test_bot_manager_supervised import BOT as RIG_BOT
from tests.unit.test_bot_manager_supervised import Idle
from tests.unit.test_main_startup_ordering import boot_failure  # noqa: F401
from tests.unit.test_rule_config_keys_2583 import KEY1, _toml_seed, _World
from tests.unit.test_rule_engine_holdings_price_3102 import ACCT, BOT, A, _Clock
from tests.unit.test_rule_modify_unrealized_3117 import _M
from tests.unit.test_strategy_rules_persisted import daemon  # noqa: F401

SIZE = "Position size would exceed limit"
PERCENT = "max_position_percent"
AMOUNT = "max_position_amount"
P, R = "통과", "거부"
BUDGET = 1_000_000.0
PRICE = 10_000.0


def _engine(*rules: dict[str, Any], strategy: bool = False) -> RuleEngine:
    engine = RuleEngine(EventBus(), account_id="acc1")
    if strategy:
        engine.load_strategy_rules_from_config("s1", list(rules))
    else:
        engine.load_rules_from_config(list(rules))
    return engine


def _judge(engine: RuleEngine, *, recent: int = 0, **kw: Any) -> str:
    values: dict[str, Any] = {
        "side": "buy",
        "quantity": 1.0,
        "price": 500_000.0,
        "current_price": 500_000.0,
        "order_type": "limit",
        "bot_allocated_budget": BUDGET,
        "total_asset": 10_000_000.0,
        "prev_day_total_asset": 10_000_000.0,
        **kw,
    }
    context = RuleContext(
        bot_id="bot1",
        account_id="acc1",
        strategy_id="s1",
        symbol=A,
        metadata={
            "recent_trade_count": recent,
            "current_time": datetime(2026, 12, 23, 10, 0),
        },
        **values,
    )
    return P if engine.evaluate(context).overall_result is RuleResult.PASS else R


# ── 유형마다의 0과 경계값 ──

NO = "설정이 거부"
LOSS = {"daily_pnl": -1.0, "unrealized_pnl": -1.0}
BIG_LOSS = {"daily_pnl": -10_000_001.0, "unrealized_pnl": -1_000_001.0}
Cell = str | tuple[str, str, str, str]
UNSET = object()
ONLY_LOSS = (P, R, R, P)
ONLY_BIG_LOSS = (P, P, R, P)
ALWAYS = (R, R, R, R)
NEVER = (P, P, P, P)
AFTER_ONE = (P, P, P, R)

GRID: dict[str, dict[str, list[tuple[Any, Cell]]]] = {
    "daily_loss_limit": {
        "max_daily_loss_percent": [
            (-0.01, NO),
            (0, ONLY_LOSS),
            (0.0, ONLY_LOSS),
            (-0.0, ONLY_LOSS),
            (1e-9, ONLY_LOSS),
            (1, ONLY_BIG_LOSS),
            (1.01, NO),
            (UNSET, ONLY_BIG_LOSS),
        ],
    },
    "total_exposure_limit": {
        "max_exposure_percent": [
            (-0.01, NO),
            (0, ALWAYS),
            (0.0, ALWAYS),
            (-0.0, ALWAYS),
            (1e-9, ALWAYS),
            (1, NEVER),
            (1.01, NO),
            (UNSET, NEVER),
        ],
        "max_exposure_amount": [
            (-1, NO),
            (0, ALWAYS),
            (0.0, ALWAYS),
            (-0.0, ALWAYS),
            (1e-9, ALWAYS),
            (1, ALWAYS),
            (100, ALWAYS),
            (1e300, NEVER),
            (UNSET, NEVER),
        ],
    },
    "position_size": {
        PERCENT: [
            (-0.01, NO),
            (0, ALWAYS),
            (0.0, ALWAYS),
            (-0.0, ALWAYS),
            (1e-9, ALWAYS),
            (1, NEVER),
            (1.01, NO),
            (UNSET, ALWAYS),
        ],
        AMOUNT: [
            (-1, NO),
            (0, ALWAYS),
            (0.0, ALWAYS),
            (-0.0, ALWAYS),
            (1e-9, ALWAYS),
            (1, ALWAYS),
            (100, ALWAYS),
            (1e300, NEVER),
            (UNSET, NEVER),
        ],
    },
    "unrealized_loss_limit": {
        "max_unrealized_loss_percent": [
            (-0.01, NO),
            (0, ONLY_LOSS),
            (0.0, ONLY_LOSS),
            (-0.0, ONLY_LOSS),
            (1e-9, ONLY_LOSS),
            (1, ONLY_BIG_LOSS),
            (1.01, NO),
            (UNSET, ONLY_BIG_LOSS),
        ],
    },
    "trade_frequency": {
        "max_trades_per_hour": [
            (-1, NO),
            (0, ALWAYS),
            (0.0, ALWAYS),
            (-0.0, ALWAYS),
            (0.5, AFTER_ONE),
            (1, AFTER_ONE),
            (100, NEVER),
            (UNSET, NEVER),
        ],
    },
    "trading_hours": {
        "allowed_hours": [(0, NO), ("", NEVER), (UNSET, NEVER)],
    },
}
"""값마다 매수 넷(손실 없음, 1원의 손실, 한도를 넘는 손실, 체결 한 건 뒤)의 판정."""

BESIDE = {AMOUNT: {PERCENT: 1}}
"""다른 한도가 답을 가리지 않게 함께 두는 값."""


def _name(value: Any) -> str:
    return "unset" if value is UNSET else repr(value)


GRID_CELLS = [
    pytest.param(kind, key, value, expected, id=f"{key}-{_name(value)}")
    for kind, keys in GRID.items()
    for key, cells in keys.items()
    for value, expected in cells
]


@pytest.mark.parametrize("strategy", [False, True], ids=["account", "strategy"])
@pytest.mark.parametrize("kind,key,value,expected", GRID_CELLS)
def test_grid_of_boundary_values(
    kind: str, key: str, value: Any, expected: Cell, strategy: bool
) -> None:
    config = {"type": kind, **BESIDE.get(key, {})}
    if value is not UNSET:
        config[key] = value
    errors = RULE_REGISTRY[kind].config_errors(config)
    if expected == NO:
        assert len(errors) == 1 and errors[0].startswith(key)
        return
    assert errors == []
    engine = _engine(config, strategy=strategy)
    states: list[dict[str, Any]] = [{}, LOSS, BIG_LOSS, {"recent": 1}]
    assert tuple(_judge(engine, **state) for state in states) == expected
    assert [_judge(engine, side="sell", **state) for state in states] == [P] * 4
    off = _engine({**config, "enabled": False}, strategy=strategy)
    assert [_judge(off, **state) for state in states] == [P] * 4


def zero_limits() -> set[str]:
    """설정의 검사가 0을 받는 한도의 키 전부."""
    return {
        key
        for kind, cls in RULE_REGISTRY.items()
        for key in cls.CONFIG_KEYS
        if not cls.config_errors({"type": kind, key: 0})
    }


def test_the_grid_has_every_limit_that_takes_zero() -> None:
    assert set(GRID) == set(RULE_REGISTRY)
    listed = {
        key
        for keys in GRID.values()
        for key, cells in keys.items()
        if any(value == 0 and expected != NO for value, expected in cells)
    }
    assert listed == zero_limits()


@pytest.mark.parametrize(
    "rule,missing",
    [
        (
            {"type": "daily_loss_limit", "max_daily_loss_percent": 0},
            "prev_day_total_asset",
        ),
        (
            {
                "type": "total_exposure_limit",
                "max_exposure_percent": 0,
                "max_exposure_amount": 0,
            },
            "total_asset",
        ),
        (
            {"type": "unrealized_loss_limit", "max_unrealized_loss_percent": 0},
            "bot_allocated_budget",
        ),
    ],
)
def test_the_other_types_skip_without_their_denominator_even_at_zero(
    rule: dict[str, Any], missing: str
) -> None:
    engine = _engine(rule)
    assert _judge(engine, **LOSS) == R
    assert _judge(engine, **LOSS, **{missing: 0.0}) == P


# ── 주문의 종류와 한도의 꼴 ──

Judged = tuple[str, str]
SHAPES: dict[str, tuple[dict[str, float], Judged]] = {
    "percent-0": ({PERCENT: 0}, (R, R)),
    "amount-0": ({AMOUNT: 0}, (R, R)),
    "both-0": ({PERCENT: 0, AMOUNT: 0}, (R, R)),
    "percent-0-amount-tiny": ({PERCENT: 0, AMOUNT: 1}, (R, R)),
    "percent-0-amount-huge": ({PERCENT: 0, AMOUNT: 1e12}, (R, R)),
    "amount-0-percent-tiny": ({PERCENT: 1e-9, AMOUNT: 0}, (R, R)),
    "amount-0-percent-1": ({PERCENT: 1, AMOUNT: 0}, (R, R)),
    "both-tight": ({PERCENT: 0.5, AMOUNT: 1}, (R, R)),
    "both-between": ({PERCENT: 1, AMOUNT: 15_000}, (P, R)),
    "both-wide": ({PERCENT: 1, AMOUNT: 1e12}, (P, P)),
    "none": ({}, (P, R)),
}
"""꼴마다 판정한 크기가 작은 주문(1만)과 보유를 더한 주문(11만)의 답."""

ZERO = [name for name in SHAPES if name.endswith("-0") or "-0-" in name]


class Road(_M):
    """규칙 엔진에서 증권사의 호출까지의 길. 스탑 관리자를 더 잇는다."""

    def __init__(self, db: Database, clk: _Clock) -> None:
        super().__init__(db, clk, live=True)
        self.stops = StopOrderManager(self.bus)
        self.stops._is_in_session = lambda *_a: True  # type: ignore[method-assign]
        self.broker.place_order = AsyncMock(return_value="bk-new")
        self.broker.cancel_order = AsyncMock(return_value=True)
        self.gateway = APIGateway(
            account_service=self.gateway._account_service,
            eventbus=self.bus,
            rate_config=RateLimitConfig(max_requests=1000, window_seconds=60),
            stop_order_manager=self.stops,
            order_tracker=self.tracker,
            runtime_readiness=ready_registry(ACCT),
        )
        self.cancel_failed: list[OrderCancelFailedEvent] = []

    async def start(self, budget: float | None = BUDGET) -> None:
        await super().start(budget)
        self.stops.start()
        self.treasury.set_order_reserve_price_resolver(self._market)
        self.bus.subscribe(OrderCancelFailedEvent, self.cancel_failed.append)

    def rule(self, limits: dict[str, float], *, strategy: bool, **extra: Any) -> None:
        self.engine.clear_rules()
        config = [{"type": "position_size", **limits, **extra}]
        if strategy:
            self.engine.load_strategy_rules_from_config("s1", config)
        else:
            self.engine.load_rules_from_config(config)

    async def ask(self, side: str, kind: str, **kw: Any) -> None:
        await self.bus.publish(
            OrderRequestEvent(
                account_id=ACCT,
                bot_id=BOT,
                strategy_id="s1",
                symbol=A,
                side=side,
                quantity=1.0,
                order_type=kind,
                price=PRICE if kind in ("limit", "stop_limit") else None,
                stop_price=PRICE if kind.startswith("stop") else None,
                **kw,
            )
        )

    async def cancel(self, order_id: str) -> None:
        await self.bus.publish(
            OrderCancelEvent(
                account_id=ACCT, bot_id=BOT, strategy_id="s1", order_id=order_id
            )
        )

    async def tick(self) -> None:
        await self.stops.on_price_update(A, PRICE, account_id=ACCT)

    def went(self) -> int:
        """증권사의 호출과 등록된 스탑의 수."""
        calls = self.broker.place_order, self.broker.modify_order
        sent = sum(c.await_count for c in (*calls, self.broker.cancel_order))
        return sent + len(self.stops.active_orders)

    def refused(self) -> list[str]:
        events = [*self.rejected, *self.modify_rejected]
        return [e.reason for e in events if e.reason.startswith(SIZE)]

    def violations(self) -> int:
        return sum("Rule violation" in e.message for e in self.notifications)


@pytest.fixture
def clk() -> Iterator[_Clock]:
    manual = _Clock(datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC))
    with clock.use_clock(manual):
        yield manual


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(str(tmp_path / "zero.db"))
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
async def road(db: Database, clk: _Clock) -> AsyncIterator[Road]:
    made = Road(db, clk)
    await made.start()
    try:
        yield made
    finally:
        await made.stops.stop()
        await made.engine.aclose()


async def _hold(road: Road) -> None:
    await road.fill(A, 10, PRICE)


async def _open_buy(road: Road) -> None:
    await road.open_order("o-1", A, price=PRICE)


async def _open_sell(road: Road) -> None:
    await road.open_order("o-1", A, side="sell", price=PRICE)


def _registered(side: str, kind: str) -> Callable[[Road], Awaitable[None]]:
    async def prepare(road: Road) -> None:
        await road.ask(side, kind)
        assert len(road.stops.active_orders) == 1

    return prepare


def _ask(side: str, kind: str, **kw: Any) -> Callable[[Road], Awaitable[None]]:
    return lambda road: road.ask(side, kind, **kw)


def _modify(quantity: float) -> Callable[[Road], Awaitable[None]]:
    return lambda road: road.modify("o-1", 9_000.0, quantity)


SMALL, HELD, PASSES = "작은 주문", "보유를 더한 주문", "늘 통과"
Step = Callable[[Road], Awaitable[None]]
ROWS: dict[str, tuple[Step | None, Step, str]] = {
    "first-buy": (None, _ask("buy", "limit"), SMALL),
    "added-buy": (_hold, _ask("buy", "limit"), HELD),
    "market-buy": (None, _ask("buy", "market"), SMALL),
    "added-market-buy": (_hold, _ask("buy", "market"), HELD),
    "stop-limit-buy-registers": (None, _ask("buy", "stop_limit"), SMALL),
    "stop-limit-buy-fires": (_registered("buy", "stop_limit"), Road.tick, SMALL),
    "buy-modify": (_open_buy, _modify(1.0), SMALL),
    "buy-modify-without-quantity": (_open_buy, _modify(0.0), PASSES),
    "sell": (_hold, _ask("sell", "limit"), PASSES),
    "market-sell": (_hold, _ask("sell", "market"), PASSES),
    "liquidation": (
        _hold,
        _ask("sell", "market", reason="liquidation: t"),
        PASSES,
    ),
    "stop-limit-sell-registers": (_hold, _ask("sell", "stop_limit"), PASSES),
    "stop-limit-sell-fires": (_registered("sell", "stop_limit"), Road.tick, PASSES),
    "sell-modify": (_open_sell, _modify(1.0), PASSES),
    "sell-modify-without-quantity": (_open_sell, _modify(0.0), PASSES),
    "buy-cancel": (_open_buy, lambda road: road.cancel("o-1"), PASSES),
    "sell-cancel": (_open_sell, lambda road: road.cancel("o-1"), PASSES),
}

TIERS = pytest.mark.parametrize("strategy", [False, True], ids=["account", "strategy"])


@TIERS
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("row", ROWS)
async def test_each_order_by_each_shape(
    road: Road, row: str, shape: str, strategy: bool
) -> None:
    prepare, act, size = ROWS[row]
    limits, (small, held) = SHAPES[shape]
    expected = {SMALL: small, HELD: held, PASSES: P}[size]
    if prepare is not None:
        await prepare(road)
    road.rule(limits, strategy=strategy)

    await act(road)

    if expected == P:
        assert (road.refused(), road.went()) == ([], 1)
        assert road.rejected == road.modify_rejected == road.cancel_failed == []
        return
    assert road.went() == 0
    assert len(road.refused()) == 1
    if shape in ZERO:
        assert road.refused()[0].endswith("> 0.00")
    assert road.violations() == int(row != "buy-modify")
    assert road.treasury.get_reservations(BOT) == {}


@TIERS
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_plain_stop_is_refused_whatever_the_limit(
    road: Road, shape: str, side: str, strategy: bool
) -> None:
    """일반 스탑은 한도의 꼴과 무관하게 크기의 규칙에 닿기 전에 거부된다."""
    await _hold(road)
    road.rule(SHAPES[shape][0], strategy=strategy)

    await road.ask(side, "stop")

    (rejected,) = road.rejected
    assert rejected.reason.startswith("Order type not accepted by this account: 'stop'")
    assert (road.refused(), road.violations(), road.went()) == ([], 0, 0)
    assert road.treasury.get_reservations(BOT) == {}


@TIERS
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_modify_without_a_record_is_judged_as_not_a_sell(
    road: Road, shape: str, strategy: bool
) -> None:
    """방향을 모르는 정정은 좁은 양수 한도와 같이 답하고 취소는 규칙을 지나지 않는다."""
    limits, (small, _) = SHAPES[shape]
    road.rule(limits, strategy=strategy)
    await road.modify("o-ghost", 9_000.0, 1.0)
    (reason,) = road.modify_reasons()
    by_rule = reason.startswith(SIZE)
    assert by_rule == (small == R)
    assert by_rule or reason == "modify_partial_or_terminal_unsupported"
    await road.cancel("o-ghost")
    assert len(road.cancel_failed) == 1
    assert len(road.refused()) == int(by_rule)
    assert road.went() == 0


@TIERS
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("shape", [*ZERO, "both-tight"])
async def test_a_modify_whose_lookup_failed_once_leaves_the_cancel_open(
    road: Road, shape: str, side: str, strategy: bool
) -> None:
    await road.open_order("o-1", A, side=side, price=PRICE)
    road.rule(SHAPES[shape][0], strategy=strategy)
    lookup = road.tracker.get
    failed = AsyncMock(side_effect=RuntimeError("조회의 가짜 실패"))
    road.tracker.get = failed  # type: ignore[method-assign]
    try:
        await road.modify("o-1", 9_000.0, 1.0)
    finally:
        road.tracker.get = lookup  # type: ignore[method-assign]
    assert failed.await_count == 1
    assert len(road.refused()) == 1 and road.went() == 0

    await road.cancel("o-1")

    assert road.broker.cancel_order.await_count == 1
    assert road.cancel_failed == []


@TIERS
@pytest.mark.parametrize("shape", SHAPES)
async def test_without_a_budget_only_the_zero_rejects(
    db: Database, clk: _Clock, shape: str, strategy: bool
) -> None:
    made = Road(db, clk)
    await made.start(budget=None)
    try:
        made.rule(SHAPES[shape][0], strategy=strategy)
        await made.ask("buy", "limit")
        assert len(made.refused()) == int(shape in ZERO)
        assert len(made.validated) == int(shape not in ZERO)
        assert made.went() == 0
        await made.ask("sell", "market")
        assert made.went() == 1
    finally:
        await made.stops.stop()
        await made.engine.aclose()


ZERO_ITEM = {"type": "position_size", PERCENT: 0}
WIDE_ITEM = {"type": "position_size", PERCENT: 1}
OFF = {"enabled": False}


@pytest.mark.parametrize("strategy", [False, True], ids=["account", "strategy"])
@pytest.mark.parametrize(
    "items,expected",
    [
        ([ZERO_ITEM], R),
        ([{**ZERO_ITEM, **OFF}], P),
        ([WIDE_ITEM, ZERO_ITEM], R),
        ([ZERO_ITEM, WIDE_ITEM], R),
        ([{**WIDE_ITEM, **OFF}, ZERO_ITEM], R),
        ([{**ZERO_ITEM, **OFF}, ZERO_ITEM], R),
        ([WIDE_ITEM, {**ZERO_ITEM, **OFF}], P),
        ([{**ZERO_ITEM, **OFF}, {**ZERO_ITEM, **OFF}], P),
    ],
    ids=[
        "on",
        "off",
        "wide-zero",
        "zero-wide",
        "off-zero",
        "zero-off-zero",
        "wide-zero-off",
        "both-off",
    ],
)
def test_one_enabled_zero_among_the_items_is_enough(
    items: list[dict[str, Any]], expected: str, strategy: bool
) -> None:
    engine = _engine(*items, strategy=strategy)
    assert _judge(engine) == expected
    assert _judge(engine, side="sell") == P


# ── 증권사까지 ──


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[SubmitRig]:
    base = Database(str(tmp_path / "rig.db"))
    await base.connect()
    made = SubmitRig(base, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


def _rules_of(rig: SubmitRig) -> RuleEngine:
    (engine,) = {
        handler.__self__
        for _, handler in rig.bus._handlers[OrderRequestEvent]
        if isinstance(getattr(handler, "__self__", None), RuleEngine)
    }
    return engine


@pytest.mark.parametrize("shape", ZERO)
async def test_zero_keeps_a_supervised_bots_buy_from_the_broker(
    rig: SubmitRig, shape: str
) -> None:
    await rig.rested(Idle)
    await rig.seed(ORDER)
    engine = _rules_of(rig)
    engine.load_rules_from_config([{"type": "position_size", **SHAPES[shape][0]}])

    await rig.ask(side="buy")
    assert rig.broker.placed == []
    assert rig.treasury.get_reservations(RIG_BOT) == {}

    await rig.ask(side="sell")
    assert [p["side"] for p in rig.broker.placed] == ["sell"]
    await rig.ask_cancel()
    assert rig.broker.cancelled == [f"bk-{ORDER}"]

    engine.clear_rules()
    await rig.ask(side="buy")
    assert [p["side"] for p in rig.broker.placed] == ["sell", "buy"]


# ── 0이 서는 길 ──


@pytest.fixture
async def world(db: Database) -> _World:
    made = _World(db)
    await made.dyn.initialize()
    return made


ENABLED = pytest.mark.parametrize("enabled", [True, False], ids=["on", "off"])


def _verdicts(world: _World) -> tuple[str, str]:
    engine = world.engine()
    return _judge(engine), _judge(engine, side="sell")


@ENABLED
@pytest.mark.parametrize("shape", ZERO)
async def test_a_stored_zero_at_startup(
    world: _World, shape: str, enabled: bool
) -> None:
    item = {"type": "position_size", "enabled": enabled, **SHAPES[shape][0]}
    await world.store_raw("acc1", [item])
    await world.start()
    assert _verdicts(world) == (R if enabled else P, P)


@ENABLED
async def test_a_zero_in_the_settings_file(world: _World, enabled: bool) -> None:
    seed = _toml_seed(
        '[accounts.acc1]\nrules = [{ type = "position_size", '
        f"enabled = {str(enabled).lower()}, {PERCENT} = 0.5, {AMOUNT} = 0 }}]\n"
    )
    await world.start(seed)
    assert _verdicts(world) == (R if enabled else P, P)


@pytest.mark.parametrize("shape", ZERO)
async def test_a_zero_set_while_running(world: _World, shape: str) -> None:
    await world.update("position_size", {PERCENT: 1})
    await world.start()
    assert _verdicts(world) == (P, P)
    await world.update("position_size", SHAPES[shape][0])
    assert _verdicts(world) == (R, P)
    await _put(world, {}, enabled=False)
    assert _verdicts(world) == (P, P)


async def test_an_approved_strategy_rule_with_zero(
    daemon: persisted._Daemon,  # noqa: F811
) -> None:
    s = await daemon.start(seed=True)
    await persisted._make_bot(daemon, s)
    await persisted._approve(s, [ZERO_ITEM])
    (reason,) = await persisted._order(s, daemon.strategy_id)
    assert reason.startswith(SIZE)
    await persisted._approve(s, [{**ZERO_ITEM, **OFF}])
    assert await persisted._order(s, daemon.strategy_id) == []


# ── 안내서의 행을 따라 한 끝의 한도 ──


async def _put(
    world: _World,
    params: dict[str, float],
    *,
    enabled: bool | None = None,
    config: Any = None,
) -> dict[str, Any]:
    return await update_account_rule_config(
        account_service=world.account_service,
        dynamic_config=world.dyn,
        account_id="acc1",
        rule_type="position_size",
        params=params,
        changed_by="test",
        enabled=enabled,
        config=config,
    )


def _limit_of(engine: RuleEngine) -> float | None:
    """1만 원 단위로 잰 종목당 한도. 매수가 모두 막히면 0, 끝이 없으면 ``None``."""
    step = 10_000.0
    for count in range(1, 1_001):
        if _judge(engine, quantity=count, current_price=step) == R:
            return (count - 1) * step
    return None


NEW = {PERCENT: 0.3, AMOUNT: 500_000}
STORED: dict[str, dict[str, float]] = {
    "percent-0": {PERCENT: 0},
    "amount-0": {AMOUNT: 0},
    "percent-0-amount-300k": {PERCENT: 0, AMOUNT: 300_000},
    "percent-half-amount-0": {PERCENT: 0.5, AMOUNT: 0},
    "both-0": {PERCENT: 0, AMOUNT: 0},
}
PATHS: dict[str, tuple[float | None, ...]] = {
    "percent-0": (0, 300_000, 300_000, 0, None),
    "amount-0": (0, 300_000, 0, 100_000, None),
    "percent-0-amount-300k": (0, 300_000, 300_000, 0, None),
    "percent-half-amount-0": (0, 300_000, 0, 500_000, None),
    "both-0": (0, 300_000, 0, 0, None),
}
"""저장된 것마다 그대로, 두 키, 비율만, 금액만, ``--disabled`` 뒤의 한도."""


@pytest.mark.parametrize("step", range(5))
@pytest.mark.parametrize("stored", STORED)
async def test_the_limit_after_following_the_guide(
    world: _World, stored: str, step: int
) -> None:
    await world.store_raw("acc1", [{"type": "position_size", **STORED[stored]}])
    if step in (1, 2, 3):
        keys = {1: [PERCENT, AMOUNT], 2: [PERCENT], 3: [AMOUNT]}[step]
        await _put(world, {key: NEW[key] for key in keys})
    elif step == 4:
        await _put(world, {}, enabled=False)
    await world.start()
    assert _limit_of(world.engine()) == PATHS[stored][step]
    assert _judge(world.engine(), side="sell") == P


@ENABLED
async def test_the_zero_of_a_second_item_survives_the_update(
    world: _World, enabled: bool
) -> None:
    second = {**ZERO_ITEM, "enabled": True}
    await world.store_raw("acc1", [dict(WIDE_ITEM), second])
    await _put(world, {PERCENT: 1}, enabled=enabled)
    assert json.loads(await world.raw() or "null")[1] == second
    await world.start()
    assert _verdicts(world) == (R, P)


async def test_the_settings_file_is_read_when_nothing_is_stored(world: _World) -> None:
    fixed = _toml_seed(
        f'[accounts.acc1]\nrules = [{{ type = "position_size", {PERCENT} = 0.3, '
        f"{AMOUNT} = 500000 }}]\n"
    )
    await world.start(fixed)
    assert _limit_of(world.engine()) == 300_000
    assert await world.dyn.exists(KEY1) is False


async def test_the_modify_rows_leave_the_side_to_the_engine(road: Road) -> None:
    sides: list[str] = []
    for priority in (2000, -1000):
        road.bus.subscribe(
            OrderModifyEvent, lambda e: sides.append(e.side), priority=priority
        )
    await _open_sell(road)
    await _modify(1.0)(road)
    assert sides == ["", "sell"]
