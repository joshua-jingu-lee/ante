"""조회가 이어서 실패하는 동안의 답 없는 매도와, 답 없는 주문 뒤의 정지의 취소 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 「남는 것」의 짝이다. 틀은
``_silent_hour.py`` 이고 고치기 전의 소스에서 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from ante.bot.leftover_orders import INTERVAL_SECONDS
from ante.broker.exceptions import ORDER_OUTCOME_UNKNOWN, CircuitOpenError
from tests.unit._async_test_utils import until
from tests.unit._breaker_matrix import AnyWire, ready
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


PAIRED = {
    (7.0, 40.0),
    (30.0, 40.0),
    (30.0, 55.0),
    (45.0, 0.0),
    (45.0, 40.0),
    (45.0, 55.0),
}
"""조회의 간격과 차단기의 처음 나이 가운데, 한 줄의 매도 둘이 회복의 시간 안에 잇달아
나가는 칸. 첫 매도의 답을 기다리는 사이에 차단기가 반쯤 열려 다음 매도가 보통의 매도로
나간다. 고치기 전에는 없다."""


def _crowd(sold: list[float]) -> int:
    """회복의 시간 안에 나간 매도의 최대."""
    return max(sum(at <= other < at + RECOVERY for other in sold) for at in sold)


@pytest.mark.parametrize("name", SELLS)
async def test_the_unknown_sells_pile_up_about_one_in_a_recovery_time(
    tmp_path: Path, name: str
) -> None:
    """거듭 낸 매도는 한 줄에서 회복의 시간마다 하나쯤 나가고, 저마다 미상으로 쌓인다.

    회복의 시간 안에는 많아야 둘이고, 둘인 칸은 이름 붙인 것이다. 고치기 전보다 많다.
    매도마다 알림 하나와 제출의 기록 하나가 선다. 증권사가 답만 잃고 접수했으면 장부에
    그 수만큼 걸린다.
    """
    answer, gap, age, _ = SELLS[name]
    was, now = _before()[name], await sells(tmp_path, name)
    sold = now["sold"]
    assert _crowd(was["sold"]) == 1
    assert _crowd(sold) == (2 if (gap, age) in PAIRED else 1)
    assert len(was["sold"]) < len(sold) <= HOUR / RECOVERY + 1
    assert now["told"] == now["rows"] == len(sold)
    assert now["book"] == (len(sold) if answer == PLACED else 0)


async def test_the_sells_of_other_lines_leave_before_the_first_answer() -> None:
    """답이 오기 전에 여러 줄에서 함께 온 매도는 모두 나가고, 그 뒤의 것은 막힌다."""
    wire, held = AnyWire(), asyncio.Event()
    made = ready(wire)
    while made.circuit_breaker._state != "open":
        made.circuit_breaker.record_failure()

    class Silent:
        async def __aenter__(self) -> Any:
            await held.wait()
            raise TimeoutError

        async def __aexit__(self, *_: object) -> None:
            return None

    sent: list[str] = []

    def post(url: str, headers: Any, json: Any, **_: Any) -> Any:
        sent.append(json["PDNO"])
        return Silent()

    wire.post = post  # type: ignore[assignment, method-assign]
    symbols = ["005930", "000660", "000200"]
    lines = [asyncio.ensure_future(made.place_order(s, "sell", 1.0)) for s in symbols]
    try:
        await until(lambda: len(sent) == len(symbols), "함께 나간 매도")
    finally:
        held.set()
        ends = await asyncio.gather(*lines, return_exceptions=True)
    assert [getattr(end, "error_code", "") for end in ends] == [
        ORDER_OUTCOME_UNKNOWN
    ] * len(symbols)
    with pytest.raises(CircuitOpenError):
        await made.place_order("005930", "sell", 1.0)
    assert sent == symbols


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
