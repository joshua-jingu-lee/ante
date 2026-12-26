"""버리는 브랜치에만 있다: 정산 전에 서버까지 멈춘 DB를 공통 판정이 본다 (#3829).

파일의 이름 때문에 보통의 e2e 실행은 모으지 않는다. 임시 단계가 경로로 부른다.
"""

from __future__ import annotations

import pytest

from tests.e2e import test_stop_before_settlement as scenario
from tests.e2e.harness import DaemonHarness


@pytest.mark.parametrize(
    "cell", [scenario.VIRTUAL, scenario.LIVE], ids=["virtual", "mock-live"]
)
def test_a_shutdown_before_the_settlement_leaves_the_reservation(
    daemon: DaemonHarness, cell: scenario.Cell
) -> None:
    """붙든 채 봇과 서버를 멈춘다. 끝의 DB에 예약과 미발행 행이 남는다."""
    scenario._run_bot(daemon, cell)
    before, after = cell.entries
    scenario._held_since(daemon, before, cell.seconds)
    daemon.cli("bot", "stop", scenario.BOT_ID)
    scenario._held_since(daemon, after, scenario.SETTLE_SECONDS)
    seen = {"stopped: funds": scenario._funds(daemon, cell)}
    seen["daemon stop"] = daemon.stop()  # type: ignore[assignment]
    seen["left: funds"] = scenario._funds(daemon, cell)
    scenario.assert_outcome(
        seen,
        {
            "stopped: funds": scenario.RESERVED,
            "daemon stop": 0,
            "left: funds": scenario.RESERVED,
        },
    )
