"""오늘의 이력이 고장 난 계좌의 주문 (#4000). 표는 ``_excuse_orders.py``."""

from __future__ import annotations

from pathlib import Path

from tests.unit._excuse_orders import compared, sent_table
from tests.unit._excuse_table import TODAY
from tests.unit._stop_limit_rig import Hands, hands

__all__ = ["hands"]


async def test_only_the_buys_of_a_blind_rule_are_stopped(
    tmp_path: Path, hands: Hands
) -> None:
    """앞의 두 소스와 견줘, 매도와 취소는 막히지 않고 매수는 까닭이 있는 규칙만 막는다.

    차단기가 막던 것이 다시 나가는 매수는 가용이 사실보다 크지 않다.
    """
    wrong, restored, over = compared(TODAY, await sent_table(tmp_path, TODAY, hands))
    assert wrong == []
    assert over == set()
    assert restored == 0
