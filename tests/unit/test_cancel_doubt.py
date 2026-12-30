"""「취소로 끝났다」의 정의에 더하는 셋의 견줌 (#3965, 스펙 broker-adapter/09)."""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.core import clock
from ante.gateway.cancel_confirm import doubt
from ante.trade.order_tracker import OrderTrackerRecord
from tests.conftest import ManualClock
from tests.unit import test_kis_overseas_end as ends
from tests.unit.kis_overseas_orders import Orders, pages_of

DAY = "20261228"
ORDER = OrderTrackerRecord(
    order_id="o",
    account_id="a",
    bot_id="b",
    strategy_id="s",
    broker_order_id="0000000001",
    symbol="AAPL",
    side="buy",
    order_type="limit",
    ordered_qty=10.0,
    recorded_filled_qty=4.0,
    avg_fill_price=1.0,
    status="partially_filled",
    submitted_at=None,
    submitted_date=DAY,
)
AXES: dict[str, tuple[Any, ...]] = {
    "order_id": ("0000000001", "1", "0000000002"),
    "timestamp": (DAY, "20261228", "20261230"),
    "symbol": ("AAPL", "MSFT"),
    "side": ("buy", "sell"),
    "quantity": (10.0, 9.0),
    "filled_quantity": (4.0, 0.0, 5.0, 10.0),
    "cancelled_by": (("8",), ("7", "8"), ("7",), (), ("1",), ("",)),
}
RIGHT = {
    (number, DAY, "AAPL", "buy", 10.0, 4.0, by)
    for number in ("0000000001", "1")
    for by in (("8",), ("7", "8"))
}
"취소로 끝난 칸의 전부. 번호를 알고 행이 하나일 때만이다."
SENT = [ends.CANCEL]
"우리 취소의 응답이 준 번호."
UNUSABLE: tuple[list[str], ...] = ([], [""], ["000"], [ORDER.broker_order_id], ["1"])
"받지 못한 것과 같은 번호들. 뒤의 둘은 원주문의 번호다."


def test_only_the_named_rows_are_a_cancel() -> None:
    seen = set()
    for values in itertools.product(*AXES.values()):
        row = dict(zip(AXES, values, strict=True))
        if doubt(ORDER, [row], SENT) == "":
            seen.add(values)
        assert doubt(replace(ORDER, number_unknown=True), [row], SENT) != ""
        assert doubt(ORDER, [row, row], SENT) != ""
        for numbers in UNUSABLE:
            assert doubt(ORDER, [row], numbers) not in ("", None)
        assert doubt(ORDER, [row], [*SENT, "9"]) == doubt(ORDER, [row], SENT)
    assert seen == RIGHT


# ── 실제 어댑터의 답과 맞물린 칸 ──


