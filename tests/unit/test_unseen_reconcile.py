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
from tests.unit._stop_limit_rig import BOT, SYMBOL, Hands, hands
from tests.unit._unfinished_rig import ACCOUNT, HISTORY, NO_KEYS, NOTICE, bind
from tests.unit._unseen_reconcile_table import (
    BOOTED,
    FILLED,
    MISSPELLED,
    NAMELESS,
    OUTSIDE,
    Cell,
    Walk,
    counted,
    line,
)
from tests.unit.unseen_reconcile_before import (
    MAIN,
    MISSPELLED_MAIN,
    MISSPELLED_NOT_HELD,
    MISSPELLED_RAW,
    NOT_HELD,
    UNSEEN,
    Rows,
)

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


async def test_a_misspelled_symbol_of_a_nameless_fill_rests_too(tmp_path: Path) -> None:
    """앞의 0이 없거나 공백뿐이거나 앞뒤에 공백이 있는 108칸."""
    rows = (MISSPELLED_NOT_HELD, MISSPELLED_MAIN, MISSPELLED_RAW)
    assert all(list(r) == MISSPELLED for r in rows)
    assert [counted(_read(r, MISSPELLED)) for r in rows] == [
        (42, 42, 9),
        (30, 30, 9),
        (57, 57, 9),
    ]
    found = [walk for cell in MISSPELLED for walk in await line(tmp_path, cell)]
    assert counted(found) == (0, 0, 0)
    assert all(walk.last == walk.actual for walk in found)


@pytest.mark.parametrize(
    ("said", "asked", "doubted"),
    [
        ("5930", "005930", True),
        ("005930", "5930", True),
        ("0005a0", "0005A0", True),
        (" aapl", "AAPL", True),
        ("005931", "005930", False),
    ],
)
async def test_symbols_are_compared_as_they_are_sent(
    hands: Hands, said: str, asked: str, doubted: bool
) -> None:
    ready = await bench(hands)
    ready.desk.tracker.saw_nameless(ACCOUNT, "20261229", frozenset({said}))
    found = await ready.desk.tracker.fill_doubt(ACCOUNT, asked)
    assert found is (FillDoubt.NAMELESS if doubted else None)


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
@pytest.mark.parametrize("actual", [10.0, 7.0, 12.0])
async def test_the_book_keeps_its_own_spelling(
    hands: Hands, actual: float, shape: str
) -> None:
    """전략이 앞의 0 없이 낸 종목의 장부도 증권사의 같은 종목과 견준다."""
    ready = await bench(hands)
    await ready.put(0.0)
    await ready.put(HELD, "5930")
    ready.exchange.positions = {SYMBOL: actual}
    told = await ready.reconcile(shape)
    assert (await ready.book("5930"))[0] == actual
    assert (await ready.book())[0] == 0.0
    assert (told == []) is (actual == HELD)
    ready.bots = "two"
    assert await ready.reconcile(shape) == []


@pytest.mark.parametrize("held", [True, False])
async def test_a_short_symbol_of_our_order_rests_the_same_symbol(
    hands: Hands, held: bool
) -> None:
    """보류된 주문과 기동 뒤 못 본 주문의 종목도 보낸 꼴로 견준다."""
    ready = await bench(hands, polled=held)
    odno = await ready.order("buy", symbol="5930")
    ready.exchange.fill(FILLED, odno=odno)
    ready.exchange.orders[odno].row.update(pdno=SYMBOL, ord_qty="9")
    await ready.poll(failed=not held)
    found = await ready.desk.tracker.fill_doubt(ACCOUNT, SYMBOL)
    assert found is (FillDoubt.HELD if held else FillDoubt.UNSEEN)


async def test_limit_a_manual_fix_before_the_poller_is_registered(
    hands: Hands,
) -> None:
    """폴러가 등록되지 못해 이력을 물은 적이 없는 계좌의 수동 대사는 고친다."""
    before = await bench(hands)
    odno = await before.order("buy")
    before.exchange.fill(FILLED, odno=odno)
    await before.desk.shut()
    ready = Bench(await hands.boot(start=False), before.exchange)
    held = [{"symbol": SYMBOL, "quantity": 16.0, "avg_price": 1000.0}]
    await ready.reconciler.reconcile(BOT, held, account_id=ACCOUNT)
    assert (await ready.book())[0] == 16.0
    await ready.poll()
    assert (await ready.book())[0] == 20.0
    await ready.reconciler.reconcile(BOT, held, account_id=ACCOUNT)
    assert (await ready.book())[0] == 16.0


async def test_limit_a_nameless_fill_of_a_past_order_outlives_the_day(
    hands: Hands,
) -> None:
    """종목을 모르는 행이 지난 날의 열린 주문의 것이면 그 주문이 끝나야 풀린다."""
    ready = await bench(hands)
    odno = await ready.order("buy", symbol=NEW)
    ready.exchange.orders[odno].row.update(odno="", tot_ccld_qty="4", pdno="")
    ready.exchange.positions = {SYMBOL: 1.0}
    for _ in range(4):
        await ready.poll()
        await ready.reconcile(WHOLE)
        assert (await ready.book())[0] == HELD
        hands.clock.advance(DAY)
    await ready.desk.tracker.mark_terminal(odno, "expired")
    hands.clock.advance(DAY)
    await ready.poll()
    hands.clock.advance(2 * DAY)
    await ready.poll()
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == 1.0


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


