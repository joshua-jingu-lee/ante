"""폴이 읽은 주문만 만료하는 것과, 주문시각이 다른 두 행 (#3966, 스펙 09와 18 8절).

증권사의 장부만 가짜다. 해외의 칸은 실제 어댑터의 해석과 접기를 지난다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.broker.kis_overseas import _order_rows, _sorted_out
from ante.broker.unfit_fills import FillScope, missing_fill
from tests.unit._stop_limit_bench import BOT
from tests.unit._unfinished_rig import NOTICE
from tests.unit._unseen_orders import (
    HOME_PAPER,
    LISTED,
    PLAIN,
    STRANGER,
    US,
    YESTERDAY,
    Till,
    counter,
    number,
)
from tests.unit.kis_overseas_orders import ACCT, fill_row

MINE, BESIDE = number(0), number(1)


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Till]:
    async with counter(tmp_path / "one.db", US) as made:
        yield made


# ── 폴이 읽은 뒤에 적힌 주문 ────────────────────────────────────────────────


@pytest.mark.parametrize("kind", [*LISTED, *PLAIN, HOME_PAPER])
@pytest.mark.parametrize("shown", [False, True])
async def test_an_order_written_after_the_poll_read_is_not_expired_by_it(
    tmp_path: Path, kind: str, shown: bool
) -> None:
    """폴이 열린 주문을 읽은 뒤에 적힌 지난 날의 주문은, 근거의 목록을 쓰는 타입이면
    다음 폴이 본다. 보이지 않으면 거기서 보류된다. 나머지 타입은 그대로다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        await desk.limit(BESIDE, YESTERDAY)
        beside = fill_row(BESIDE, 10, 0, ord_dt=YESTERDAY)
        mine = [fill_row(MINE, 10, 4, ord_dt=YESTERDAY)] if shown else []
        desk.orders.rows = [beside]
        real: Any = desk.broker.get_order_history

        async def written_meanwhile(**given: str) -> Any:
            answer = await real(**given)
            await desk.limit(MINE, YESTERDAY)
            desk.orders.rows = [beside, *mine]
            return answer

        desk.broker.get_order_history = written_meanwhile
        await desk.go()
        desk.broker.get_order_history = real
        seen = [await desk.letters()]
        await desk.go()
        seen.append(await desk.letters())
        last = "x" if shown else "O" if kind in LISTED else "e"
        assert seen == ["oe" if kind in LISTED else "ee", f"{last}e"]
        assert await desk.bought() == ([4.0] if shown else [])


async def test_an_order_written_while_a_held_day_is_asked_is_not_expired(
    desk: Till,
) -> None:
    """보류된 날을 따로 묻는 조회의 만료도 폴의 처음에 읽은 것만이다."""
    await desk.limit(MINE, YESTERDAY)
    await desk.go()
    assert await desk.letters() == "O"
    desk.orders.rows = [fill_row(MINE, 10, 0, ord_dt=YESTERDAY)]
    real: Any = desk.broker.get_order_history

    async def written_meanwhile(**given: str) -> Any:
        answer = await real(**given)
        await desk.limit(BESIDE, YESTERDAY)
        return answer

    desk.broker.get_order_history = written_meanwhile
    await desk.go()
    assert await desk.letters() == "eo"


async def test_a_poll_that_read_no_open_order_expires_nothing(desk: Till) -> None:
    """폴이 읽은 열린 주문이 하나도 없어도, 그 뒤에 적힌 지난 날의 주문을 만료하지
    않는다."""
    ended = await desk.limit(BESIDE)
    await desk.tracker.mark_terminal(ended, "cancelled")
    real: Any = desk.broker.get_order_history

    async def written_meanwhile(**given: str) -> Any:
        answer = await real(**given)
        await desk.limit(MINE, YESTERDAY)
        return answer

    desk.broker.get_order_history = written_meanwhile
    await desk.go()
    assert await desk.letters() == "oc"


# ── 같은 번호와 날짜의 두 행 ────────────────────────────────────────────────

