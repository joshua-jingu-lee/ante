"""온전한 목록의 응답에서 달라지지 않는 것 (#3939, 스펙 broker-adapter/07).

이 표는 고치기 전의 코드에서 먼저 초록이었다: 온전한 응답의 모든 꼴에서 조회의 값과
요청과 로그, 그리고 빈 목록으로 온 이력과 보유 뒤의 만료, 메우기, 대사, 기동.
"""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from ante.broker.kis import KISDomesticAdapter
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands, signal
from tests.unit._unfinished_rig import (
    HISTORY,
    HOLDINGS,
    LOT,
    books,
    cut_hands,
    poll_through,
    register,
    sells,
    services,
)
from tests.unit.kis_pagination_before import ABSENT, FK, NK, AdapterBefore, run_wire
from tests.unit.kis_pagination_before import Wire as Answer
from tests.unit.test_unfinished_lists_consumers import holding, reconciling
from tests.unit.test_unfinished_lists_query import QUERIES, ROW
from tests.unit.test_unfinished_lists_unchanged import _ready

__all__ = ["hands"]

DAY = 24 * 60 * 60.0
LIMITS = {
    "positions": (50, 20),
    "account_positions": (50, 20),
    "pending": (50, 50),
    "status": (50, 50),
    "history": (100, 15),
}
"조회마다 한 쪽의 최대 건수(실전, 모의투자)."

NOTHING = ("KIOK0560", "70070000")
NO_LIST: dict[str, Any] = {
    "absent": ABSENT,
    "null": None,
    "blank": "",
    "zero": 0,
    "false": False,
    "empty_object": {},
}
UNMARKED = (None, "", "X", " D", "D ", "d")
KEYS = {FK: "FRONT ", NK: "BACK "}


def sheet(row_key: str, rows: Any, mark: str | None, **body: Any) -> Answer:
    """한 쪽. ``rows`` 가 ``ABSENT`` 면 행의 자리가 없다."""
    made: dict[str, Any] = {"rt_cd": "0", FK: "SEARCH ", NK: "  ", **body}
    if rows is not ABSENT:
        made[row_key] = rows
    return Answer(made, mark)


def whole(row_key: str, limit: int) -> dict[Any, list[Answer]]:
    """온전한 목록의 응답의 모든 꼴."""
    more = sheet(row_key, [ROW], "F", **KEYS)
    full = sheet(row_key, [ROW] * limit, "M", **KEYS)
    found: dict[Any, list[Answer]] = {
        ("two", mark): [more, sheet(row_key, [ROW], mark)]
        for mark in ("D", "E", *UNMARKED)
    }
    found["three"] = [more, full, sheet(row_key, [ROW], "E")]
    found["empty_end"] = [more, sheet(row_key, [], "D")]
    for mark in ("D", "E"):
        for count, keys in itertools.product((0, 1, limit, limit + 1), ({}, KEYS)):
            page = sheet(row_key, [ROW] * count, mark, **keys)
            found["marked", mark, count, bool(keys)] = [page]
    for mark in UNMARKED:
        for count in (0, 1, limit - 1):
            found["unmarked", mark, count] = [sheet(row_key, [ROW] * count, mark)]
    for name, code, mark in itertools.product(NO_LIST, NOTHING, ("D", "E", *UNMARKED)):
        page = sheet(row_key, NO_LIST[name], mark, msg_cd=code)
        found["nothing", name, code, mark] = [page]
        found["nothing_at_the_end", name, code, mark] = [more, page]
    return found


@pytest.mark.parametrize("is_paper", [True, False])
@pytest.mark.parametrize("name", QUERIES)
async def test_every_whole_answer_is_what_it_was(name: str, is_paper: bool) -> None:
    """값과 오류와 요청과 로그와 차단기와 창의 셈이 사본과 글자까지 같다."""
    row_key, call, _ = QUERIES[name]
    different = []
    valued = 0
    for shape, pages in whole(row_key, LIMITS[name][is_paper]).items():
        before, after = [
            await run_wire(cls, lambda n, p=pages: p[n - 1], call, is_paper=is_paper)
            for cls in (AdapterBefore, KISDomesticAdapter)
        ]
        assert len(before.calls) == len(pages), shape
        valued += before.error is None
        if before.seen() != after.seen():
            different.append((shape, after.error))
    assert valued
    assert different == []


EMPTY = ("array", *NOTHING)
"빈 목록이 오는 꼴: 빈 배열과, 행의 자리 없이 온 두 코드."


def _slotless(name: str, empty: str) -> dict[str, str]:
    return {} if empty == "array" else {name: empty}


@pytest.mark.parametrize("empty", EMPTY)
async def test_an_empty_history_ends_the_order_of_a_past_day(
    hands: Hands, empty: str
) -> None:
    exchange = cut_hands(hands)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.orders.clear()
    exchange.slotless = _slotless(HISTORY, empty)
    assert await poll_through(desk) is None
    assert await desk.status(order.order_id) == "open"
    hands.clock.advance(DAY)
    assert await poll_through(desk) is None
    assert await desk.status(order.order_id) == "expired"
    await desk.treasury._release_expired_reservations()
    assert desk.reserved() == {}


@pytest.mark.parametrize("empty", EMPTY)
@pytest.mark.parametrize("bought", [True, False])
async def test_an_empty_history_lets_the_paper_fallback_look_at_the_holdings(
    hands: Hands, empty: str, bought: bool
) -> None:
    """보유에 있으면 메우고, 보유도 비었으면 아무것도 하지 않는다."""
    exchange = cut_hands(hands, is_paper=True)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.orders.clear()
    exchange.slotless = _slotless(HISTORY, empty) | _slotless(HOLDINGS, empty)
    exchange.positions = {SYMBOL: LOT} if bought else {}
    assert await poll_through(desk) is None
    assert exchange.asked == [HISTORY, HOLDINGS]
    assert await desk.status(order.order_id) == ("filled" if bought else "open")


@pytest.mark.parametrize("empty", EMPTY)
@pytest.mark.parametrize("is_paper", [True, False])
async def test_an_empty_history_lets_a_booted_account_trade(
    hands: Hands, empty: str, is_paper: bool
) -> None:
    exchange = cut_hands(hands, is_paper=is_paper)
    desk = await hands.boot()
    await desk.hold()
    exchange.holding = None
    await desk.give(signal("limit", quantity=1.0))
    exchange.orders.clear()
    exchange.slotless = _slotless(HISTORY, empty) | _slotless(HOLDINGS, empty)
    assert await register(desk, services(desk)) is True
    assert (_ready(desk), await sells(desk)) == (True, True)


@pytest.mark.parametrize("empty", EMPTY)
async def test_empty_holdings_reconcile_the_position_away(
    hands: Hands, empty: str
) -> None:
    desk, exchange = await holding(hands)
    exchange.positions = {}
    exchange.slotless = _slotless(HOLDINGS, empty)
    desk.treasury._sync_interval_seconds = 300
    await desk.treasury._do_sync(desk.broker, desk.positions)
    assert desk.treasury.get_last_sync_coverage() is not None
    assert await reconciling(desk).run_once()
    assert sum(p["quantity"] for p in (await books(desk))["positions"]) == 0.0
