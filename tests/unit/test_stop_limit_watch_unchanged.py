"""스톱지정가의 감시의 판정이 견줌을 옮기기 전과 글자까지 같은지 본다 (#3945 PR 2).

``FROZEN`` 은 견줌이 감시의 모듈 안에 있던 때의 코드로 같은 격자를 돌려 얻은 값이다.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import chain, product

import pytest

from ante.broker.stop_limit_watch import HistoryRow, StopLimitWatch, WatchedPoll
from ante.trade.order_tracker import OrderTrackerRecord

DAY, BEFORE = "20261229", "20261228"
TEN = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
"한국 시각으로 제출일의 10시."


def order(number: str, **over: object) -> OrderTrackerRecord:
    given = {
        "order_id": f"ord-{number}",
        "account_id": "acct1",
        "bot_id": "bot1",
        "strategy_id": "st1",
        "broker_order_id": number,
        "symbol": "005930",
        "side": "sell",
        "order_type": "stop_limit",
        "ordered_qty": 10.0,
        "submitted_date": DAY,
        "stop_price": 900.7,
        "recorded_filled_qty": 0.0,
        "avg_fill_price": 0.0,
        "status": "open",
        "submitted_at": "2026-12-29 00:30:00",
        **over,
    }
    return OrderTrackerRecord(**given)  # type: ignore[arg-type]


ORDERS = [order("0000001"), order("2", symbol="5930", ordered_qty=10.5)]
LATE = [order("0000003", stop_price=None)]

CONTENTS = (
    ("1", "0000000077"),
    ("", "0", "0000001", "3", "5"),
    (DAY, BEFORE, ""),
    ("005930", "5930", "000660", ""),
    ("sell", "buy", ""),
    (10.0, 10.7, 11.0, 0.0),
    (None, 900.0, 900.9, 901.0, 899.1, 899.0),
    (0.0, 4.0),
    ((0.0, False),),
)
MARKS = (
    ("1", "0000000077"),
    ("", "0", "0000001", "3", "5"),
    (DAY, BEFORE),
    ("005930",),
    ("sell",),
    (10.0,),
    (None, 900.0, 901.0),
    (0.0, 4.0),
    tuple(product((None, 0.0, 4.0, 10.0), (None, False, True))),
)


def judged(row: HistoryRow, *, complete: bool) -> Iterator[str]:
    """같은 행을 세 폴 이어서 본 감시가 알릴 일."""
    watch = StopLimitWatch()
    for turn in range(3):
        poll = WatchedPoll(TEN, BEFORE, ORDERS, LATE, [row], complete)
        watch.judge(poll, watch.suspects(poll))
        for found in watch.held:
            orders = ",".join(o.order_id for o in found.orders)
            yield f"{turn} {found.kind.name} {orders} {found.row == row}"
            watch.remember(found)


def table() -> Iterator[tuple[str, list[str]]]:
    for cell in chain(product(*CONTENTS), product(*MARKS)):
        number, original, day, symbol, side, quantity, stop, filled, marks = cell
        row = HistoryRow(
            number, day, symbol, side, quantity, filled, original, stop, *marks
        )
        for complete in (True, False):
            yield f"{cell} {complete}", list(judged(row, complete=complete))


FROZEN = (
    37440,
    "1a9163c4a5dd5c7cae32fb5730d0589ca0b17efdb2f08266552ae38d653035db",
    {
        "CANCELLED": 144,
        "MISSING": 34200,
        "REJECTED": 360,
        "STOP_PRICE": 3120,
        "UNKNOWN_FILL": 1536,
    },
)


def test_the_watch_judges_as_before(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, "ante.broker.stop_limit_watch")
    digest, kinds, cells = hashlib.sha256(), Counter[str](), 0
    for cell, lines in table():
        cells += 1
        kinds.update(line.split()[1] for line in lines)
        digest.update(f"{cell} {lines}\n".encode())
    assert (cells, digest.hexdigest(), dict(sorted(kinds.items()))) == FROZEN