TIMES = {
    "같다": ("100000", "100000"),
    "다르다": ("100000", "100001"),
    "앞이 비었다": ("", "100001"),
    "뒤가 비었다": ("100000", ""),
    "둘 다 비었다": ("", ""),
}


def test_the_rows_of_two_times_are_not_folded() -> None:
    """시각이 같으면 접기는 그대로이고, 다르면 접히던 것이 맞지 않는 주문이 된다. 시각을
    보지 않던 때보다 더 접히거나 더 반영되는 칸은 없다."""
    turned = 0
    for (name, times), *filled in product(TIMES.items(), (0, 4, 10), (0, 4, 10)):
        lot = [fill_row(MINE, 10, n) for n in filled]
        was, _ = _sorted_out(_order_rows(lot))
        rows = [{**row, "ord_tmd": at} for row, at in zip(lot, times, strict=True)]
        kept, dropped = _sorted_out(_order_rows(rows))
        if times[0] == times[1]:
            assert [r.filled_quantity for r in kept] == [r.filled_quantity for r in was]
        else:
            assert (kept, len(was)) == ([], 1), name
            assert set(dropped.values()) == {
                "행끼리 수량이나 종목이나 방향이나 주문시각이 다르다"
            }
            turned += 1
    assert turned == 27


@pytest.mark.parametrize("ours", [True, False])
async def test_the_two_orders_of_one_number_are_held_off(
    desk: Till, ours: bool
) -> None:
    """주문시각이 다른 두 행은 반영하지 않고 그 계좌의 만료가 쉰다. 한 행이 되면 우리
    번호의 체결을 한 번 반영하고 만료한다."""
    await desk.limit(MINE, YESTERDAY)
    await desk.limit(BESIDE, YESTERDAY)
    odno, old = MINE if ours else STRANGER, {"ord_dt": YESTERDAY}
    two = [fill_row(odno, 10, 10, ord_tmd=at, **old) for at in ("100000", "110000")]
    rest = [BESIDE] if ours else [MINE, BESIDE]
    desk.orders.rows = [*two, *[fill_row(n, 10, 0, **old) for n in rest]]
    for _ in range(3):
        await desk.go()
        assert (await desk.letters(), await desk.bought()) == ("oo", [])
    desk.orders.rows.pop(0)
    await desk.go()
    assert await desk.letters() == ("fe" if ours else "ee")
    assert await desk.bought() == ([10.0] if ours else [])


def refused(desk: Till) -> str:
    """체결에서 셈한 값을 읽는 규칙의 매수가 막히는 까닭. 빈 글이면 열려 있다."""
    doubts = desk.tracker.doubts(ACCT)
    found = missing_fill(doubts, FillScope.SYMBOL, BOT, "AAPL")
    return found.detail if found else ""


@pytest.mark.parametrize("one_row", [True, False])
async def test_the_buy_waits_for_the_deadline_beside_our_two_rows(
    desk: Till, one_row: bool
) -> None:
    """오늘의 우리 번호의 두 행이 이어지면 매수는 읽은 폴의 기한까지 체결이 빠진 채
    열려 있고, 셋째 폴에 알리며, 기한이 지나면 막힌다. 한 행이 되거나 시각이
    같아지면 한 번 반영하고 열린다."""
    desk.scheduler = desk.new_scheduler(sync_interval=300.0)
    await desk.limit(MINE)
    desk.orders.rows = [fill_row(MINE, 10, 0)]
    await desk.go()
    assert (refused(desk), desk.titles()) == ("", [])
    desk.orders.rows = [
        fill_row(MINE, 10, 4, ord_tmd=at) for at in ("100000", "110000")
    ]
    for poll in range(1, 13):
        await desk.go()
        assert refused(desk) == ("history_overdue" if poll > 10 else ""), poll
        assert desk.titles() == ([NOTICE] if poll >= 3 else []), poll
        assert await desk.bought() == []
    if one_row:
        desk.orders.rows.pop(0)
    else:
        desk.orders.rows[0]["ord_tmd"] = "110000"
    for _ in range(2):
        await desk.go()
        assert (refused(desk), await desk.bought()) == ("", [4.0])
