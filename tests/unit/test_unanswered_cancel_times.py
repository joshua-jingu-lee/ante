"""모르는 주문의 날의 물음이 정지의 취소를 늦추는 크기 (#3945, 18 4.7절의 대가).

취소와 조회는 요청의 한도를 나눠 쓴다. 틀은 ``test_held_day_cancel_times.py`` 의 것이다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit._cancel_times import HALT, NEVER, SLOT, STOP, SUSPEND
from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import ACCOUNT, BOT, Hands, hands, signal
from tests.unit._unfit_rig import DAY
from tests.unit.test_held_day_cancel_times import LAST, _held_days, _times

__all__ = ["hands"]


async def _unknown_days(at: Revised, hands: Hands, days: int) -> None:
    """접수 여부를 모르는 주문이 하나씩 있는 지난 날들."""
    at.desk.engine.set_unrecovered_buy_overlap(BOT, True)
    for _ in range(days):
        at.exchange.refusals = [TimeoutError]
        await at.desk.give(signal("limit", quantity=1.0))
        hands.clock.advance(DAY)
    assert len(at.desk.tracker.submissions.unknown(ACCOUNT)) == days


async def _both(at: Revised, hands: Hands, days: int) -> None:
    await _held_days(at, hands, days)
    await _unknown_days(at, hands, days)


@pytest.mark.parametrize("how", [STOP, SUSPEND, HALT])
async def test_the_day_delays_a_cancel_by_one_window(
    tmp_path: Path, hands: Hands, how: str
) -> None:
    """모르는 날이 셋이어도 폴마다 조회 하나다. 취소는 모두 나간다."""
    worst = 0.0
    for wait in (0.0, 0.5, 1.0):
        plain, one = await _times(
            tmp_path / f"{wait}-p.db", hands, how, 0, wait, fail=False
        )
        assert one == 1
        for days in (1, 3):
            for fail in (False, True):
                cell = (how, wait, days, fail)
                path = tmp_path / f"{wait}-{days}-{fail}.db"
                times, asked = await _times(
                    path, hands, how, days, wait, fail=fail, arrange=_unknown_days
                )
                assert asked == (4 if fail else 2), cell
                late = max(t - p for t, p in zip(times, plain, strict=True))
                assert late <= SLOT + 0.01, (cell, plain, times)
                assert max(times) <= LAST + 0.01 < NEVER, (cell, times)
                worst = max(worst, late)
    assert worst > SLOT - 0.01


async def test_with_a_held_day_the_poll_asks_one_more(
    tmp_path: Path, hands: Hands
) -> None:
    """보류된 날과 모르는 날이 함께면 조회가 둘 는다."""
    held, two = await _times(tmp_path / "h.db", hands, STOP, 1, 0.5, fail=False)
    both, three = await _times(
        tmp_path / "b.db", hands, STOP, 1, 0.5, fail=False, arrange=_both
    )
    assert (two, three) == (2, 3)
    assert max(b - h for b, h in zip(both, held, strict=True)) <= SLOT + 0.01
