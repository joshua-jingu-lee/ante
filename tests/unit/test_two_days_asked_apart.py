"""따로 묻는 두 길이 한 폴에 함께 있을 때 (#4000, #3945, 스펙 18의 4.7절과 6.3절).

하나는 못 읽은 채 감시의 창을 지난 주문의 날이고, 하나는 접수 여부를 모르는 주문의
날이다. 봇, 규칙, 추적기, 폴러, 국내 어댑터, DB가 실제이고 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from ante.rule.global_rules import DailyLossLimitRule
from ante.trade.order_tracker import FillDoubt
from tests.unit._fill_verdicts import SELL, SYMBOL_APART, judged
from tests.unit._read_deadline import LIMIT, REQUEST, ending
from tests.unit._stop_limit_rig import ACCOUNT, Hands, signal
from tests.unit._unanswered_rig import DAY, ORDERS, OTHER, World, lose, world
from tests.unit._unanswered_table import _stray

BUY = ORDERS["지정가 매수"]
UNREAD_KINDS = {"UNREAD", "UNSEEN"}


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            await made.desk.hold()
            yield made


async def _unread_order(at: World) -> tuple[str, str]:
    """체결된 뒤 취소됐고 이력이 고장 나 그 체결을 읽지 못한 주문. ID와 번호를 준다."""
    [order_id] = await at.desk.give(replace(signal("limit"), symbol=OTHER))
    number = list(at.exchange.orders)[-1]
    at.exchange.fill(4.0, 995.0)
    at.desk.script.cancels = [order_id]
    await at.desk.step()
    return order_id, number


async def _days(at: World, count: int, *, unknown: bool = True) -> list[str]:
    """날마다 못 읽은 주문과 모르는 주문을 하나씩 두고, 모두 창을 지나게 한다."""
    days = []
    with ending(at.desk, REQUEST):
        for _ in range(count):
            await _unread_order(at)
            if unknown:
                await lose(at, *BUY, None)
            days.append(clock.now(None).strftime("%Y%m%d"))
            await at.poll()
            at.exchange.close()
            at.hands.clock.advance(DAY)
        at.hands.clock.advance(2 * DAY)
        await at.poll()
    at.exchange.asked.clear()
    return days


def _asked(at: World) -> list[tuple[str, str]]:
    found = list(at.exchange.asked)
    at.exchange.asked.clear()
    return found


def _kinds(at: World) -> set[str]:
    return {doubt.kind.name for doubt in at.desk.tracker.doubts(ACCOUNT)}


async def _short(at: World) -> float:
    filled = sum(
        float(order.row["tot_ccld_qty"])
        for order in at.exchange.orders.values()
        if order.row["pdno"] == OTHER
    )
    row = await at.desk.db.fetch_one(
        "SELECT COALESCE(SUM(quantity), 0) AS q FROM trades"
        " WHERE symbol = ? AND status = 'filled'",
        (OTHER,),
    )
    assert row is not None
    return filled - float(row["q"])


async def test_each_way_asks_one_day_a_poll_and_neither_starves(at: World) -> None:
    """폴 하나가 묻는 것은 본 조회와 두 길의 하루씩까지다. 사흘은 세 폴에 끝난다."""
    days = await _days(at, 3)
    assert await _short(at) == 12.0
    await at.desk.give(signal("limit"))
    today = clock.now(None).strftime("%Y%m%d")
    seen = []
    for _ in range(3):
        at.hands.clock.advance(61.0)
        await at.poll()
        seen.append(_asked(at))
    main, *_ = seen[0]
    assert main == (today, today)
    assert [asked[0] for asked in seen] == [main] * 3
    assert [len(asked) for asked in seen] == [3] * 3, "본 조회와 두 길의 하루씩"
    for way in (1, 2):
        assert sorted(asked[way] for asked in seen) == [(day, day) for day in days]
    assert await _short(at) == 0.0
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    at.hands.clock.advance(61.0)
    await at.poll()
    assert _asked(at) == [main]


@pytest.mark.parametrize("failing", ["못 읽은 날", "모르는 주문의 날"])
async def test_a_failure_of_one_way_undoes_neither_the_other_nor_the_poll(
    at: World, failing: str
) -> None:
    """한 길이 이어서 실패해도 본 조회가 읽은 폴은 읽은 폴이고, 다른 길은 끝난다."""
    unread_first = failing == "못 읽은 날"
    with ending(at.desk, REQUEST):
        for unread in (unread_first, not unread_first):
            day = clock.now(None).strftime("%Y%m%d")
            if unread:
                await _unread_order(at)
            else:
                await lose(at, *BUY, None)
            if unread is unread_first:
                at.exchange.broken = {day}
            await at.poll()
            at.exchange.close()
            at.hands.clock.advance(DAY)
        at.hands.clock.advance(2 * DAY)
        await at.poll()
    for _ in range(4):
        at.hands.clock.advance(LIMIT - 1.0)
        await at.poll()
        assert not _kinds(at) & UNREAD_KINDS
    store = at.desk.tracker.submissions
    assert bool(at.desk.tracker.held_fills(ACCOUNT)) is unread_first
    assert (await _short(at) == 4.0) is unread_first
    assert (store.unknown(ACCOUNT) == []) is unread_first
    at.exchange.broken = set()
    at.hands.clock.advance(61.0)
    await at.poll()
    assert await _short(at) == 0.0
    assert store.unknown(ACCOUNT) == []


async def test_the_doubts_of_the_two_ways_are_one_reading(at: World) -> None:
    """보류와 기한의 까닭과 모르는 주문의 날의 번호 없는 체결을 함께 답한다."""
    [day] = await _days(at, 1)
    at.exchange.extra = [_stray(at, ord_dt=day, odno="")]
    at.hands.clock.advance(61.0)
    await at.poll()
    assert at.desk.tracker.submissions.nameless(ACCOUNT)
    assert _kinds(at) == {FillDoubt.HELD.name, FillDoubt.NAMELESS.name}
    at.hands.clock.advance(LIMIT + 1)
    db: Any = at.desk.db
    kept, db._reader = db.__dict__.get("_reader"), None
    try:
        assert _kinds(at) == {"HELD", "NAMELESS", "UNREAD"}
    finally:
        db._reader = kept
    engine = at.desk.engine
    engine.clear_rules()
    engine.add_account_rule(DailyLossLimitRule("r", {}))
    assert (await judged(at.desk, SYMBOL_APART)).startswith("fills_unsettled: ")
    assert await judged(at.desk, SELL) == ""
    at.exchange.extra = []
    await at.poll()
    assert _kinds(at) == set()