@pytest.mark.parametrize("failed", [False, True])
async def test_a_list_not_applied_after_a_whole_poll_rests_too(
    hands: Hands, failed: bool
) -> None:
    """한 번 읽은 뒤에도 마지막 이력을 다 반영하지 못했으면 그 종목은 쉰다 (#4000)."""
    ready = await bench(hands)
    tracker = ready.desk.tracker
    assert await tracker.fill_doubt(ACCOUNT, SYMBOL) is None
    await ready.order("buy")
    assert await tracker.fill_doubt(ACCOUNT, SYMBOL) is None
    await ready.poll(cut="" if failed else NO_KEYS, failed=failed)
    assert await tracker.fill_doubt(ACCOUNT, SYMBOL) is FillDoubt.UNREAD
    assert await tracker.fill_doubt(ACCOUNT, NEW) is None
    hands.clock.advance(61)
    await ready.poll()
    assert await tracker.fill_doubt(ACCOUNT, SYMBOL) is None


async def test_a_list_with_only_a_nameless_fill_left_rests_that_symbol_only(
    hands: Hands,
) -> None:
    """번호 없는 체결만 있는 목록은 반영한 것이라 다른 종목까지 쉬지 않는다 (#4000)."""
    ready = await bench(hands)
    await ready.order("buy")
    odno = await ready.order("buy", symbol=NEW)
    row = ready.exchange.orders[odno].row
    row.update(odno="", tot_ccld_qty="4", tot_ccld_amt="4000")
    await ready.poll()
    tracker = ready.desk.tracker
    assert await tracker.fill_doubt(ACCOUNT, NEW) is FillDoubt.NAMELESS
    assert await tracker.fill_doubt(ACCOUNT, SYMBOL) is None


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


async def test_a_nameless_fill_seen_before_stays_through_a_cut_list_without_it(
    hands: Hands,
) -> None:
    """앞의 폴에서 본 번호 없는 체결은 다음의 끊긴 목록에 없어도 남는다."""
    ready = await bench(hands)
    first = await ready.order("buy", symbol=NEW)
    row = ready.exchange.orders[first].row
    row.update(odno="", tot_ccld_qty="4", tot_ccld_amt="4000", pdno=SYMBOL)
    await ready.poll()
    ready.exchange.hidden = {first}
    other = await ready.order("buy", symbol="111119")
    ready.exchange.orders[other].row.update(
        odno="", tot_ccld_qty="1", tot_ccld_amt="1000"
    )
    await ready.poll(cut=NO_KEYS)
    tracker = ready.desk.tracker
    for symbol in (SYMBOL, "111119"):
        assert await tracker.fill_doubt(ACCOUNT, symbol) is FillDoubt.NAMELESS


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
async def test_the_first_reconcile_after_a_boot_still_says_why_it_rests(
    hands: Hands, shape: str
) -> None:
    """외부 매수를 미루는 첫 대사도 까닭으로 쉰 종목의 이벤트는 낸다."""
    ready = await _booted(hands, "buy")
    ready.exchange.positions = {SYMBOL: 20.0}
    ready.exchange.hidden = set()
    told = await ready.reconcile(shape, skip_external_buy=True)
    (event,) = [e for e in told if isinstance(e, PositionMismatchEvent)]
    assert (event.symbol, event.reason) == (SYMBOL, FillDoubt.UNSEEN)


@pytest.mark.parametrize("why", ["rest", "buy"])
async def test_limit_a_sell_that_empties_the_book_meanwhile_leaves_it_empty(
    hands: Hands, why: str
) -> None:
    """고치지 않는 동안 자기 매도로 장부가 0이 되면 미귀속 보유로 남는다."""
    ready = await bench(hands)
    await ready.put(5.0)
    ready.exchange.positions = {SYMBOL: 8.0}
    if why == "rest":
        reason = await ready.order("buy")
        ready.exchange.fill(1.0, odno=reason)
        ready.exchange.orders[reason].row["odno"] = ""
        await ready.poll()
    else:
        reason = await ready.order("buy")
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == 5.0
    sold = await ready.order("sell")
    ready.exchange.fill(5.0, odno=sold)
    await ready.poll()
    assert (await ready.book())[0] == 0.0
    ready.exchange.positions = {SYMBOL: 3.0}
    ready.exchange.orders[reason].row.update(odno=reason, tot_ccld_qty="0")
    await ready.desk.tracker.mark_terminal(reason, "cancelled")
    await ready.poll()
    for _ in range(2):
        told = await ready.reconcile(WHOLE)
        assert "미귀속 보유" in str(told)
        assert (await ready.book())[0] == 0.0
