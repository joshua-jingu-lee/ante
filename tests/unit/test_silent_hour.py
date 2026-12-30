"""조회가 이어서 실패하는 동안의 답 없는 매도와, 답 없는 주문 뒤의 정지의 취소 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 「남는 것」의 짝이다. 틀은
``_silent_hour.py`` 이고 고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from ante.bot.leftover_orders import INTERVAL_SECONDS
from tests.unit._silent_hour import (
    BEFORE,
    HALTS,
    HOUR,
    PLACED,
    SELLS,
    STUCK,
    sells,
    stuck,
)

RECOVERY = 60.0
SLOT = 1.15 + 0.1
LATE = pytest.mark.deadline_fact("step", "기한을 넘긴 취소의 단계가 뒤에서 이어진다")


def _before() -> dict[str, Any]:
    return dict(json.loads(BEFORE.read_text(encoding="utf-8")))


@pytest.mark.parametrize("answer", SELLS)
async def test_the_unknown_sells_pile_up_one_in_a_recovery_time(
    tmp_path: Path, answer: str
) -> None:
    """거듭 낸 매도는 회복의 시간마다 많아야 하나 나가고, 저마다 미상으로 쌓인다.

    고치기 전보다 많다. 매도마다 알림 하나와 제출의 기록 하나가 선다. 증권사가 답만 잃고
    접수했으면 장부에 그 수만큼 걸린다.
    """
    was, now = _before()[answer], await sells(tmp_path, answer)
    sold = now["sold"]
    assert min(later - at for at, later in pairwise(sold)) >= RECOVERY
    assert len(was["sold"]) < len(sold) <= HOUR / RECOVERY + 1
    assert now["told"] == now["rows"] == len(sold)
    assert now["book"] == (len(sold) if answer == PLACED else 0)


@LATE
@pytest.mark.parametrize("how", HALTS)
async def test_an_order_that_never_answers_may_keep_the_rest_in_round_after_round(
    tmp_path: Path, how: str
) -> None:
    """조회가 이어서 실패하면 뒤의 취소가 한 회차보다 오래 막힐 수 있다.

    차단기가 취소를 모두 막으면 거두지 못하는 주문이 더 많고, 그때 거두던 것은 모두
    거둔다.
    """
    before = _before()
    unended, later = [0, 0], 0
    for name in (n for n in STUCK if n.startswith(how)):
        now = await stuck(tmp_path, name)
        for index, (old, new) in enumerate(zip(before[name], now, strict=True)):
            assert index == 0 or old is None or new is not None, name
            unended[0] += old is None
            unended[1] += new is None
            if old is not None and new is not None:
                later += new - old > INTERVAL_SECONDS + SLOT
    assert unended[1] < unended[0]
    assert later > 0
