"""이어서 막힌 매수의 뒤에 매도와 취소가 나가지 않는 꼴은 하나뿐이다 (#4000).

스펙 rule-engine 07의 「차단기의 대가」의 짝이다. 표는 ``_read_deadline_busy.py`` 이고,
고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit._leftover_rig import rounds
from tests.unit._read_deadline import ACTS, REQUEST
from tests.unit._read_deadline_busy import (
    BOTH,
    BUSY,
    CELLS,
    IDLE,
    SYNCED,
    TABLE,
    touched,
)
from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import Hands

HIDDEN = {f"{REQUEST} / {busy} / {act}" for busy in (BUSY, BOTH) for act in ACTS}
"""고치기 전과 다른 꼴 하나. 이력의 조회의 실패가 차단기에 적히고, 그 셈을 지울 다른
요청의 성공이 없다(잔고의 조회가 함께 실패해도 같다)."""


async def test_a_sell_or_a_cancel_is_kept_in_only_where_the_breaker_opens(
    tmp_path: Path,
) -> None:
    """다른 고장과, 매수를 내지 않는 전략과, 잔고의 동기화가 성공하는 동안에는 같다."""
    was = json.loads(TABLE.read_text(encoding="utf-8"))
    assert was.keys() == set(CELLS)
    found = {cell: await touched(tmp_path, cell) for cell in CELLS}
    kept = {cell for cell in CELLS if found[cell][0] != was[cell][0]}
    assert kept == HIDDEN
    for cell in HIDDEN:
        with_sync = cell.replace(BOTH, BUSY).replace(BUSY, SYNCED)
        assert found[with_sync][0] == was[with_sync][0] == 1, "다른 성공이 셈을 지운다"
        without = cell.replace(BOTH, BUSY).replace(BUSY, IDLE)
        assert (was[cell][0], found[cell][0]) == (1, 0), cell
        assert found[without] == was[without] == [0, 0], "매수가 없으면 같다"


async def test_the_cancel_of_a_stop_is_sent_again(tmp_path: Path) -> None:
    """차단기가 연 동안 나가지 않은 정지의 취소는 남은 주문의 정리가 다시 낸다."""
    cell = f"{REQUEST} / {BUSY} / 봇의 정지"

    async def later(at: Revised, hands: Hands) -> None:
        for _ in range(3):
            await rounds(at.desk, hands)

    again = tmp_path / "again"
    again.mkdir()
    assert (await touched(tmp_path, cell))[0] == 0
    assert (await touched(again, cell, later))[0] == 1
