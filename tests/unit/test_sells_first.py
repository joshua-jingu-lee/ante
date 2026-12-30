"""거부된 매도들의 뒤에 낸 취소가 늦는 만큼은 닫힌 차단기의 것이다 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 「남는 것」의 짝이다. 열린 차단기를
지나간 매도는 보통의 새 주문의 규칙 그대로 되풀이한다. 틀은 ``_sells_first.py`` 다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit._halt_lanes import CLOSED
from tests.unit._sells_first import (
    BEFORE,
    BUSY,
    CELLS,
    COUNTS,
    LIMIT,
    PERMANENT,
    STOP_LIMIT,
    UNREGISTERED,
    measured,
    named,
)

REPEATS = 1.0 + 2.0 + 4.0 + 4 * 0.1
"매도 하나의 되풀이의 상한: 시도 사이의 쉼 셋과 답 넷."
SLOT = 1.15 + 0.1
KINDS = {
    LIMIT: (UNREGISTERED, BUSY),
    STOP_LIMIT: (BUSY,),
}
"유형마다 다시 보낼 거부. 스톱지정가는 등록되지 않은 거부를 다시 보내지 않는다."


def _before() -> dict[str, Any]:
    return dict(json.loads(BEFORE.read_text(encoding="utf-8")))


async def test_a_cancel_waits_for_the_refused_sells_no_longer_than_when_closed(
    tmp_path: Path,
) -> None:
    before = _before()
    assert before.keys() == CELLS.keys()
    late = set()
    for name, (kind, code, count, age) in CELLS.items():
        now = await measured(tmp_path, name)
        closed = before[named(kind, code, count, CLOSED)]
        if age is CLOSED:
            assert now == closed, name
            continue
        ended, sold, (stop, _) = now
        assert before[name][1] == 0 and sold > 0, name
        if code != BUSY:
            # 표가 세지 않는 거부는 때를 적지 않아 닫힌 차단기와 똑같다
            assert now == closed, name
        assert ended <= closed[0] and sold <= closed[1], name
        assert stop is not None and stop <= closed[2][0], name
        was = before[name][2][0]
        assert stop - was <= count * REPEATS + SLOT, name
        if stop - was > SLOT:
            late.add((kind, code, count))
    again = {
        (k, code, n) for k, codes in KINDS.items() for code in codes for n in COUNTS
    }
    assert late == again


@pytest.mark.parametrize("kind", [LIMIT, STOP_LIMIT])
async def test_a_sell_refused_for_good_keeps_no_cancel_waiting(
    tmp_path: Path, kind: str
) -> None:
    for count in COUNTS:
        ended, sold, done = await measured(tmp_path, named(kind, PERMANENT, count, 0.0))
        assert sold == count
        assert done == pytest.approx([0.1 * count] * 2, abs=SLOT)
        assert ended <= 0.1 * count + 2 * SLOT
