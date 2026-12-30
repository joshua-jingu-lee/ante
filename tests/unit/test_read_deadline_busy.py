"""폴이 이어서 실패해도 매도와 취소는 나가고, 정정은 막히는 칸이 있다 (#4000, #4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 「남는 것」의 정정의 짝이다. 표는
``_read_deadline_busy.py`` 이고, 고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import json
from pathlib import Path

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

MODIFY = "정정"
KEPT = {f"{REQUEST} / {busy} / {MODIFY}" for busy in (BUSY, BOTH)}
"""전에 나가던 것이 막힌 칸. 이력의 조회의 실패가 차단기에 적히고, 그 셈을 지울 다른
요청의 성공이 없다(잔고의 조회가 함께 실패해도 같다). 정정은 열린 차단기에 막힌다."""
FREED = {f"{REQUEST} / {IDLE} / {act}" for act in ACTS if act != MODIFY}
"전에 막히던 것이 나가는 칸. 매수가 없어 전부터 차단기가 열렸고, 이제 지나간다."


async def test_only_a_modify_is_kept_in_where_the_breaker_opens(tmp_path: Path) -> None:
    """다른 고장과 잔고의 동기화가 성공하는 동안에는 같고, 매도와 취소는 모두 나간다."""
    was = json.loads(TABLE.read_text(encoding="utf-8"))
    assert was.keys() == set(CELLS)
    found = {cell: await touched(tmp_path, cell) for cell in CELLS}
    assert {c for c in CELLS if found[c][0] < was[c][0]} == KEPT
    assert {c for c in CELLS if found[c][0] > was[c][0]} == FREED
    assert {c for c in CELLS if not found[c][0] and not c.endswith(MODIFY)} == set()
    for cell in KEPT:
        with_sync = cell.replace(BOTH, BUSY).replace(BUSY, SYNCED)
        assert found[with_sync][0] == was[with_sync][0] == 1, "다른 성공이 셈을 지운다"
