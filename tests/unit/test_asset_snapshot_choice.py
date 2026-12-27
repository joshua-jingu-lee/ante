"""실전의 일별 스냅샷이 섞인 값을 적지 않는다 — 다음 날의 일일 손실 한도까지 (#3955).

격자의 칸마다 고치기 전의 저장과 지금의 저장을 같은 자금에서 부르고, 저마다의 행으로
다음 날의 매수를 실제 규칙 엔진에서 판정한다.
"""

from __future__ import annotations

import itertools
import logging
from collections import Counter
from collections.abc import AsyncIterator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.trade.daily_report import DailyReportScheduler
from ante.trade.performance import PerformanceTracker
from ante.treasury.treasury import Treasury
from tests.unit._exposure_rig import (
    INTERVAL,
    MODIFY,
    NO_BALANCE,
    NO_HOLDINGS,
    OUTSIDE,
    OUTSIDE_TOO,
    OWN_TOO,
    SELL,
    UNFINISHED,
    WHOLE,
    fingerprint,
    judge,
    opened,
    show,
    sync,
    written,
)
from tests.unit._snapshot_rig import (
    ASSETS,
    DAY,
    OTHER_BOT,
    OWNED,
    PROFITS,
    STATES,
    TABLE,
    YESTERDAY,
    Outcome,
    State,
    digest,
    forget_pair,
    hold,
    modifies,
    next_day,
    outcome,
    reach,
    report,
    saved,
    saved_before,
    wipe,
    write,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, SYMBOL, Desk

TODAY = date(2026, 12, 29)


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Desk]:
    async with opened(tmp_path / "ledger.db") as made:
        yield made


def _own_value(state: State) -> float:
    """우리 포지션만의 평가액. 받지 못한 종목은 앞의 동기화의 시세(1000)다."""
    return sum(
        quantity * (1000.0 if symbol in state.hidden else state.price)
        for symbol, quantity in zip(
            (SYMBOL, OWN_TOO), OWNED[state.owned][1], strict=True
        )
    )


def _check(state: State, was: Outcome, now: Outcome) -> str:
    """칸 하나의 불변식을 보고 바뀐 꼴의 이름을 준다."""
    assert was.row is not None
    old = was.row["total_asset"]
    if now.row is None:
        assert not state.paired and old <= 0, state
        assert now.verdicts[0] == was.verdicts[0], state
        return "행이 없음"
    new = now.row["total_asset"]
    assert {k: now.row[k] for k in PROFITS} == PROFITS
    assert [now.row[k] for k in ASSETS[3:]] == [was.row[k] for k in ASSETS[3:]]
    if old > 0:
        assert 0 < new <= old, state
    own = _own_value(state) + state.unallocated
    if state.paired and UNFINISHED in state.sequence and own > 0:
        assert 0 < new <= own, state
    if not state.paired or state.sequence in ((WHOLE,), (NO_BALANCE,)):
        assert now.row == was.row, state
    if now.row == was.row:
        return ""
    return "작아짐" if old > 0 else "양수가 됨"


CHANGED = Counter(
    {
        ("", "같음"): 7782,
        ("작아짐", "같음"): 3060,
        ("작아짐", "막힘"): 414,
        ("양수가 됨", "같음"): 12,
        ("양수가 됨", "막힘"): 60,
        ("행이 없음", "같음"): 248,
        ("행이 없음", "막힘"): 124,
    }
)
"행이 바뀐 꼴과 다음 날의 매수의 바뀐 꼴마다의 칸의 수(앞의 날의 행마다 하나)."


async def test_the_next_day_never_opens(desk: Desk) -> None:
    before, counted = [], Counter[tuple[str, str]]()
    modified = Counter[tuple[str, str]]()
    for state in STATES:
        await reach(desk, state)
        was = await outcome(desk, saved_before)
        now = await outcome(desk)
        before.append(was)
        what = _check(state, was, now)
        for old, new in zip(was.verdicts, now.verdicts, strict=True):
            assert old.passed or not new.passed, state
            counted[what, "막힘" if old.passed and not new.passed else "같음"] += 1
        if not what:
            continue
        pairs = zip(
            await modifies(desk, was.row), await modifies(desk, now.row), strict=True
        )
        for old, new in pairs:
            assert old.passed or not new.passed, state
            modified[what, "막힘" if old.passed and not new.passed else "같음"] += 1
    assert [o.letters for o in before] == written(TABLE, "verdicts")
    assert digest(before) == fingerprint(TABLE, "digest")
    assert counted == CHANGED
    assert modified == {key: n for key, n in CHANGED.items() if key[0]}


