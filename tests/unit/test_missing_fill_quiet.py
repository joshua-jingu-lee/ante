"""가짜 증권사와 가상 계좌에서는 빠진 체결의 관문이 막지 않는다 (#4000).

다섯 규칙을 넉넉한 한도로 켠 채 보통의 하루와 날의 바뀜과 다시 띄움을 지난다.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.broker.mock import FillMode
from ante.core import clock
from ante.eventbus.events import OrderRejectedEvent, OrderSubmittedEvent
from ante.rule.engine import RuleEngine
from ante.rule.global_rules import DailyLossLimitRule, TotalExposureLimitRule
from ante.rule.strategy_rules import (
    PositionSizeRule,
    TradeFrequencyRule,
    UnrealizedLossLimitRule,
)
from ante.trade.performance import PerformanceTracker
from ante.trade.service import TradeService
from tests.unit._fill_verdicts import SELL, SYMBOL_APART, judged
from tests.unit._readiness_gate_helpers import ready_registry
from tests.unit._stop_limit_rig import ACCOUNT, SYMBOL, Hands, hands, signal, within
from tests.unit._unfit_rig import DAY, polled
from tests.unit._virtual_ending_rig import virtual_ends
from tests.unit.test_whole_fills_unchanged import faked, mock_broker, simulated

__all__ = ["hands"]


def _use(engine: RuleEngine) -> None:
    engine.clear_rules()
    for rule in (
        DailyLossLimitRule("a", {"max_daily_loss_percent": 1.0}),
        TotalExposureLimitRule("b", {"max_exposure_percent": 1.0}),
        TradeFrequencyRule("c", {"max_trades_per_hour": 1000}),
    ):
        engine.add_account_rule(rule)
    for kind in (PositionSizeRule, UnrealizedLossLimitRule):
        engine.add_strategy_rule("s1", kind(kind.__name__, {}))


BROKERS = {
    **{f"mock-{mode.value}": mode for mode in FillMode},
    "test": None,
}


@pytest.mark.parametrize("name", BROKERS)
async def test_an_ordinary_day_of_a_fake_broker_is_never_stopped(
    tmp_path: Path, hands: Hands, name: str
) -> None:
    mode = BROKERS[name]
    broker: Any = simulated() if mode is None else mock_broker(mode)
    symbol = SYMBOL if mode else "000001"
    if mode is None:
        buyable = broker.get_buyable
        broker.get_buyable = lambda *_a, **_k: buyable(symbol)
    refused: list[str] = []
    submitted = 0

    async with faked(tmp_path / "day.db", hands, broker) as at:

        async def bought(*kinds: str) -> None:
            nonlocal submitted
            desk = at.desk
            _use(desk.engine)
            desk.treasury._sync_interval_seconds = 10**9
            await within(desk.treasury._do_sync(desk.broker, desk.positions))
            for kind in kinds:
                await desk.give(replace(signal(kind, quantity=1.0), symbol=symbol))
                await polled(at)
            refused.extend(e.reason for e in desk.seen[OrderRejectedEvent])
            submitted += len(desk.seen[OrderSubmittedEvent])
            desk.forget()

        await bought("limit", "market")
        for _ in range(3):
            hands.clock.advance(60)
            await polled(at)
        await bought("market")
        hands.clock.advance(DAY)
        await polled(at)
        await bought("limit")
        for boot in range(2):
            at.desk = await _again(at, hands)
            await bought("market")
            hands.clock.advance(DAY * boot)
            await polled(at)
        await bought("market")
        assert at.desk.tracker.doubts(ACCOUNT) == []
    assert [r for r in refused if r.startswith("fills_unsettled")] == []
    assert submitted >= 4 or name == "mock-reject"


async def _again(at: Any, hands: Hands) -> Any:
    """같은 DB와 증권사로 다시 띄우고, 거래의 앞에 카치업을 한 번 돈다."""
    old = at.desk
    await within(old.shut())
    made = Hands(old.path)
    made.clock, made.broker, made.exchange = hands.clock, old.broker, old.exchange
    made.opened = [old]
    desk = await made.boot(start=True)
    hands.opened.append(desk)
    await within(desk.poller.catch_up_once())
    return desk


async def test_a_virtual_account_has_no_doubt(tmp_path: Path) -> None:
    """가상의 체결은 추적을 거치지 않고 폴러도 없어 까닭이 없다. 매수와 매도가 모두
    지나가고, 시간이 지나도 읽기의 기한이 서지 않는다."""
    async with virtual_ends(tmp_path / "virtual.db") as made:
        stack = made.stack
        engine = RuleEngine(
            stack.bus,
            account_id=ACCOUNT,
            account_service=stack.accounts,
            treasury=stack.treasury,
            trade_service=TradeService(
                stack.recorder, stack.positions, PerformanceTracker(stack.db)
            ),
            order_tracker=stack.tracker,
            runtime_readiness=ready_registry(ACCOUNT, broker_type="test"),
        )
        engine.add_account_rule(DailyLossLimitRule("a", {}))
        hand: Any = clock._current
        for side in ("buy", "sell"):
            await made.publish(made.ready("limit", side))
            hand.advance(DAY)
            assert stack.tracker.doubts(ACCOUNT) == []
            desk: Any = SimpleNamespace(engine=engine)
            for order in (SYMBOL_APART, SELL):
                assert await judged(desk, order) == ""
