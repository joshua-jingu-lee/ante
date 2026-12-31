"""임의의 주문과 행에서도 모르는 주문은 그 날의 온전한 목록에서 끝난다 (#3945 V2).

끝나지 않는 것은 받아들이는 대가의 클래스뿐이다: 같은 종목이나 종목을 모르는 번호 없는
체결, 우리 것일 수 있는데 가를 수 없는 체결의 행. 그 답은 짝의 함수와 따로 적는다.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from ante.broker.exceptions import IncompleteListError
from ante.broker.unanswered_orders import UnansweredOrders
from ante.broker.unfinished_lists import NAMELESS_FILLS
from ante.core import clock
from ante.eventbus.events import NotificationEvent
from ante.trade.order_submissions import OrderSubmissions, Submission
from tests.conftest import ManualClock
from tests.unit._stop_limit_rig import KST, TEN
from tests.unit._submission_match_rig import DAY, NEXT
from tests.unit.property.test_submission_match import asked, differs, rows_, sent


class _Db:
    """행을 주고 쓰기를 받아 적는 DB. 추적 기록이 함께 있는 행은 없다."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.writes = [{**row, "done": None} for row in rows], 0

    async def execute_script(self, _: str) -> None: ...

    async def fetch_all(self, *_: Any) -> list[dict[str, Any]]:
        return self.rows

    async def execute(self, *_: Any) -> None:
        self.writes += 1

    @asynccontextmanager
    async def transaction(self) -> Any:
        yield


class _Tracker:
    def __init__(self, submissions: OrderSubmissions, known: set[str]) -> None:
        self.submissions, self.known = submissions, known
        self.attached: list[str] = []

    def day_zone(self, _: str) -> Any:
        return KST

    async def is_refunded(self, _: str) -> bool:
        return False

    def held_fills(self, _: str) -> list[Any]:
        return []

    async def numbers_on(self, *_: str) -> dict[str, str]:
        return dict.fromkeys(self.known, "")

    async def sent_on(self, *_: str) -> list[Any]:
        return []

    async def revive(self, order: Submission, _: str) -> bool:
        self.submissions.tracked(order.order_id)
        self.attached.append(order.order_id)
        return True


def unclear(row: Any, rows: list[Any], orders: list[Any]) -> bool:
    """우리 것일 수 있는 체결의 행인데 하나의 주문의 답으로 읽을 수 없는지."""
    item = row.item
    ours = [o for o in orders if not differs(item, o)]
    if row.filled == 0 or not ours or row.date != DAY:
        return False
    mates = [r for r in rows if (r.key, r.date) == (row.key, row.date)]
    limit = any(o.order_type != "market" for o in ours)
    return bool(
        item["unread"]
        or len(mates) > 1
        or item["rejected_quantity"]
        or not item["price"]
        or (limit and item["order_price"] is None)
        or len({sent(o) for o in ours}) > 1
    )


@settings(max_examples=400, deadline=None)
@given(
    orders=asked,
    rows=rows_,
    nameless=st.lists(st.sampled_from(["005930", "000660", ""]), max_size=1),
    known=st.sets(st.sampled_from(["1", "2", "9"])),
)
def test_every_unknown_order_ends_in_the_whole_list_of_its_day(
    orders: Any, rows: Any, nameless: list[str], known: set[str]
) -> None:
    orders = [
        o for o in orders if o.order_type == "market" or o.terms.price is not None
    ]
    asyncio.run(_ends(orders, rows, nameless, known))


async def _ends(
    orders: list[Any], rows: list[Any], nameless: list[str], known: set[str]
) -> None:
    left = [
        Submission(
            order_id=o.order_id, account_id="acc", bot_id=o.bot_id, strategy_id="s",
            symbol=o.terms.symbol, side=o.terms.side, order_type=o.order_type,
            quantity=o.terms.quantity, price=o.terms.price,
            stop_price=o.terms.stop_price, exchange="KRX",
            submitted_at=f"2026-12-29T01:00:0{at}+00:00", submitted_date=DAY,
        )
        for at, o in enumerate(orders)
    ]  # fmt: skip
    db: Any = _Db([asdict(s) for s in left])
    submissions = OrderSubmissions(db)
    await submissions.initialize()
    heard: list[Any] = []
    tracker: Any = _Tracker(submissions, known)
    ends = UnansweredOrders("acc", tracker, None, lambda symbol, _: symbol)

    async def hear(notice: Any) -> None:
        heard.append(notice)

    ends._send = hear
    error = None
    if nameless:
        error = IncompleteListError("없음", query=NAMELESS_FILLS, received=[])
        error.nameless = frozenset(nameless)
    manual = ManualClock(TEN)
    manual.advance(24 * 3600.0)
    with clock.use_clock(manual):
        assert ends.next_day() == (DAY if left else "")
        await ends.settle(DAY, NEXT, (rows, error))
    heard = [n for n in heard if isinstance(n, NotificationEvent)]
    fresh = [r for r in rows if r.key not in known]
    for order in submissions.unknown("acc"):
        match = next(o for o in orders if o.order_id == order.order_id)
        blocked = {n and n.zfill(6) for n in nameless} & {"", sent(match)[0]}
        mine = [r for r in fresh if not differs(r.item, match)]
        assert blocked or any(unclear(r, fresh, orders) for r in mine), order
        assert blocked or any(order.order_id in n.message for n in heard)
    over = {s.order_id for s in left} - {s.order_id for s in submissions.unknown("acc")}
    for order_id in over:
        assert any(order_id in n.message for n in heard)
    assert db.writes == (2 if over - {*tracker.attached} else 0)