# ── 끝까지 오지 않은 보유의 단위 ──


async def _own_only(desk: Desk, hidden: set[str], rows: Any = None) -> dict[str, Any]:
    """두 봇이 같은 종목을 가진 계좌에서 끝까지 오지 않은 보유로 찍은 행."""
    exchange: Any = desk.exchange
    await show(desk, 4, 1000.0, 14.0, 10_000_000.0)
    await hold(desk, BOT, SYMBOL, 10.0)
    await hold(desk, OTHER_BOT, SYMBOL, 4.0)
    exchange.hidden = set()
    await sync(desk, WHOLE)
    exchange.prices = {SYMBOL: 900.0}
    exchange.hidden, exchange.held_rows = hidden, rows
    desk.hand.advance(60)  # type: ignore[attr-defined]
    await sync(desk, UNFINISHED)
    desk.treasury._unallocated = 0.0
    row = await saved(desk)
    assert row is not None
    return row


async def test_a_received_symbol_of_two_bots_counts_once(desk: Desk) -> None:
    row = await _own_only(desk, {OUTSIDE})
    assert row["ante_eval_amount"] == 14 * 900.0
    assert row["ante_purchase_amount"] == 14 * 1000.0


async def test_an_unreceived_symbol_of_two_bots_adds_every_quantity(
    desk: Desk,
) -> None:
    row = await _own_only(desk, {OUTSIDE, SYMBOL})
    assert row["ante_eval_amount"] == 14 * 1000.0
    assert row["ante_purchase_amount"] == 14 * 1000.0


async def test_every_received_row_of_a_symbol_is_added(desk: Desk) -> None:
    """한 종목이 두 행으로 오면 두 행의 평가액을 더한다."""
    rows = [(SYMBOL, 6.0), (SYMBOL, 8.0), (OUTSIDE, 4.0)]
    row = await _own_only(desk, {OUTSIDE}, rows)
    assert row["ante_eval_amount"] == 14 * 900.0
    assert row["ante_purchase_amount"] == 14 * 1000.0


REPEATS = tuple(
    itertools.product(
        (700.0, 1600.0),
        (850.0, 1300.0),
        [p for n in (1, 2, 3) for p in itertools.product((True, False), repeat=n)],
        ("none", "more", "new"),
        (0.0, 3_000.0),
    )
)
"처음의 시세, 뒤의 시세, 회마다 첫 종목을 받지 못했는가, 그 사이의 체결, 미할당."


async def test_the_last_received_price_is_kept_while_we_hold_it(desk: Desk) -> None:
    """이어지는 회에서도 받지 못한 종목은 마지막으로 받은 시세로 센다."""
    exchange: Any = desk.exchange
    for cell in REPEATS:
        first, later, pattern, traded, unallocated = cell
        second = 0.0 if traded == "new" else 3.0
        exchange.hidden = set()
        exchange.positions = {SYMBOL: 10.0, OWN_TOO: second, OUTSIDE: 4.0}
        exchange.prices, exchange.total = {SYMBOL: first, OWN_TOO: first}, None
        await hold(desk, BOT, SYMBOL, 10.0)
        await hold(desk, BOT, OWN_TOO, second)
        desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
        await sync(desk, WHOLE)
        quantity = 14.0 if traded == "more" else 10.0
        await hold(desk, BOT, SYMBOL, quantity)
        await hold(desk, BOT, OWN_TOO, 3.0)
        exchange.positions = {SYMBOL: quantity, OWN_TOO: 3.0, OUTSIDE: 4.0}
        exchange.prices = {SYMBOL: later, OWN_TOO: later}
        known = first
        for missed in pattern:
            exchange.hidden = {OWN_TOO, OUTSIDE} | ({SYMBOL} if missed else set())
            desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
            await sync(desk, UNFINISHED)
            known = known if missed else later
        desk.treasury._unallocated = unallocated
        own = quantity * known + 3.0 * (1000.0 if traded == "new" else first)
        was = await outcome(desk, saved_before)
        now = await outcome(desk)
        assert was.row is not None and now.row is not None
        assert now.row["total_asset"] == min(
            was.row["total_asset"], own + unallocated
        ), cell
        for old, new in zip(was.verdicts, now.verdicts, strict=True):
            assert old.passed or not new.passed, cell


