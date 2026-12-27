"""이어 받은 봉의 속성 테스트 (#3937).

임의의 봉의 목록(거르는 날과 분, 거래가 없는 행, 응답의 행의 차례를 섞음)과 요청 수와
쪽의 크기에서, 결과는 그 목록의 봉 가운데 최신의 것들이고 오름차순이다.
"""

from __future__ import annotations

import asyncio
import random
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.unit.kis_overseas_adapter_kit import (
    DAILY_PATH,
    LIVE,
    MINUTES_PATH,
    master_replies,
    overseas,
    quick_window,
)
from tests.unit.kis_overseas_master import masters
from tests.unit.kis_overseas_replies import BarServer, daily_row, minute_row

ZERO = {
    "daily": dict.fromkeys(("open", "high", "low", "clos", "tvol"), "0"),
    "minutes": dict.fromkeys(("open", "high", "low", "last", "evol"), "0"),
}
PATHS = {"daily": DAILY_PATH, "minutes": MINUTES_PATH}
_MASTERS = masters()

_steps = st.lists(
    st.tuples(st.integers(1, 5), st.sampled_from([True, True, True, False])),
    max_size=260,
)
"봉마다 (앞 봉과의 간격, 거래가 있었는가)."


class _Shuffled(BarServer):
    def answer(self, params: dict[str, str]) -> list[dict[str, Any]]:
        found = super().answer(params)
        random.Random(len(found)).shuffle(found)
        return found


def _rows(name: str, steps: list[tuple[int, bool]]) -> tuple[list[Any], list[float]]:
    rows, closes, at = [], [], 0
    for number, (gap, traded) in enumerate(steps, start=1):
        at += gap
        cells = {} if traded else ZERO[name]
        if name == "daily":
            close = {"clos": f"{number}.25"}
            made = daily_row(date(2024, 1, 1) + timedelta(days=at), **close)
        else:
            close = {"last": f"{number}.25"}
            made = minute_row(datetime(2026, 7, 6, 4) + timedelta(minutes=at), **close)
        rows.append({**made, **cells})
        if traded:
            closes.append(number + 0.25)
    return rows, closes


@pytest.mark.parametrize(
    ("name", "reads"),
    [("daily", "local"), ("daily", "exclusive"), ("minutes", "local")],
)
@given(
    steps=_steps,
    limit=st.integers(1, 300),
    sizes=st.lists(st.integers(2, 120), max_size=6),
)
def test_the_newest_bars_in_order(
    name: str,
    reads: str,
    steps: list[tuple[int, bool]],
    limit: int,
    sizes: list[int],
) -> None:
    rows, closes = _rows(name, steps)
    cap = 100 if name == "daily" else 120
    server = _Shuffled(name, rows, reads, tuple(min(n, cap) for n in sizes))
    replies = {**master_replies(_MASTERS), f"{LIVE}{PATHS[name]}": server}
    frame = "1d" if name == "daily" else "1m"

    async def ask() -> list[dict[str, Any]]:
        return await overseas(replies)[0].get_ohlcv("AAPL", frame, limit)

    with quick_window():
        bars = asyncio.run(ask())
    assert [bar["close"] for bar in bars] == closes[-limit:]
    times = [bar["timestamp"] for bar in bars]
    assert times == sorted(set(times))
