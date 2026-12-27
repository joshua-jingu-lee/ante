"""실전 꼴의 ``mock`` 시나리오의 정지용 봇을 서버 없이 돌려 기대를 견준다 (#3867).

시나리오가 쓰는 전략의 글과 읽는 함수를 그대로 쓴다. 봇부터 추적기까지 실제이고 증권사는
시나리오와 같은 ``mock`` 어댑터다. 데몬과 CLI는 없다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ante.broker.mock import MockBrokerAdapter
from ante.strategy.loader import StrategyLoader
from ante.strategy.validator import StrategyValidator
from tests.e2e import test_mock_live_fills as scenario
from tests.e2e.judges import judge_ledger
from tests.unit._stop_limit_rig import ACCOUNT, BOT, Hands, hands

__all__ = ["hands"]


def source(case: scenario.LiveCase, folder: Path) -> Path:
    file = folder / f"{case.strategy_name}.py"
    file.write_text(scenario._strategy_source(case), encoding="utf-8")
    return file


@pytest.mark.parametrize("case", scenario.CASES, ids=lambda c: c.account_id)
def test_each_strategy_passes_the_validator(
    case: scenario.LiveCase, tmp_path: Path
) -> None:
    result = StrategyValidator(check_meta_format=True).validate(source(case, tmp_path))
    assert (result.valid, result.errors) == (True, [])


def test_only_the_stopped_case_hangs_a_stop_limit() -> None:
    assert [c.stop_quantity for c in scenario.CASES] == [0, 0, 0, 0, 2]
    amounts = [c.order_amount for c in scenario.CASES]
    assert amounts == [20_000.0, 40_000.0, 30_000.0, 50_000.0, 84_200.0]
    assert [c.reserved for c in scenario.CASES] == pytest.approx(
        [20_003.0, 40_006.0, 30_004.5, 50_007.5, 84_212.63]
    )


async def test_the_stopped_bot_reserves_both_and_cancels_both(
    hands: Hands, tmp_path: Path
) -> None:
    """두 금액의 합이 예약되고, 정지가 둘을 취소하고, 예약이 0이다."""
    case = scenario.STOPPED
    hands.broker = MockBrokerAdapter(
        {
            "prices": {scenario.SYMBOL: scenario.PRICE},
            "fill_mode": case.fill_mode,
            "delay_polls": scenario.DELAY_POLLS,
        }
    )
    desk = await hands.boot(StrategyLoader.load(source(case, tmp_path)))
    await desk.step()

    assert sum(desk.reserved().values()) == pytest.approx(case.reserved)
    assert scenario._open_orders(hands.path, BOT) == [
        ("limit", None),
        ("stop_limit", float(scenario.STOP_PRICE)),
    ]
    assert judge_ledger(hands.path) == []

    cleanup = await desk.stop()
    assert (cleanup.payload()["cancelled"], cleanup.payload()["failed"]) == (2, 0)
    assert scenario._open_orders(hands.path, BOT) == []
    assert desk.reserved() == {}
    budget = desk.treasury.get_budget(BOT)
    assert budget is not None
    assert budget.reserved == scenario.NOTHING
    trades = await desk.trades.get_trades(account_id=ACCOUNT, bot_id=BOT)
    assert [str(t.status) for t in trades] == ["cancelled"] * 2
    for _ in range(3):
        await desk.poll()
    assert await desk.trades.get_trades(account_id=ACCOUNT, bot_id=BOT) == trades
    assert judge_ledger(hands.path) == []