async def test_the_kept_price_goes_with_the_position(desk: Desk) -> None:
    """포지션이 없어지면 남긴 시세도 지운다. 다시 사면 평단으로 센다."""
    exchange: Any = desk.exchange
    await show(desk, 4, 700.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    exchange.hidden = {SYMBOL, OUTSIDE}
    await sync(desk, UNFINISHED)
    for quantity, value in ((10.0, 7_000.0), (0.0, None), (10.0, 10_000.0)):
        await hold(desk, BOT, SYMBOL, quantity)
        exchange.prices = {SYMBOL: 1600.0}
        await sync(desk, UNFINISHED)
        desk.treasury._unallocated = 0.0
        if value is not None:
            row = await saved(desk)
            assert row is not None and row["ante_eval_amount"] == value
            assert row["ante_purchase_amount"] == 10_000.0


async def test_a_restart_forgets_the_kept_price(desk: Desk) -> None:
    """남긴 시세는 메모리에만 있다. 다시 띄우면 다시 받을 때까지 평단이다."""
    exchange: Any = desk.exchange
    await show(desk, 4, 700.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    exchange.hidden = {SYMBOL, OUTSIDE}
    again: Desk = await desk.hands.reboot()  # type: ignore[attr-defined]
    again.hand = desk.hand  # type: ignore[attr-defined]
    again.treasury._sync_interval_seconds = INTERVAL
    for hidden, value in (
        ({SYMBOL, OUTSIDE}, 10_000.0),
        ({OUTSIDE}, 7_000.0),
        ({SYMBOL, OUTSIDE}, 7_000.0),
    ):
        exchange.hidden = hidden
        await sync(again, UNFINISHED)
        again.treasury._unallocated = 0.0
        row = await saved(again)
        assert row is not None and row["ante_eval_amount"] == value


async def test_our_own_value_still_counts_after_the_totals_moved(desk: Desk) -> None:
    """끝까지 오지 않은 짝의 뒤에 합계만 새로 와도 우리 포지션만의 값을 견준다."""
    exchange: Any = desk.exchange
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    exchange.hidden = {OUTSIDE}
    await sync(desk, UNFINISHED)
    await show(desk, 4, 1500.0, 10.0, 11_000_000.0)
    await sync(desk, NO_HOLDINGS)
    desk.treasury._unallocated = 0.0
    was = await outcome(desk, saved_before)
    row = await saved(desk)
    assert was.row is not None and was.row["total_asset"] == 19_000.0
    assert row is not None and row["total_asset"] == 10_000.0


async def test_a_smaller_total_can_refuse_a_modify_the_next_day(desk: Desk) -> None:
    """다음 날의 일일 손실 한도는 매수의 정정도 새로 적힌 분모로 판정한다."""
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, 9, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, NO_HOLDINGS)
    desk.treasury._unallocated = 0.0
    await wipe(desk)
    was, now = await saved_before(desk), None
    await wipe(desk)
    now = await saved(desk)
    async with next_day(desk, 600.0):
        for row, passed in ((was, True), (now, False)):
            assert row is not None
            await wipe(desk)
            await write(desk, DAY, **row)
            assert (await judge(desk, MODIFY)).passed is passed
            assert (await judge(desk, SELL)).passed


async def test_an_unreceived_symbol_without_a_price_uses_its_cost(desk: Desk) -> None:
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await hold(desk, BOT, OWN_TOO, 0.0)
    await sync(desk, WHOLE)
    await hold(desk, BOT, OWN_TOO, 3.0)
    desk.exchange.positions[OWN_TOO] = 3.0  # type: ignore[attr-defined]
    desk.exchange.prices = {SYMBOL: 1000.0, OWN_TOO: 700.0}  # type: ignore[attr-defined]
    desk.exchange.hidden = {OWN_TOO, OUTSIDE}  # type: ignore[attr-defined]
    await sync(desk, UNFINISHED)
    desk.treasury._unallocated = 0.0
    row = await saved(desk)
    assert row is not None
    assert row["ante_eval_amount"] == 10_000.0 + 3 * 1000.0


async def test_nothing_of_our_own_leaves_the_old_value(desk: Desk) -> None:
    """한계: 우리 포지션도 미할당도 없으면 받지 못한 외부 보유가 그대로 남는다."""
    exchange: Any = desk.exchange
    await show(desk, 4, 1000.0, 0.0, 10_000_000.0)
    exchange.positions[OUTSIDE_TOO] = 2.0
    exchange.hidden = {OUTSIDE}
    await sync(desk, UNFINISHED)
    desk.treasury._unallocated = 0.0
    was = await outcome(desk, saved_before)
    now = await outcome(desk)
    assert now == was
    assert now.row is not None and now.row["total_asset"] == 4_000.0


async def test_the_purchase_comes_from_the_chosen_side(desk: Desk) -> None:
    """매입액은 고른 평가액과 같은 동기화의 것이다."""
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, 9, 1000.0, 10.0, 10_000_000.0)
    desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
    await sync(desk, NO_HOLDINGS)
    desk.treasury._unallocated = 0.0
    row = await saved(desk)
    assert row is not None
    assert (row["ante_eval_amount"], row["ante_purchase_amount"]) == (1e4, 1e4)