@pytest.fixture
def raw(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """정의의 격자의 행을 읽기 전의 응답의 꼴로 만든다."""
    same = SimpleNamespace(from_row=lambda cells: cells)
    monkeypatch.setattr(ends, "KISOverseasOrderRow", same)
    with clock.use_clock(ManualClock(datetime(2026, 12, 29, 1, 0, tzinfo=UTC))):
        yield


FIRST_SIX: dict[str, dict[str, Any]] = {
    "구분": ends.KINDS,
    "원주문번호": {k: {"orgn_odno": v} for k, v in ends.ORIGINALS.items()},
    "남은 수량": {k: {"left": v} for k, v in ends.LEFTS.items()},
    "체결": {k: {"filled": v} for k, v in ends.FILLS.items()},
    "상태명": {k: {"prcs_stat_name": v} for k, v in ends.STATES.items()},
    "거부사유": {k: {"rjct_rson": v} for k, v in ends.REASONS.items()},
}
TRACKED = {
    "그대로": {},
    "누적이 다름": {"recorded_filled_qty": 3.0},
    "종목이 다름": {"symbol": "MSFT"},
    "방향이 다름": {"side": "sell"},
    "수량이 다름": {"ordered_qty": 11.0},
    "번호를 모름": {"number_unknown": True},
    "번호가 다름": {"broker_order_id": "0000000077"},
}


async def answer(rows: list[Any]) -> list[dict[str, Any]]:
    """실제 해외 어댑터의 답. 온전하지 않은 목록이면 비었다."""
    try:
        return await Orders(pages_of(rows)).adapter.cancel_ends(DAY) or []
    except IncompleteListError:
        return []


async def test_the_real_answers_end_only_the_named_cells(raw: None) -> None:
    """원주문의 칸을 하나씩 바꾼 것과 다른 행의 모든 꼴과 추적의 꼴의 곱.

    확인을 여는 조건이 모두 선 세계다. 일부 체결된 채 끝난 행이 둘이면
    어댑터가 맞지 않는 주문으로 보고 목록 전체를 오류로 올린다.
    """
    wrong, tally = [], Counter[bool]()
    variants = [(axis, name) for axis, given in FIRST_SIX.items() for name in given]
    days = ends.LOCAL
    cancels, changes = ends._cancels(days), ends._changes(days[1])
    for axis, name in variants:
        cells = {"left": 0, "filled": 0, **FIRST_SIX[axis][name]}
        order: Any = ends.row(ends.ORDER, ord_dt=days[1], **cells)
        open_twin: Any = ends.row(
            ends.ORDER, ord_dt=days[1], left=10, prcs_stat_name=ends.SENT
        )
        twins = {"하나": [], "같은 행이 둘": [order], "다른 행이 둘": [open_twin]}
        for sent, changed, twin, again in itertools.product(
            ends.CANCELS, ends.CHANGES, ends.TWINS, ends.REUSED
        ):
            rows: list[Any] = [*twins[twin], order, *cancels[sent]]
            rows += changes[changed]
            if again != "없음":
                day = days[0] if again == "전날에" else days[2]
                rows.append(ends.row(ends.ORDER, ord_dt=day))
            found = await answer(rows)
            right = (
                name in ends.ENDED[axis]
                and sent in ends.ENDED["취소의 행"]
                and changed in ends.ENDED["정정의 행"]
                and twin in ends.ENDED["같은 번호"]
                and (name, twin) != ("일부", "같은 행이 둘")
            )
            filled = float(cells["filled"])
            for tracked, given in TRACKED.items():
                now = replace(ORDER, recorded_filled_qty=filled)
                ended = doubt(replace(now, **given), found, SENT) == ""
                tally[ended] += 1
                if ended is not (right and tracked == "그대로"):
                    wrong.append((axis, name, sent, changed, twin, again))
    assert wrong[:5] == []
    assert tally[True] > 0
    assert tally.total() == len(variants) * 18 * 5 * 3 * 3 * len(TRACKED)


OURS = {
    "열림": {"left": 10, "filled": 0},
    "일부 체결": {"left": 6, "filled": 4},
    "전량 체결": {"left": 0, "filled": 10},
}


@pytest.mark.parametrize("name", OURS)
async def test_an_order_with_one_date_is_not_mixed_with_another_of_its_number(
    raw: None, name: str
) -> None:
    """같은 날짜에 같은 번호의 행이 둘이면, 하나가 취소됐어도 취소로 끝나지 않는다."""
    ours: Any = ends.row(ends.ORDER, ord_dt=DAY, **OURS[name])
    other: Any = ends.row(ends.ORDER, ord_dt=DAY)
    for pair in ([ours, other], [other, ours]):
        found = await answer([*pair, ends.cancel(ord_dt=DAY)])
        for filled in (0.0, 4.0, 10.0):
            assert doubt(replace(ORDER, recorded_filled_qty=filled), found, SENT) != ""
    alone = await answer([other, ends.cancel(ord_dt=DAY)])
    assert doubt(replace(ORDER, recorded_filled_qty=0.0), alone, SENT) == ""
