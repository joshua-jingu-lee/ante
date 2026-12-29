"""열린 차단기가 막은 지정가의 취소가 그 뒤에 다시 나가는가 (#3951)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit._halt_lanes import HALTS, OK, STRATEGY, halted


@pytest.mark.parametrize("how", HALTS)
async def test_a_cancel_the_open_breaker_blocked_goes_out_after_the_halt(
    tmp_path: Path, how: str
) -> None:
    """정지, 삭제, 계좌의 정지가 거두지 못한 주문은 남은 주문의 회차가 거둔다."""
    seen = await halted(tmp_path / "ledger.db", how, [("limit", OK)], opened_ago=0.0)
    assert (seen.first, seen.status) == ([None], ["open"])
    assert seen.later == ["cancelled"]


async def test_a_cancel_of_a_running_strategy_is_not_sent_again(
    tmp_path: Path,
) -> None:
    """실행 중인 봇의 전략이 낸 취소가 막히면 다시 낼지는 전략이 정한다."""
    path = tmp_path / "ledger.db"
    seen = await halted(path, STRATEGY, [("limit", OK)], opened_ago=0.0)
    assert (seen.first, seen.status) == ([None], ["open"])
    assert seen.later == ["open"]