async def test_an_old_pair_still_chooses(desk: Desk) -> None:
    """스냅샷에는 기한이 없다. 두 주기를 훨씬 넘긴 짝도 견준다."""
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, 9, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, NO_HOLDINGS)
    desk.hand.advance(50 * INTERVAL)  # type: ignore[attr-defined]
    desk.treasury._unallocated = 0.0
    row = await saved(desk)
    assert row is not None and row["ante_eval_amount"] == 10_000.0


async def test_a_restart_keeps_the_stored_mix(desk: Desk) -> None:
    """한계: 다시 띄운 뒤 온전한 동기화가 없으면 저장된 값을 그대로 적는다."""
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, 9, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, NO_HOLDINGS)
    again: Desk = await desk.hands.reboot()  # type: ignore[attr-defined]
    again.treasury._unallocated = 0.0
    row = await saved(again)
    assert row is not None and row["ante_eval_amount"] == 15_000.0


# ── 일일 보고 ──


def _scheduler(desk: Desk) -> DailyReportScheduler:
    return DailyReportScheduler(
        PerformanceTracker(desk.db),
        desk.recorder,
        desk.positions,
        desk.bus,
        account_id=ACCOUNT,
        zone=KST,
        treasury=desk.treasury,
    )


async def test_the_next_report_counts_from_the_written_value(desk: Desk) -> None:
    """그날의 성과 필드는 요약의 것이고, 다음 날의 손익은 적힌 평가액에서 센다."""
    await write(desk, YESTERDAY, total_asset=9_000.0, ante_eval_amount=9_000.0)
    await desk.db.execute("DELETE FROM trades")
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, 9, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, NO_HOLDINGS)
    mixed, chosen = 15_000.0, 10_000.0
    await _scheduler(desk).run_once(TODAY)
    row = await desk.treasury.get_daily_snapshot(DAY)
    assert row is not None
    assert row["ante_eval_amount"] == chosen
    assert row["daily_pnl"] == mixed - 9_000.0
    assert row["daily_return"] == (mixed - 9_000.0) / 9_000.0
    await sync(desk, WHOLE)
    await _scheduler(desk).run_once(date(2026, 12, 30))
    after = await desk.treasury.get_daily_snapshot("2026-12-30")
    assert after is not None and after["daily_pnl"] == 10_000.0 - chosen


