"""거절 시나리오가 CLI의 실제 출력에서 값을 꺼낸다 (#3853). 서버 없이 돈다.

``strategies/refused_types_once.py`` 의 신호를 실제 규칙 엔진에 흘려 거래 행을 남기고,
시나리오의 읽는 함수가 실제 CLI의 출력에서 기대와 같은 값을 꺼내는지 본다.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.core.database import Database
from ante.eventbus.events import OrderFilledEvent
from ante.trade.position import PositionHistory
from ante.trade.recorder import TradeRecorder
from tests.e2e import harness
from tests.e2e import test_rejections as scenario
from tests.e2e.harness import DaemonHarness
from tests.e2e.strategies.refused_types_once import RefusedTypesOnce
from tests.unit._order_type_chain import ACCT, BOT, Chain
from tests.unit._readiness_gate_helpers import make_account


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[DaemonHarness]:
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    try:
        made.init()
        yield made
    finally:
        shutil.rmtree(made.root)


async def _trade(env: DaemonHarness, *, extra: str | None = None) -> None:
    """전략의 신호와, 주면 ``extra`` 유형의 매수를 가상 계좌의 길에 흘린다."""
    db = Database(str(env.db_path))
    await db.connect()
    try:
        positions = PositionHistory(db)
        await positions.initialize()
        recorder = TradeRecorder(db, positions)
        await recorder.initialize()
        account = make_account(
            ACCT, broker_type="test", trading_mode=TradingMode.VIRTUAL
        )
        chain = Chain(db, account)
        recorder.subscribe(chain.bus)
        await chain.start()
        strategy: Any = object.__new__(RefusedTypesOnce)
        assert len(signals := await strategy.on_step({})) == 3
        assert await strategy.on_step({}) == []
        for signal in signals:
            await chain.ask(
                signal.order_type,
                signal.side,
                price=signal.price,
                stop_price=signal.stop_price,
                exchange="TEST",
            )
        if extra is not None:
            await chain.ask(extra, "buy")
            assert len(chain.seen[OrderFilledEvent]) == 1
        await chain.stops.stop()
    finally:
        await db.close()


def test_the_scenario_reads_the_refusals_the_cli_prints(env: DaemonHarness) -> None:
    asyncio.run(_trade(env))

    outcome = scenario._settled(env, BOT, len(scenario.TYPE_REFUSALS))

    assert (outcome["fills"], outcome["others"]) == (0, [])
    assert scenario._reasons(env, outcome["rejected"]) == scenario.TYPE_REFUSALS


def test_the_scenario_notices_an_order_that_went_through(env: DaemonHarness) -> None:
    """체결된 주문이 있으면 시나리오가 읽는 체결의 수가 0이 아니다."""
    asyncio.run(_trade(env, extra="market"))

    assert scenario._outcome(env, BOT)["fills"] == 1
