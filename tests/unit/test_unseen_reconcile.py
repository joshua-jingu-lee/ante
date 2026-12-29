"""체결을 다 반영했다고 말할 수 없는 종목은 대사가 고치지 않는다 (#3958, trade/03-07).

기동 뒤 체결 내역을 온전히 읽지 못했고 체결이 더 올 수 있는 자기 주문이 있는 종목과,
주문번호 없는 체결이 있는 종목이다. 보류된 체결의 것은 ``test_held_reconcile`` 에 있다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.eventbus.events import NotificationEvent, PositionMismatchEvent
from ante.trade.order_tracker import FillDoubt
from tests.unit._received_rows_table import DAY, HELD, NEW, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._unfinished_rig import ACCOUNT, HISTORY, NO_KEYS, NOTICE, bind
from tests.unit._unseen_reconcile_table import (
    BOOTED,
    FILLED,
    NAMELESS,
    OUTSIDE,
    Cell,
    Walk,
    counted,
    line,
)
from tests.unit.unseen_reconcile_before import MAIN, NOT_HELD, UNSEEN, Rows

__all__ = ["hands"]


def _read(rows: Rows, cells: list[Cell]) -> list[Walk]:
    """얼린 표의 칸."""
    return [
        Walk(
            HELD + (FILLED if cell[1] == "buy" else -FILLED) + outside,
            *map(float, text.split(":")),
        )
        for cell in cells
        for outside, text in zip(OUTSIDE, rows[cell].split(), strict=True)
    ]


@pytest.mark.parametrize(
    ("cells", "before"),
    [
        (BOOTED, [(16, 32, 8), (48, 80, 20), (32, 104, 16)]),
        (NAMELESS, [(14, 14, 3), (10, 10, 3), (19, 19, 3)]),
    ],
    ids=["booted", "nameless"],
)
async def test_a_fill_not_read_yet_is_counted_once(
    tmp_path: Path, cells: list[Cell], before: list[tuple[int, int, int]]
) -> None:
    """다시 띄운 뒤의 288칸과 번호 없는 체결의 36칸. 틀리는 칸이 0이다."""
    for rows in (NOT_HELD, MAIN, UNSEEN):
        assert list(rows) == BOOTED + NAMELESS
    assert [counted(_read(r, cells)) for r in (NOT_HELD, MAIN, UNSEEN)] == before
    found = [walk for cell in cells for walk in await line(tmp_path, cell)]
    assert counted(found) == (0, 0, 0)
    for walk in found:
        assert walk.last == walk.actual
        assert walk.first == walk.second in (HELD, walk.actual)


async def _booted(hands: Hands, side: str, *, failed: bool = False) -> Bench:
    """체결이 난 주문을 남기고 끈 뒤, 온전하지 않은 카치업으로 다시 띄운 계좌."""
    before = await bench(hands)
    odno = await before.order(side)
    before.exchange.fill(FILLED, odno=odno)
    await before.desk.shut()
    ready = Bench(await hands.boot(start=False), before.exchange)
    bind(ready.desk)
    ready.exchange.hidden = {odno}
    await ready.poll(cut="" if failed else NO_KEYS, failed=failed)
    return ready


@pytest.mark.parametrize("failed", [True, False])
@pytest.mark.parametrize(("side", "actual"), [("buy", 20.0), ("sell", 1.0)])
async def test_the_rest_ends_with_the_first_whole_poll(
    hands: Hands, side: str, actual: float, failed: bool
) -> None:
    """늘리는 보정도 쉬고 온전한 폴 뒤에 맞춘다. 주문이 없는 종목은 고친다."""
    ready = await _booted(hands, side, failed=failed)
    await ready.put(5.0, NEW)
    ready.exchange.positions = {SYMBOL: actual, NEW: 3.0}
    ready.exchange.hidden = set()
    told = await ready.reconcile(WHOLE)
    (rested,) = [
        e for e in told if isinstance(e, PositionMismatchEvent) and e.symbol == SYMBOL
    ]
    assert rested.reason == FillDoubt.UNSEEN
    assert not [
        e for e in told if isinstance(e, NotificationEvent) and SYMBOL in e.message
    ]
    assert (await ready.book())[0] == HELD
    assert (await ready.book(NEW))[0] == 3.0
    hands.clock.advance(61)
    await ready.poll()
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == actual


async def test_a_history_that_never_comes_keeps_the_symbol_resting_and_is_told(
    hands: Hands,
) -> None:
    ready = await _booted(hands, "buy")
    ready.exchange.positions = {SYMBOL: 1.0}
    for _ in range(3):
        hands.clock.advance(DAY)
        await ready.poll(cut=NO_KEYS)
        await ready.reconcile(WHOLE)
        assert (await ready.book())[0] == HELD
    assert NOTICE in ready.desk.titles()


async def test_a_cut_list_after_a_whole_poll_is_not_this_rest(hands: Hands) -> None:
    ready = await bench(hands)
    await ready.order("buy")
    await ready.poll(cut=NO_KEYS)
    assert await ready.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is None


async def test_an_account_without_a_poller_does_not_rest(hands: Hands) -> None:
    """체결 내역을 묻지 않는 계좌는 덜 체결된 주문이 있어도 쉬지 않는다."""
    ready = await bench(hands, polled=False)
    await ready.order("buy", "cancelled")
    await ready.order("sell", "cancelled")
    for actual in (17.0, 3.0):
        ready.exchange.positions = {SYMBOL: actual}
        await ready.reconcile(WHOLE)
        assert (await ready.book())[0] == actual


@pytest.mark.parametrize(
    ("symbol", "rests"), [(SYMBOL, True), ("", True), (None, True), (NEW, False)]
)
@pytest.mark.parametrize("cut", ["", NO_KEYS])
async def test_a_nameless_fill_stops_its_symbol_until_a_whole_list(
    hands: Hands, symbol: str | None, rests: bool, cut: str
) -> None:
    """종목을 모르는 행이면 모든 종목이 쉰다. 끊긴 목록 안의 행도 센다."""
    ready = await bench(hands)
    odno = await ready.order("buy", symbol=NEW)
    row = ready.exchange.orders[odno].row
    row.update(odno="", tot_ccld_qty="4", tot_ccld_amt="4000", pdno=symbol)
    await ready.poll(cut=cut)
    await ready.poll(failed=True)
    hands.clock.advance(61)
    ready.exchange.positions = {SYMBOL: 17.0}
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == (HELD if rests else 17.0)
    row.update(odno=odno, pdno=NEW)
    await ready.poll()
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == 17.0


async def test_a_nameless_fill_of_the_adapter_names_its_symbol(hands: Hands) -> None:
    ready = await bench(hands)
    odno = await ready.order("buy")
    ready.exchange.orders[odno].row.update(odno="", tot_ccld_qty="4")
    for cut in ({}, {HISTORY: NO_KEYS}):
        ready.exchange.cut = cut
        with pytest.raises(IncompleteListError) as caught:
            await ready.desk.broker.get_order_history()
        assert caught.value.nameless == {SYMBOL}
