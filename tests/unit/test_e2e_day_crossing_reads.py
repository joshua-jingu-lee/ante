"""날을 넘는 재기동의 시나리오가 CLI의 실제 출력을 읽는다 (#3826). 서버 없이 돈다.

시나리오의 함수를 그대로 끝까지 부른다. 데몬이 꺼져 있어도 도는 명령은 하네스가 실제
CLI로 돌린다. 데몬이 있어야 하는 명령(``RUNTIME``)은 대역이 받고, 데몬이 남길 거래와
스냅샷의 행은 제품의 기록기로 넣는다. 그래서 판정이 아니라 읽는 자리를 본다.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Coroutine, Iterator
from datetime import timedelta
from typing import Any

import pytest

from ante.contracts.cli_registry import all_contracts
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import OrderRejectedEvent
from ante.trade.fill_applier import FillApplier
from ante.trade.fill_outbox import FillOutbox
from ante.trade.order_tracker import OrderTracker
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from tests.e2e import harness
from tests.e2e import test_day_crossing_restart as scenario
from tests.e2e.harness import DaemonHarness
from tests.e2e.strategies import loss_round_trip as strategy

RUNTIME = {
    ("bot", "create"),
    ("bot", "start"),
    ("bot", "stop"),
    ("treasury", "allocate"),
}
ORDER = {
    "account_id": "test",
    "bot_id": scenario.BOT_ID,
    "strategy_id": "e2e_loss_round_trip_v0.1.0",
    "symbol": strategy.SYMBOL,
    "quantity": 1.0,
    "order_type": "limit",
    "exchange": "TEST",
}


async def _round_trip(env: DaemonHarness, db: Database, bus: EventBus) -> None:
    """매수와 매도의 체결을 제품의 체결 기록으로 남긴다."""
    positions, tracker, outbox = PositionHistory(db), OrderTracker(db), FillOutbox(db)
    for service in (positions, tracker, outbox):
        await service.initialize()
    applier = FillApplier(
        db=db,
        order_tracker=tracker,
        position_history=positions,
        eventbus=bus,
        outbox=outbox,
    )
    cost = strategy.SELL_PRICE * scenario.SELL_COST_RATE
    for step, (side, price, commission) in enumerate(
        (("buy", strategy.BUY_PRICE, 0.0), ("sell", strategy.SELL_PRICE, cost))
    ):
        at = env.now() + timedelta(seconds=step)
        await applier.apply_direct_fill(
            **ORDER,
            order_id=f"{side}-{at.isoformat()}",
            side=side,
            price=float(price),
            commission=commission,
            timestamp=at,
        )


async def _rejection(env: DaemonHarness, db: Database, bus: EventBus) -> None:
    reason = f"{scenario.OVER_LIMIT}. Buy orders blocked."
    await bus.publish(
        OrderRejectedEvent(
            **ORDER,
            side="buy",
            price=float(strategy.BUY_PRICE),
            reason=reason,
            timestamp=env.now(),
        )
    )


Step = Callable[[DaemonHarness, Database, EventBus], Coroutine[Any, Any, None]]


def _record(env: DaemonHarness, step: Step) -> None:
    async def _run() -> None:
        db, bus = Database(str(env.db_path)), EventBus()
        await db.connect()
        try:
            positions = PositionHistory(db)
            await positions.initialize()
            recorder = TradeRecorder(db, positions)
            await recorder.initialize()
            recorder.subscribe(bus)
            await step(env, db, bus)
        finally:
            await db.close()

    asyncio.run(_run())


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    """데몬만 대역인 하네스. ``cleanup``은 신호를 다루므로 부르지 않는다."""
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    real_cli = made.cli
    boots: list[Step] = [_round_trip, _round_trip, _rejection]

    def _cli(*args: str, **kwargs: Any) -> Any:
        if args[:2] not in RUNTIME:
            return real_cli(*args, **kwargs)
        if args[:2] == ("bot", "start"):
            first = len(boots) == 3
            _record(made, boots.pop(0))
            if first:
                day = made.now().astimezone(scenario.KST).date() - scenario.DAY
                harness.insert_snapshot(made.db_path, "test", day, scenario.TOTAL_ASSET)
        return {}

    monkeypatch.setattr(made, "cli", _cli)
    monkeypatch.setattr(made, "start", lambda: 0.0)
    monkeypatch.setattr(made, "stop", lambda: 0)
    monkeypatch.setattr(scenario, "ORDER_SECONDS", 0.0)
    monkeypatch.setattr(scenario, "SNAPSHOT_SECONDS", 0.0)
    try:
        yield made
    finally:
        shutil.rmtree(made.root)


def test_the_scenario_reads_what_the_cli_prints(env: DaemonHarness) -> None:
    """기다림의 기한은 0이다. 행은 첫 읽기의 앞에 이미 있다."""
    scenario.test_yesterdays_snapshot_limits_todays_loss_after_a_restart(env)
    assert env.clock_pids()


def test_only_commands_that_need_the_daemon_are_faked() -> None:
    execution = {c.path: c.execution for c in all_contracts()}
    assert {execution[path] for path in RUNTIME} == {"runtime_ipc"}
