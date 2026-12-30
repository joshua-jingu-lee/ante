"""조회만 실패하는 동안 매도와 취소와 정지의 취소가 나가고 매수는 전과 같다 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 짝이다. 틀은 ``_queries_down.py`` 이고
고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import CircuitOpenError
from tests.unit._breaker_matrix import AnyWire, ready
from tests.unit._queries_down import (
    ACTS,
    BEFORE,
    CELLS,
    MODIFY,
    OK,
    SILENT,
    touched,
)
from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import SYMBOL, UNKNOWN

SELLS = tuple(act for act in ACTS if act.endswith("매도"))


def _buys(book: list[Any]) -> list[Any]:
    """장부의 매수의 종목. 열렸는지는 뺀다."""
    return [symbol for symbol, side, _ in book if side == "02"]


async def test_the_sells_and_cancels_leave_and_no_buy_is_added(tmp_path: Path) -> None:
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert before.keys() == set(CELLS)
    for cell in CELLS:
        act, answer = cell.split(" / ")
        was, now = before[cell], await touched(tmp_path, cell)
        assert (now["bought"], now["breaker"]) == (was["bought"], was["breaker"]), cell
        assert _buys(now["book"]) == _buys(was["book"]), cell
        assert was["reached"] == 0, cell
        if act == MODIFY:
            # 정정은 열린 차단기에 전처럼 막힌다
            assert now == was, cell
            continue
        assert now["reached"] == 1, cell
        if answer == SILENT:
            assert now["book"] == was["book"], cell
        elif act in SELLS:
            assert [SYMBOL, "01", True] in now["book"], cell
        else:
            opened = [o for o in was["book"] if o[0] == SYMBOL and o[2]]
            assert opened, cell
            assert not [o for o in now["book"] if o[0] == SYMBOL and o[2]], cell


@pytest.mark.parametrize("act", SELLS)
@pytest.mark.parametrize("answer", [OK, SILENT])
async def test_a_sell_without_an_answer_is_told_and_kept_as_unknown(
    tmp_path: Path, act: str, answer: str
) -> None:
    """지나간 매도가 답을 받지 못하면 미상의 알림이 한 번 나고 제출의 기록이 남는다."""
    seen: dict[str, Any] = {}

    async def later(at: Revised) -> None:
        seen["told"] = at.desk.titles().count(UNKNOWN)
        seen["rows"] = await at.desk.db.fetch_all(
            "SELECT side, broker_order_id FROM order_submissions WHERE side = 'sell'"
        )

    await touched(tmp_path, f"{act} / {answer}", later)
    lost = answer == SILENT
    assert seen["told"] == lost
    rows = [(row["side"], row["broker_order_id"]) for row in seen["rows"]]
    assert rows == ([("sell", None)] if lost else [])


async def test_the_queries_an_order_waits_for_are_still_blocked() -> None:
    """살아 있는 번호를 찾는 조회와 시세의 조회는 조회의 실패로 열린 차단기에 막힌다."""
    wire = AnyWire()
    made = ready(wire)
    while made.circuit_breaker._state != "open":
        made.circuit_breaker.record_failure()
    with pytest.raises(CircuitOpenError):
        await made.living_orders()
    with pytest.raises(CircuitOpenError):
        await made.get_current_price("005930")
    assert wire.sent == []
    assert await made.place_order("005930", "sell", 1.0)
    assert len(wire.sent) == 1
