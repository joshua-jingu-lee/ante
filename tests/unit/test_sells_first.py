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
    NEARLY,
    PERMANENT,
    STOP_LIMIT,
    TOKEN,
    UNANSWERED,
    UNREGISTERED,
    measured,
    named,
)

REPEATS = 1.0 + 2.0 + 4.0 + 4 * 0.1
"매도 하나의 되풀이의 상한: 시도 사이의 쉼 셋과 답 넷."
SLOT = 1.15 + 0.1
KINDS = {
    LIMIT: (UNREGISTERED, BUSY, TOKEN),
    STOP_LIMIT: (BUSY, TOKEN),
}
"유형마다 다시 보낼 거부. 스톱지정가는 등록되지 않은 거부를 다시 보내지 않는다."


def _before() -> dict[str, Any]:
    return dict(json.loads(BEFORE.read_text(encoding="utf-8")))


async def test_a_cancel_waits_for_the_refused_sells_as_when_closed(
    tmp_path: Path,
) -> None:
    """스톱지정가의 취소는 닫힌 차단기보다 늦지 않다. 매도마다 되풀이 하나까지다."""
    before = _before()
    assert before.keys() == CELLS.keys()
    late = set()
    for name, (kind, code, count, age) in CELLS.items():
        if name in UNANSWERED:
            continue
        now = await measured(tmp_path, name)
        closed = before[named(kind, code, count, CLOSED)]
        if age is CLOSED:
            assert now == closed, name
            continue
        ended, sold, (stop, _) = now
        assert before[name][1] == 0 and sold > 0, name
        if code not in (BUSY, TOKEN):
            # 표가 세지 않는 거부는 때를 적지 않아 닫힌 차단기와 똑같다
            assert now == closed, name
        assert ended <= closed[0] and sold <= closed[1], name
        assert stop is not None and stop <= closed[2][0], name
        was = before[name][2][0]
        assert stop - was <= count * REPEATS + SLOT, name
        if stop - was > SLOT:
            late.add((kind, code, count))
    again = [(kind, code) for kind, codes in KINDS.items() for code in codes]
    assert late == {(*pair, count) for pair in again for count in COUNTS}


BLOCKED, LEFT = "막힘", "나감"
COUNTED = {
    (1, 0.0): (BLOCKED, BLOCKED, LEFT),
    (1, 45.0): (BLOCKED, BLOCKED, LEFT),
    (1, NEARLY): (BLOCKED, LEFT, LEFT),
    (3, 0.0): (BLOCKED, LEFT, BLOCKED),
    (3, 45.0): (BLOCKED, LEFT, BLOCKED),
    (3, NEARLY): (LEFT, BLOCKED, BLOCKED),
}
"""표가 세는 거부를 받은 매도의 수와 차단기의 나이마다, 뒤의 지정가의 취소의 끝: 고치기
전, 지금, 닫힌 차단기. 마지막 행이 전에는 나가던 것이 막히는 칸이다: 되풀이의 도중에
회복된 차단기를 뒤의 매도가 다시 연다. 매도 셋의 앞의 두 행은 스톱지정가의 취소의 성공이
때를 지워 나간다."""


@pytest.mark.parametrize("code", [BUSY, TOKEN])
@pytest.mark.parametrize("kind", [LIMIT, STOP_LIMIT])
@pytest.mark.parametrize(("count", "age"), COUNTED)
async def test_the_other_cancels_after_a_counted_refusal(
    tmp_path: Path, kind: str, code: str, count: int, age: float
) -> None:
    before = _before()
    name = named(kind, code, count, age)
    now = await measured(tmp_path, name)
    closed = before[named(kind, code, count, CLOSED)]
    ends = [row[2][1] is None for row in (before[name], now, closed)]
    assert tuple(BLOCKED if end else LEFT for end in ends) == COUNTED[count, age]


SHUT_AFTER_SILENCE = {(2, 59.0), (3, 59.0), (5, 58.0), (8, 57.0), (12, 56.0)}
"""답 없는 매도의 수와 차단기의 나이 가운데, 전에 나가던 지정가의 취소가 막히는 칸. 첫
매도의 답을 기다리는 사이에 회복된 차단기를 둘째 매도가 다시 연다. 매도가 늘어도 나이의
폭은 넓어지지 않는다."""


@pytest.mark.parametrize("kind", [LIMIT, STOP_LIMIT])
async def test_a_cancel_behind_silent_sells_is_shut_at_one_age(
    tmp_path: Path, kind: str
) -> None:
    """답 없는 매도가 둘 이상일 때만이고, 스톱지정가의 취소는 언제나 나간다."""
    before = _before()
    shut = set()
    for name, (sold, _, count, age) in UNANSWERED.items():
        if sold != kind:
            continue
        (was_stop, was), (stop, now) = (
            before[name][2],
            (await measured(tmp_path, name))[2],
        )
        assert was_stop is not None and stop is not None, name
        if was is not None and now is None:
            shut.add((count, age))
    assert shut == SHUT_AFTER_SILENCE


@pytest.mark.parametrize("kind", [LIMIT, STOP_LIMIT])
async def test_a_sell_refused_for_good_keeps_no_cancel_waiting(
    tmp_path: Path, kind: str
) -> None:
    for count in COUNTS:
        ended, sold, done = await measured(tmp_path, named(kind, PERMANENT, count, 0.0))
        assert sold == count
        assert done == pytest.approx([0.1 * count] * 2, abs=SLOT)
        assert ended <= 0.1 * count + 2 * SLOT
