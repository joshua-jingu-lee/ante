"""답을 잃은 주문이 붙은 뒤에도 정지가 취소하기로 한 주문이 빠지지 않는다 (#3945 W3).

칸과 걷는 법은 ``_halt_mark_table.py`` 의 것이고, 추적에 뒤에 적는 것은 폴의 붙이기다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ante.core.database import Database
from tests.unit import _halt_mark_table as marks
from tests.unit._halt_mark_table import (
    CELLS,
    CUT,
    ENDED,
    NEVER,
    NEW,
    OTHERS,
    REBOOT,
    STAY,
    UNKNOWN,
    UNSAVED,
    UNSAVED_UNKNOWN,
    UNSENT,
    Parked,
    ask,
    named,
    table,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, Desk, desk, hands, within
from tests.unit.test_halt_mark import before, expected

__all__ = ["desk", "hands"]

LOST = [c for c in CELLS if c[1] in (UNKNOWN, CUT) and c[2] != NEVER]
"답을 잃은 주문을 뒤의 폴이 내역에서 보는 칸."


@pytest.fixture
def polled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """추적에 뒤에 적는 자리에서 폴이 돈다. 붙은 주문의 ID를 준다.

    조건이 같은 남은 주문이 있으면 체결이 있는 행에만 붙으므로 1주씩 체결한다."""
    attached: list[str] = []

    async def adopt(desk: Desk, order_id: str, _: str) -> None:
        known = await desk.db.fetch_all(
            "SELECT broker_order_id AS n FROM order_tracker"
        )
        numbers = {row["n"] for row in known}
        for number, order in desk.exchange.orders.items():
            if number not in numbers and order.row["tot_ccld_qty"] == "0":
                desk.exchange.fill(1.0, odno=number)
        tracked = await desk.tracker.get(order_id) is not None
        await within(desk.poller._poll_and_apply())
        if not tracked and await desk.tracker.get(order_id) is not None:
            attached.append(order_id)

    monkeypatch.setattr(marks, "adopt", adopt)
    return attached


async def test_no_other_left_order_is_dropped_by_an_attachment(
    tmp_path: Path, polled: list[str]
) -> None:
    """표지에 있는 주문은 붙어 다시 취소되고, 없는 주문은 고치기 전 그대로다."""
    old = before()
    unmarked = 0
    for i, cell in enumerate(LOST):
        when, end, _, others, path = cell
        polled.clear()
        (tmp_path / str(i)).mkdir()
        [seen] = (await table(tmp_path / str(i), [cell])).values()
        assert NEW not in seen, named(cell)
        saved_run = path not in (REBOOT, UNSAVED, UNSAVED_UNKNOWN, STAY)
        if when != UNSENT or saved_run or not others:
            assert polled, named(cell)
            assert set(seen) == expected(cell), named(cell)
            continue
        unmarked += 1
        assert polled == [], named(cell)
        if path != UNSAVED_UNKNOWN:
            assert set(seen) == old[named((when, end, NEVER, others, path))], cell
        else:
            assert set(seen) == set(OTHERS[:others]), cell
    assert (len(LOST), unmarked) == (150, 14)


async def test_the_stop_reads_nothing_for_an_attached_order(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """붙은 주문이 있어도 표지는 메모리에서 나고 증권사에 묻지 않는다."""
    with marks.parking(desk, Parked(ENDED, UNKNOWN)):
        sending, order_id = await ask(desk)
        await within(sending)
    await within(desk.poller._poll_and_apply())
    assert await desk.status(order_id) == "open"
    executor = desk.manager._executors[BOT]  # type: ignore[union-attr]
    asked, reads = desk.exchange.queries, []

    async def read(*given: Any, **_: Any) -> Any:
        reads.append(given)

    for name in ("fetch_all", "fetch_one"):
        monkeypatch.setattr(Database, name, read)
    now = executor._orders_now()
    assert (order_id in now.orders, now.sent) == (True, frozenset())
    assert (reads, desk.exchange.queries) == ([], asked)
    assert desk.tracker.submissions.unknown(ACCOUNT) == []
