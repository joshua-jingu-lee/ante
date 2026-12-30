"""새 오류를 올리지 않는 어댑터에서 취소의 처리기가 고치기 전과 같다 (#3965).

``fixtures/cancel_cuts_before.json`` 은 표시할 기록의 읽기를 취소의 셈 안으로 옮기기
전에 뜬 것이다. 이벤트의 열, 어댑터의 부름, 올라간 예외, 양보의 수가 같다.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit import _cancel_cut_table as cuts
from tests.unit import _mode_gate_table as gate

BEFORE = Path(__file__).resolve().parents[1] / "fixtures" / "cancel_cuts_before.json"


async def test_every_cut_and_failed_read_ends_as_before(tmp_path: Path) -> None:
    before = gate.unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    now = await cuts.table(tmp_path / "table.db")
    assert set(now) == set(before)
    assert [cell for cell in before if before[cell] != now[cell]] == []
    assert len(before) == 1150


def test_a_failed_read_still_sends_the_cancel() -> None:
    """표시할 기록을 읽지 못해도 증권사에 보낸다. 표가 그것을 담는지 본다."""
    before = gate.unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    cell = before["열린 매수 / cancel / ok / OSError 1"]
    assert "어댑터: cancel_order(" in cell
    assert "OrderCancelledEvent" in cell
