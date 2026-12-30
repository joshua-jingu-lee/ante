"""고장이 감시의 창보다 길어도 못 읽은 주문을 잊지 않는다 (#4000, 스펙 18의 6.3절).

실제 규칙 엔진과 추적기와 폴러와 국내 어댑터이고 증권사의 HTTP와 시계만 가짜다. 고장의
길이와 주문의 꼴마다, 폴의 뒤에 사실과 장부가 다르면 매수가 막히는지와 되살아난 뒤
장부가 사실과 같아지는지를 본다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.broker.unfit_fills import UNSEEN
from ante.core import clock
from ante.rule.global_rules import DailyLossLimitRule
from ante.rule.strategy_rules import PositionSizeRule, UnrealizedLossLimitRule
from ante.trade.order_tracker import FillDoubt
from tests.unit._fill_verdicts import BOT_APART, OTHER_BOT, SAME, SELL, judged
from tests.unit._read_deadline import (
    BROKEN,
    CUT,
    LATE,
    LIMIT,
    NAMELESS,
    REQUEST,
    polled,
)
from tests.unit._read_deadline_busy import _failing
from tests.unit._received_rows_fills import OUTSIDE, PATHS, seen, shut_all
from tests.unit._received_rows_table import WHOLE, Bench
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, within
from tests.unit._unfinished_rig import bind, register, services
from tests.unit._unfit_rig import DAY, PRICE, UNREAD

HOUR = 3600.0
LENGTHS = {
    "기한의 앞": 300.0,
    "하루": DAY,
    "자정 둘": 35 * HOUR,
    "닷새": 5 * DAY,
}
FILLED_THEN_CANCELLED, PARTLY, OPEN = "체결 뒤 취소", "부분 체결 뒤 취소", "열린 채"
SHAPES = (FILLED_THEN_CANCELLED, PARTLY, OPEN)
ENDS = (REQUEST, CUT, BROKEN)


@asynccontextmanager
async def _account(path: Path) -> AsyncIterator[tuple[Revised, Hands]]:
    """한국 시각 14시에 선 계좌."""
    hands = Hands(path)
    with clock.use_clock(hands.clock):
        try:
            at = await revised(hands)
            hands.clock.advance(4 * HOUR)
            yield at, hands
        finally:
            for desk in reversed(hands.opened):
                if desk.db._writer is not None:
                    await within(desk.shut())


async def _ordered(at: Revised, shape: str) -> None:
    """한 번 읽은 뒤에 체결되고(부분이면 두 번째 체결이다) 그 꼴로 끝난 주문."""
    await at.submit()
    if shape == PARTLY:
        at.exchange.fill(2.0, PRICE)
    await at.poll()
    at.exchange.fill(4.0, PRICE)
    if shape != OPEN:
        await at.cancel()


async def _short(at: Revised) -> float:
    [order] = at.exchange.orders.values()
    return float(order.row["tot_ccld_qty"]) - await at.traded()


async def _told(at: Revised, order: str = SAME) -> str:
    return "".join({await _judged(at, order, kind) for kind in ("손실", "크기")})


def _loss_only(at: Revised) -> None:
    at.desk.engine.clear_rules()
    at.desk.engine.add_account_rule(DailyLossLimitRule("r", {}))


async def _judged(at: Revised, order: str, kind: str) -> str:
    engine: Any = at.desk.engine
    engine._allow_unrecovered_buy_overlap_default = True
    engine.clear_rules()
    if kind == "손실":
        engine.add_account_rule(DailyLossLimitRule("r", {}))
    else:
        engine.add_strategy_rule("s1", PositionSizeRule("r", {}))
    return await judged(at.desk, order)


@pytest.mark.parametrize("end", ENDS)
async def test_no_buy_passes_a_fill_that_was_not_read_and_the_books_recover(
    tmp_path: Path, end: str
) -> None:
    for n, (length, shape) in enumerate(product(LENGTHS, SHAPES)):
        cell = f"{length} / {shape}"
        async with _account(tmp_path / f"{n}.db") as (at, hands):
            await _ordered(at, shape)
            passed, step = 0.0, min(HOUR, LENGTHS[length])
            with _failing(at.desk, end):
                while passed < LENGTHS[length]:
                    hands.clock.advance(step)
                    passed += step
                    at.exchange.close()
                    await polled(at.desk)
                    if passed > LIMIT and await _short(at) > 0:
                        assert await _told(at) != "", f"{cell}: {passed / HOUR}시간"
                    assert await _told(at, SELL) == "", cell
            assert await _short(at) == 4.0, cell
            for _ in range(3):
                hands.clock.advance(60.0)
                assert await polled(at.desk) == "", cell
            assert await _short(at) == 0.0, cell
            assert await _told(at) == "", cell
            assert at.desk.tracker.held_fills(ACCOUNT) == [], cell


@pytest.mark.parametrize("trading", [False, True])
async def test_a_day_that_was_read_is_not_asked_again(
    tmp_path: Path, trading: bool
) -> None:
    """한 번 읽은 날은 뒤의 날들에 다시 묻지 않는다. 열린 주문이 있든 없든 같다."""
    async with _account(tmp_path / "once.db") as (at, hands):
        await _ordered(at, FILLED_THEN_CANCELLED)
        with _failing(at.desk, REQUEST):
            for _ in range(35):
                hands.clock.advance(HOUR)
                await polled(at.desk)
        days: list[int] = []
        for _ in range(4):
            if trading:
                await at.submit()
            for _ in range(2):
                hands.clock.advance(61.0)
                before = at.exchange.queries
                await at.poll()
                days.append(at.exchange.queries - before)
            hands.clock.advance(DAY)
        assert days == ([2, 1] + [1] * 6 if trading else [1] + [0] * 7)


async def test_the_days_not_read_are_kept_when_the_poller_is_registered_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """고장이 이어지는 동안 폴러를 갈아도 못 읽은 날을 잊지 않는다."""
    monkeypatch.setattr("ante.broker.fill_scheduler.CATCH_UP_BACKOFF_BASE", 0.0)
    async with _account(tmp_path / "again.db") as (at, hands):
        await _ordered(at, FILLED_THEN_CANCELLED)
        made = services(at.desk)
        made.fill_schedulers[ACCOUNT] = at.desk.poller
        with _failing(at.desk, REQUEST):
            for _ in range(5):
                hands.clock.advance(9 * HOUR)
                await register(at.desk, made)
                assert await _told(at) != ""
        assert await _short(at) == 4.0
        hands.clock.advance(HOUR)
        assert await register(at.desk, made)
        await within(at.desk.publisher.catch_up_once())
        assert await _short(at) == 0.0


async def test_an_order_cancelled_after_a_boot_that_never_read(tmp_path: Path) -> None:
    """다시 띄운 뒤 한 번도 읽지 못한 채 취소된 주문도 그 날을 따로 묻는다."""
    async with _account(tmp_path / "boot.db") as (at, hands):
        await at.submit()
        await at.poll()
        at.desk = await hands.reboot(start=True)
        with _failing(at.desk, REQUEST):
            await polled(at.desk)
            at.exchange.fill(4.0, PRICE)
            await at.cancel()
            for _ in range(40):
                hands.clock.advance(HOUR)
                await polled(at.desk)
                assert await _told(at) != ""
        hands.clock.advance(HOUR)
        await at.poll()
        assert await _short(at) == 0.0
        assert await _told(at) == ""


STAYS = (REQUEST, LATE, CUT, BROKEN, NAMELESS)


@pytest.mark.parametrize("end", STAYS)
async def test_a_day_that_is_never_read_is_told_and_ends_with_the_bot(
    tmp_path: Path, end: str
) -> None:
    """그 날의 조회가 이어서 실패하거나 그 날에 번호 없는 체결이 있으면 막힌 채이고,
    6시간마다 알린다. 다른 보류처럼 봇을 지우면 끝난다."""
    async with _account(tmp_path / "never.db") as (at, hands):
        bind(at.desk)
        await _ordered(at, FILLED_THEN_CANCELLED)
        with _failing(at.desk, REQUEST if end == NAMELESS else end):
            for _ in range(35):
                hands.clock.advance(HOUR)
                await polled(at.desk)
        at.desk.forget()
        with _failing(at.desk, end):
            for n in range(1, 13):
                hands.clock.advance(HOUR)
                assert await polled(at.desk) == ""
                assert await _told(at) != "", n
            assert at.desk.titles().count(UNREAD) == 2
            [held] = at.desk.tracker.held_fills(ACCOUNT)
            assert held.unfit.reason == UNSEEN
            await at.desk.treasury.allocate(OTHER_BOT, 1_000_000.0)
            _loss_only(at)
            assert await judged(at.desk, BOT_APART) != ""
            assert at.desk.manager is not None
            await within(at.desk.manager.delete_bot(BOT))
            assert at.desk.tracker.held_fills(ACCOUNT) == []
            hands.clock.advance(HOUR)
            assert await polled(at.desk) == ""
            assert at.desk.tracker.held_fills(ACCOUNT) == []


@pytest.mark.parametrize("own", ["sell_old", "buy_old"])
async def test_no_buy_passes_while_the_reconcile_rests_on_an_unread_day(
    tmp_path: Path, own: str
) -> None:
    """대사가 고치지 않고 쉬는 칸마다 그 종목의 매수가 세 범위의 규칙에서 막힌다."""
    rested = 0

    async def look(ready: Bench, when: str) -> None:
        nonlocal rested
        doubt = await ready.desk.tracker.fill_doubt(ACCOUNT, SYMBOL)
        if when != "대사 뒤":
            return
        assert doubt is FillDoubt.HELD
        rested += 1
        engine: Any = ready.desk.engine
        engine._allow_unrecovered_buy_overlap_default = True
        ready.desk.treasury.get_synced_price = lambda _: (1000.0, None)
        for kind in (DailyLossLimitRule, UnrealizedLossLimitRule, PositionSizeRule):
            engine.clear_rules()
            engine.add_account_rule(kind("r", {}))
            assert (await judged(ready.desk, SAME)).startswith("fills_unsettled: ")

    paths = [path for path in PATHS if path != "between"]
    for n, (path, outside) in enumerate(product(paths, OUTSIDE)):
        made = Hands(tmp_path / f"{own}{n}.db")
        with clock.use_clock(made.clock):
            try:
                await seen(made, own, path, outside, WHOLE, look=look)
            finally:
                await shut_all(made)
    assert rested == len(paths) * len(OUTSIDE)


async def test_a_day_that_is_asked_apart_does_not_widen_the_question(
    tmp_path: Path,
) -> None:
    """못 읽은 날에 번호 없는 체결이 있어도 오늘의 조회와 만료는 온전하다(5.4절)."""
    async with _account(tmp_path / "apart.db") as (at, hands):
        await _ordered(at, FILLED_THEN_CANCELLED)
        first = next(iter(at.exchange.orders.values()))
        with _failing(at.desk, REQUEST):
            for _ in range(35):
                hands.clock.advance(HOUR)
                await polled(at.desk)
        hands.clock.advance(61.0)
        placed = type(first)
        row = {**first.row, "odno": "", "tot_ccld_qty": "1", "pdno": "000990"}
        at.exchange.orders["없음"] = placed(row, 0.0, False)
        asked = []
        real = at.desk.broker.get_order_history

        async def noted(**given: Any) -> Any:
            asked.append((given["from_date"], given["to_date"]))
            rows = at.exchange.orders
            kept = dict(rows)
            for number, order in kept.items():
                if not given["from_date"] <= order.row["ord_dt"] <= given["to_date"]:
                    del rows[number]
            try:
                return await real(**given)
            finally:
                rows.clear()
                rows.update(kept)

        at.desk.broker.get_order_history = noted
        assert await polled(at.desk) == ""
        day = first.row["ord_dt"]
        assert asked == [(day, day)]
        assert await at.desk.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
        filled = await at.traded()
        assert filled == 4.0, "같은 목록의 온전한 행은 반영한다"
        assert await _told(at) != "", "그 날을 온전히 읽을 때까지 막는다"
        del at.exchange.orders["없음"]
        assert await polled(at.desk) == ""
        assert await _told(at) == ""