async def test_unfinished_days_in_a_row_repeat_the_same_profit(desk: Desk) -> None:
    """한계: 받지 못한 외부 보유만큼의 손익이 거래 없이 이어지는 날마다 적힌다."""
    exchange: Any = desk.exchange
    await desk.db.execute("DELETE FROM trades")
    for price in (1000.0, 700.0):
        await wipe(desk)
        exchange.hidden = set()
        await show(desk, 4, price, 10.0, 10_000_000.0)
        await sync(desk, WHOLE)
        await _scheduler(desk).run_once(TODAY)
        exchange.hidden = {SYMBOL, OUTSIDE}
        profits = []
        for number in (1, 2, 3):
            await sync(desk, UNFINISHED)
            day = TODAY + timedelta(days=number)
            await _scheduler(desk).run_once(day)
            row = await desk.treasury.get_daily_snapshot(day.isoformat())
            assert row is not None and row["ante_eval_amount"] == 10 * price
            profits.append(row["daily_pnl"])
        assert profits == [4 * 1000.0] * 3


async def test_failed_days_in_a_row_repeat_the_same_profit(desk: Desk) -> None:
    """한계: 보유의 요청이 실패한 날이 이어져도 같은 손익이 날마다 적힌다."""
    await desk.db.execute("DELETE FROM trades")
    await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await _scheduler(desk).run_once(TODAY)
    await show(desk, 4, 1500.0, 10.0, 10_000_000.0)
    profits = []
    for number, result in enumerate((*[NO_HOLDINGS] * 3, WHOLE), 1):
        await sync(desk, result)
        day = TODAY + timedelta(days=number)
        await _scheduler(desk).run_once(day)
        row = await desk.treasury.get_daily_snapshot(day.isoformat())
        assert row is not None
        profits.append(row["daily_pnl"])
    assert profits == [5_000.0] * 4


async def test_a_day_without_a_row(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    """온전한 동기화가 없고 셈한 값이 양수가 아니면 행이 없고, 보고는 그대로 나간다."""
    await show(desk, 40, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, 0, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, NO_HOLDINGS)
    forget_pair(desk.treasury)
    desk.treasury._unallocated = 0.0
    old = "2021-01-01"
    await write(desk, old, total_asset=1.0)
    await write(desk, YESTERDAY, total_asset=9_000.0, ante_eval_amount=9_000.0)
    caplog.set_level(logging.WARNING, logger="ante.treasury.treasury")
    assert await _scheduler(desk).run_once(TODAY) is True
    assert desk.titles() == [f"일일 성과 요약 ({DAY})"]
    assert "일별 스냅샷을 쓰지 않음" in caplog.text
    assert await desk.treasury.take_snapshot(report()) is None
    rows = await desk.treasury.get_snapshots("2021-01-01", DAY)
    assert [row["snapshot_date"] for row in rows] == [YESTERDAY]
    latest = await desk.treasury.get_latest_snapshot()
    assert latest is not None and latest["snapshot_date"] == YESTERDAY
    await sync(desk, WHOLE)
    await _scheduler(desk).run_once(date(2026, 12, 30))
    after = await desk.treasury.get_daily_snapshot("2026-12-30")
    assert after is not None
    assert (after["daily_pnl"], after["daily_return"]) == (0.0, 0.0)


# ── 가상 계좌 ──


@pytest.mark.parametrize("stored", [(0.0, 0.0), (5_000.0, 9_000.0), (20_000.0, 0.0)])
async def test_a_virtual_account_writes_as_before(
    desk: Desk, stored: tuple[float, float]
) -> None:
    """가상 계좌는 0 이하여도 행을 쓰고, 저장된 옛 값도 그대로 적는다."""
    await desk.db.execute(
        "UPDATE treasury_state SET account_balance = 0, eval_amount = ?,"
        " external_eval_amount = ?",
        stored,
    )
    await desk.db.execute("DELETE FROM bot_budgets")
    virtual = Treasury(
        desk.db, desk.bus, account_id=ACCOUNT, trading_mode=TradingMode.VIRTUAL
    )
    await virtual.load_from_db()
    live, desk.treasury = desk.treasury, virtual
    try:
        await wipe(desk)
        was = await saved_before(desk)
        await wipe(desk)
        assert await saved(desk) == was
        assert was is not None and was["total_asset"] == stored[0] - stored[1]
    finally:
        desk.treasury = live
