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
ONE_DATE, TWO_DATES = "2026-12-28T14:40:00+00:00", "2026-12-28T15:10:00+00:00"
"현지에서는 둘 다 12월 28일의 아침이다. 한국에서는 앞이 28일이고 뒤가 29일이다."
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
    submitted_at=ONE_DATE,
    submitted_date=DAY,
)
AXES: dict[str, tuple[Any, ...]] = {
    "order_id": ("0000000001", "1", "0000000002"),
    "timestamp": (DAY, "20261228", "20261230"),
    "symbol": ("AAPL", "MSFT"),
    "side": ("buy", "sell"),
    "quantity": (10.0, 9.0),
    "filled_quantity": (4.0, 0.0, 5.0, 10.0),
    "cancelled": (True, False, None),
}
RIGHT = {
    ("0000000001", DAY, "AAPL", "buy", 10.0, 4.0, True),
    ("1", DAY, "AAPL", "buy", 10.0, 4.0, True),
}
"취소로 끝난 칸의 전부. 번호를 알고 행이 하나일 때만이다."


def test_only_the_named_rows_are_a_cancel() -> None:
    seen = set()
    for values in itertools.product(*AXES.values()):
        row = dict(zip(AXES, values, strict=True))
        if doubt(ORDER, [row]) == "":
            seen.add(values)
        assert doubt(replace(ORDER, number_unknown=True), [row]) != ""
        assert doubt(ORDER, [row, row]) != ""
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
    "제출의 날이 갈림": {"submitted_at": TWO_DATES},
    "제출의 때를 모름": {"submitted_at": None},
}


def _ended(order: OrderTrackerRecord, rows: list[dict[str, Any]]) -> bool:
    """취소로 끝났다고 하는지. 제출의 때를 읽지 못한 예외는 확인하지 못함이다."""
    try:
        return doubt(order, rows) == ""
    except ValueError:
        return False


async def _answer(rows: list[Any]) -> list[dict[str, Any]]:
    try:
        return await Orders(pages_of(rows)).adapter.cancel_ends(DAY) or []
    except IncompleteListError:
        return []


OURS = {
    "열림": {"left": 10, "filled": 0},
    "일부 체결": {"left": 6, "filled": 4},
    "전량 체결": {"left": 0, "filled": 10},
    "취소됨": {"left": 0, "filled": 0},
}


@pytest.mark.parametrize("name", OURS)
async def test_an_order_whose_two_dates_part_is_not_confirmed(
    raw: None, name: str
) -> None:
    """제출의 때가 현지의 날짜와 한국의 날짜에서 다른 주문은 확인하지 않는다.

    답의 날짜가 어느 쪽의 것이든, 같은 번호의 다른 주문이 있든 없든 같다.
    """
    split = replace(ORDER, submitted_at=TWO_DATES)
    for day, other in itertools.product((DAY, "20261229"), (True, False)):
        ours: Any = ends.row(ends.ORDER, ord_dt=day, **OURS[name])
        rows = [ours, ends.cancel(ord_dt=DAY), ends.cancel(ord_dt=day)]
        if other:
            rows.append(ends.row(ends.ORDER, ord_dt=DAY))
        for filled in (0.0, 4.0, 10.0):
            assert not _ended(
                replace(split, recorded_filled_qty=filled), await _answer(rows)
            )


@pytest.mark.parametrize("name", [n for n in OURS if n != "취소됨"])
async def test_an_order_with_one_date_is_not_mixed_with_another_of_its_number(
    raw: None, name: str
) -> None:
    """같은 날짜에 같은 번호의 행이 둘이면, 하나가 취소됐어도 취소로 끝나지 않는다."""
    ours: Any = ends.row(ends.ORDER, ord_dt=DAY, **OURS[name])
    other: Any = ends.row(ends.ORDER, ord_dt=DAY)
    for pair in ([ours, other], [other, ours]):
        found = await _answer([*pair, ends.cancel(ord_dt=DAY)])
        for filled in (0.0, 4.0, 10.0):
            assert not _ended(replace(ORDER, recorded_filled_qty=filled), found)
    alone = await _answer([other, ends.cancel(ord_dt=DAY)])
    assert _ended(replace(ORDER, recorded_filled_qty=0.0), alone)


async def test_the_real_answers_end_only_the_named_cells(raw: None) -> None:
    """원주문의 칸을 하나씩 바꾼 것과 다른 행의 모든 꼴과 추적의 꼴의 곱.

    답의 날짜가 한 날 뒤인 것은 한국의 날짜로 적힌 답이고, 제출의 때가 두 날짜에서 갈린
    주문이다. 그런 주문은 하나도 취소가 아니다. 일부 체결된 채 끝난 행이 둘이면 어댑터가
    맞지 않는 주문으로 보고 목록 전체를 오류로 올린다.
    """
    wrong, tally = [], Counter[bool]()
    variants = [(axis, name) for axis, given in FIRST_SIX.items() for name in given]
    for basis, days in ends.DAYS.items():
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
                try:
                    found = await Orders(pages_of(rows)).adapter.cancel_ends(DAY)
                except IncompleteListError:
                    found = []
                assert found is not None
                right = (
                    basis == "현지"
                    and name in ends.ENDED[axis]
                    and sent in ends.ENDED["취소의 행"]
                    and changed in ends.ENDED["정정의 행"]
                    and twin in ends.ENDED["같은 번호"]
                    and (name, twin) != ("일부", "같은 행이 둘")
                )
                filled = float(cells["filled"])
                for tracked, given in TRACKED.items():
                    now = replace(
                        ORDER,
                        recorded_filled_qty=filled,
                        submitted_at=ONE_DATE if basis == "현지" else TWO_DATES,
                    )
                    ended = _ended(replace(now, **given), found)
                    tally[ended] += 1
                    if ended is not (right and tracked == "그대로"):
                        wrong.append((basis, axis, name, sent, changed, twin, again))
    assert wrong[:5] == []
    assert tally[True] > 0
    assert tally.total() == 2 * len(variants) * 18 * 5 * 3 * 3 * len(TRACKED)
