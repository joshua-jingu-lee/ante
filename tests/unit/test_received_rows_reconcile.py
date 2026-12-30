"""받은 행의 대사의 표 밖의 칸 (#3958).

어댑터가 싣는 수량 0의 행, 규칙의 판정과 매도, 두 알림, 기동의 첫 대사, 수동 대사,
추적기를 읽지 못할 때, 정정으로 번호의 날짜가 바뀐 매도다.
"""

from __future__ import annotations

import itertools
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import ante.main as main_module
from ante.broker.exceptions import APIError, IncompleteListError
from ante.eventbus.events import NotificationEvent, PositionMismatchEvent
from tests.unit._holdings_verdicts import FRESH, RULES, _limit, _placed
from tests.unit._received_rows_table import (
    DAY,
    HELD,
    WHOLE,
    Bench,
    bench,
    said,
    world,
)
from tests.unit._stop_limit_rig import SYMBOL, Hands, hands
from tests.unit._unfinished_rig import (
    ACCOUNT,
    HISTORY,
    HOLDINGS,
    KEY_NOT_TEXT,
    LOT,
    NO_KEYS,
    NOTICE,
    RECOVERED,
    CutExchange,
    bind,
    poll_through,
    register,
    services,
)
from tests.unit.ipc.test_broker_commands import _Harness
from tests.unit.test_unfinished_lists_consumers import (
    MISMATCH,
    OTHER,
    holding,
    reconciler,
    reconciling,
)

__all__ = ["hands"]

REASON = "자기 매도의 체결을 다 확인하지 못해 보정하지 않음"
UNREAD = "마지막 체결 내역을 다 반영하지 못해 보정하지 않음"


# ── 어댑터 ──


@pytest.mark.parametrize(
    ("given", "carried"),
    [
        ({"hldg_qty": "0"}, True),
        ({"hldg_qty": "0.0"}, True),
        ({"hldg_qty": 0}, True),
        ({}, False),
        ({"hldg_qty": "-3"}, False),
        ({"hldg_qty": "0", "pdno": ""}, False),
        ({"hldg_qty": "0", "pdno": None}, False),
    ],
)
async def test_only_a_row_that_says_zero_is_carried_to_the_reconcile(
    hands: Hands, given: dict[str, Any], carried: bool
) -> None:
    ready = await bench(hands)
    held = {"pdno": OTHER, "hldg_qty": "3", "pchs_avg_pric": "1000"}
    ready.exchange._rows = lambda name: [  # type: ignore[method-assign]
        held,
        {"pdno": SYMBOL, **given},
    ]
    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    broker = ready.desk.broker
    with pytest.raises(IncompleteListError) as reconciled:
        await broker.get_account_positions()
    zero = [{"symbol": SYMBOL, "quantity": 0.0, "avg_price": 0.0}]
    rows = reconciled.value.received
    assert [row["symbol"] for row in rows] == [OTHER] + [SYMBOL] * carried
    assert rows[1:] == zero * carried
    assert reconciled.value.whole_rows is True

    with pytest.raises(IncompleteListError) as valued:
        await broker.get_positions()
    assert [row["symbol"] for row in valued.value.received] == [OTHER]

    ready.exchange.cut = {}
    assert [row["symbol"] for row in await broker.get_account_positions()] == [OTHER]


async def test_a_blank_quantity_is_not_a_list(hands: Hands) -> None:
    """빈 글의 수량은 전처럼 해석 오류이고 대사의 결과가 0이다."""
    ready = await bench(hands)
    ready.exchange._rows = lambda name: [  # type: ignore[method-assign]
        {"pdno": SYMBOL, "hldg_qty": ""}
    ]
    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    with pytest.raises(json.JSONDecodeError):
        await ready.desk.broker.get_account_positions()
    assert await ready.reconcile(NO_KEYS) == []
    assert await ready.book() == (HELD, 1000.0)


async def test_no_received_row_is_no_verdict(hands: Hands) -> None:
    ready = await bench(hands)
    assert await ready.reconcile(NO_KEYS) == []
    assert await ready.book() == (HELD, 1000.0)


# ── 규칙과 매도 ──


def _hide(exchange: CutExchange) -> None:
    """합계는 그대로이고 받지 못한 종목의 행만 없는 온전한 목록."""
    rows = exchange._rows
    exchange._rows = lambda name: [  # type: ignore[method-assign]
        row for row in rows(name) if row.get("pdno") not in exchange.hidden
    ]


async def test_the_rules_read_the_corrected_quantity_and_sells_go_out(
    tmp_path: Path, hands: Hands
) -> None:
    """받은 종목의 규칙의 판정이 그 행이 보유의 전부인 목록(#3933의 앞)과 같다."""
    seen: dict[tuple[str, float], set[bool]] = {}
    for rule, actual in itertools.product(RULES, (LOT + 5, LOT - 3, 0.0)):
        verdicts = []
        for shape in (WHOLE, NO_KEYS):
            made = Hands(tmp_path / f"{rule}-{actual:g}-{shape}.db")
            made.clock = hands.clock
            try:
                desk, exchange = await holding(made, actual)
                exchange.hidden = {OTHER}
                if shape == WHOLE:
                    _hide(exchange)
                desk.engine.load_rules_from_config([{**RULES[rule], "enabled": True}])
                desk.treasury._sync_interval_seconds = 300
                exchange.prices = {SYMBOL: 900.0}
                exchange.cut = {} if shape == WHOLE else {HOLDINGS: shape}
                await reconciling(desk).run_once()
                try:
                    await desk.treasury._do_sync(desk.broker, desk.positions)
                except APIError:
                    assert shape == NO_KEYS
                (row,) = await desk.trades.get_positions(
                    desk.bot.bot_id, include_closed=True, account_id=ACCOUNT
                )
                assert row.quantity == actual
                buys = [
                    await _placed(desk, exchange, _limit(symbol))
                    for symbol in (SYMBOL, FRESH[0])
                ]
                assert await _placed(desk, exchange, _limit(SYMBOL, "sell"))
                verdicts.append(buys)
            finally:
                for opened in made.opened:
                    await opened.shut()
        assert verdicts[0] == verdicts[1], (rule, actual)
        seen[rule, actual] = set(verdicts[0])
    assert set().union(*seen.values()) == {True, False}


# ── 알림 ──


async def test_the_two_notices_keep_their_own_pace(hands: Hands) -> None:
    ready = await world(hands, "sell_cancelled", "cut")
    bind(ready.desk)
    ready.exchange.positions = {SYMBOL: 7.0}
    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    ready.heard.clear()
    scheduler = ready.scheduler()
    for _ in range(4):
        assert await scheduler.run_once() == []
    told = [e for e in ready.heard if isinstance(e, NotificationEvent)]
    assert [e.title for e in told] == [MISMATCH] * 2 + [NOTICE] + [MISMATCH] * 2
    assert {(e.level, e.message) for e in told if e.title == MISMATCH} == {
        (
            "critical",
            f"계좌: `{ACCOUNT}` · 봇: `{ready.desk.bot.bot_id}` · 종목: `{SYMBOL}`\n"
            f"내부: 10주 · 브로커: 7주\n사유: {REASON}",
        )
    }
    assert await ready.book() == (HELD, 1000.0)

    await ready.poll()
    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    assert len(await scheduler.run_once()) == 1
    assert await ready.book() == (7.0, 1000.0)
    ready.exchange.cut = {}
    await scheduler.run_once()
    assert [e.title for e in ready.heard if isinstance(e, NotificationEvent)][
        -1
    ] == RECOVERED


# ── 기동 ──


async def test_the_first_reconcile_after_a_boot_puts_off_an_outside_buy_too(
    hands: Hands,
) -> None:
    """따라잡기가 끝까지 오지 않은 계좌의 첫 대사는 받은 종목의 외부 매수도 미룬다.
    이력을 읽은 뒤의 대사가 고친다."""
    desk, exchange = await holding(hands, LOT + 2)
    await desk.give(_limit(SYMBOL, "sell"))
    exchange.hidden = set()
    exchange.cut = {HISTORY: NO_KEYS, HOLDINGS: NO_KEYS}
    made = services(desk)
    made.bot_manager = desk.manager
    assert await register(desk, made) is False
    assert ACCOUNT in made.fill_catch_up_failed_accounts
    await main_module._register_reconcile_scheduler_for_account(
        made, desk.account, reconciler(desk), 1800
    )
    scheduler = made.reconcile_schedulers[ACCOUNT]
    try:
        assert (await desk.trades.get_positions(desk.bot.bot_id))[0].quantity == LOT
        exchange.cut = {HOLDINGS: NO_KEYS}
        await poll_through(desk)
        await scheduler.run_once()
        (row,) = await desk.trades.get_positions(desk.bot.bot_id)
        assert row.quantity == LOT + 2
    finally:
        await scheduler.stop()


# ── 수동 대사 ──


@pytest.mark.parametrize(
    ("history", "corrections"),
    [("cut", 0), ("cut_failed", 0), ("paper", 1), ("failed", 0), ("never", 0)],
)
async def test_a_past_buy_does_not_explain_the_manual_reconcile_either(
    hands: Hands, history: str, corrections: int
) -> None:
    """보유가 온전한 수동 대사도 끊긴 목록을 받은 동안만 지난 날의 매수를 뺀다. 마지막
    이력을 다 반영하지 못했으면 고치지 않고 쉰다(#4000)."""
    ready = await world(hands, "buy_past", history)
    harness = _manual(ready)
    asked = {"account_id": ACCOUNT, "fix": True}
    ready.exchange.positions = {SYMBOL: HELD + 2}
    ready.exchange.cut = {}
    ready.heard.clear()
    answer = await harness.send("broker.reconcile", asked)
    assert answer["result"]["corrections"] == corrections
    told = {"cut": UNREAD, "cut_failed": UNREAD, "paper": "외부 매수"}
    assert told.get(history, "ante 미반영 체결") in str(said(ready.heard))
    assert (await ready.book())[0] == HELD + 2 * corrections

    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    ready.exchange.positions = {SYMBOL: 1.0}
    answer = await harness.send("broker.reconcile", asked)
    assert answer["error"]["code"] == "BROKER_API_ERROR"
    assert (await ready.book())[0] == HELD + 2 * corrections


def _manual(ready: Bench) -> _Harness:
    harness = _Harness(
        bots=[{"bot_id": ready.desk.bot.bot_id, "account_id": ACCOUNT}],
        reconciler=ready.reconciler,  # type: ignore[arg-type]
    )
    harness.account.get_broker = AsyncMock(return_value=ready.desk.broker)
    return harness


# ── 추적기 ──


@pytest.mark.parametrize("history", ["whole", "cut"])
async def test_an_unreadable_tracker_only_stops_the_shrinking(
    hands: Hands,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    history: str,
) -> None:
    """추적기를 읽지 못해도 이력을 다 반영했으면 고친다. 아니면 그 종목은 쉬고, 회는
    예외로 끝나지 않는다(#4000)."""
    ready = await world(hands, "none", history)

    async def broken(*args: Any, **given: Any) -> Any:
        raise RuntimeError("fake")

    monkeypatch.setattr(ready.desk.tracker, "_records", broken)
    ready.exchange.positions = {SYMBOL: 7.0}
    with caplog.at_level(logging.ERROR):
        told = said(await ready.reconcile(NO_KEYS))
    shrunk = history == "whole"
    assert (await ready.book())[0] == (7.0 if shrunk else HELD)
    assert (REASON in str(told)) is not shrunk
    assert ("줄이는 보정을 쉼" in caplog.text) is not shrunk
    ready.exchange.positions = {SYMBOL: 12.0}
    told = said(await ready.reconcile(NO_KEYS))
    assert (await ready.book())[0] == (12.0 if shrunk else HELD)
    assert (UNREAD in str(told)) is not shrunk


@pytest.mark.parametrize("renumbered", [True, False])
async def test_the_date_of_a_modified_number_keeps_a_sell_waiting(
    hands: Hands, renumbered: bool
) -> None:
    """제출일이 조회의 시작일보다 앞이어도 정정으로 난 번호의 날짜가 뒤면 쉰다.

    추적은 끝난 주문에도 그 번호의 날짜의 체결을 붙인다(#3946).
    """
    ready = await bench(hands)
    tracker = ready.desk.tracker
    odno = await ready.order("sell")
    hands.clock.advance(DAY)
    if renumbered:
        assert await tracker.begin_modify(odno) == odno
        assert await tracker.finish_modify(odno, "0000000777")
        tracker.end_modify(odno)
    await tracker.mark_terminal(odno, "failed")
    await ready.order("buy", symbol=OTHER)
    await ready.poll(cut=NO_KEYS)
    ready.exchange.positions = {SYMBOL: 7.0}
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == (HELD if renumbered else 7.0)


async def test_the_facts_of_one_account_do_not_reach_another(hands: Hands) -> None:
    ready = await world(hands, "sell_cancelled", "cut")
    tracker = ready.desk.tracker
    bot = ready.desk.bot.bot_id
    tracker.history_applied("another")
    assert await tracker.sell_may_fill(ACCOUNT, bot, SYMBOL)
    assert not await tracker.sell_may_fill("another", bot, SYMBOL)
    assert not await tracker.sell_may_fill(ACCOUNT, "b2", SYMBOL)
    assert not await tracker.sell_may_fill(ACCOUNT, bot, OTHER)


async def test_a_poll_with_nothing_to_ask_counts_as_whole(hands: Hands) -> None:
    """물을 주문이 없는 폴은 온전한 폴이다. 끊긴 목록의 기억도 지운다."""
    ready = await bench(hands, polled=False)
    await ready.order("sell", "failed")
    tracker, bot = ready.desk.tracker, ready.desk.bot.bot_id
    tracker.list_cut(ACCOUNT, IncompleteListError("fake", query="q", received=[]))
    assert await tracker.sell_may_fill(ACCOUNT, bot, SYMBOL)
    before = ready.exchange.queries
    await ready.poll()
    assert ready.exchange.queries == before
    assert not await tracker.sell_may_fill(ACCOUNT, bot, SYMBOL)
    assert ACCOUNT not in tracker._list_cut


async def test_a_broken_key_does_not_mark_the_list_as_cut(hands: Hands) -> None:
    ready = await world(hands, "buy_past", "never")
    await ready.poll(cut=KEY_NOT_TEXT)
    assert ACCOUNT not in ready.desk.tracker._list_cut
    await ready.poll(cut=NO_KEYS)
    await ready.poll(cut=KEY_NOT_TEXT)
    assert ACCOUNT in ready.desk.tracker._list_cut
    assert await poll_through(ready.desk) is not None
    ready.exchange.cut = {}
    assert await poll_through(ready.desk) is None
    assert ACCOUNT not in ready.desk.tracker._list_cut


# ── 받아들이는 대가 ──


async def test_a_buy_of_the_day_hides_a_difference_left_by_an_earlier_round(
    hands: Hands,
) -> None:
    """받지 못해 남은 차이가 당일의 매수로 설명되면 그 매수가 끝날 때까지 남는다."""
    ready = await bench(hands)
    ready.exchange.positions = {SYMBOL: HELD + 2}
    ready.exchange.hidden = {SYMBOL}
    assert await ready.reconcile(NO_KEYS) == []
    odno = await ready.order("buy")
    ready.exchange.hidden = set()
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == HELD
    await ready.desk.tracker.mark_terminal(odno, "cancelled")
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == HELD + 2


async def test_the_paper_fallback_waits_and_the_reconcile_leaves_the_buy_to_it(
    hands: Hands,
) -> None:
    """메우기가 쉬는 동안의 자기 매수는 대사가 고치지 않고 온전한 폴이 든다."""
    ready = await bench(hands, paper=True)
    odno = await ready.order("buy")
    ready.exchange.positions = {SYMBOL: HELD + 5}
    ready.exchange.cut = {HOLDINGS: NO_KEYS}
    assert await poll_through(ready.desk) is not None
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == HELD
    await ready.poll()
    assert await ready.desk.status(odno) == "filled"
    assert (await ready.book())[0] == HELD + 5
    assert await ready.reconcile(WHOLE) == []


@pytest.mark.parametrize("fails_first", [True, False])
async def test_a_poll_between_the_question_and_the_correction(
    hands: Hands, fails_first: bool
) -> None:
    """물음과 보정의 사이에 폴이 체결을 반영해도 보정은 증권사의 총량을 덮는다."""
    ready = await bench(hands)
    held = 2 * HELD
    await ready.put(held)
    odno = await ready.order("sell")
    await ready.poll()
    ready.exchange.fill(4.0, odno=odno)
    ready.exchange.positions = {SYMBOL: held - 7}
    polled: list[float] = []

    async def poll(event: PositionMismatchEvent) -> None:
        if not polled:
            await ready.poll(failed=fails_first)
            polled.append((await ready.book())[0])

    ready.desk.bus.subscribe(PositionMismatchEvent, poll)
    await ready.reconcile(NO_KEYS)
    assert polled == [held if fails_first else held - 4]
    assert (await ready.book())[0] == held - 7
    await ready.poll()
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == held - 7


async def test_a_book_that_fell_to_zero_stays_and_is_only_told(hands: Hands) -> None:
    """보정한 뒤 같은 매도가 한 번 더 들어 장부가 0이면 다음 대사들이 고치지 않는다."""
    ready = await bench(hands)
    odno = await ready.order("sell")
    await ready.poll()
    ready.exchange.fill(4.0, odno=odno)
    ready.exchange.positions = {SYMBOL: HELD - 4 - 2}
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == HELD - 6
    await ready.poll()
    assert (await ready.book())[0] == 0.0
    for shape in (NO_KEYS, WHOLE, NO_KEYS, WHOLE):
        told = await ready.reconcile(shape)
        notices = [e for e in told if isinstance(e, NotificationEvent)]
        assert [e.level for e in notices] == ["critical"]
        assert "사유: 미귀속 보유" in notices[0].message
        assert (await ready.book())[0] == 0.0
        await ready.poll()


async def test_a_past_sell_explains_until_it_expires(hands: Hands) -> None:
    ready = await world(hands, "sell_past", "cut")
    ready.exchange.positions = {SYMBOL: HELD - 3}
    for _ in range(2):
        told = said(await ready.reconcile(NO_KEYS))
        assert "ante 미반영 체결" in str(told)
        assert (await ready.book())[0] == HELD
    await ready.poll()
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == HELD - 3


async def test_a_past_buy_that_fills_after_a_cut_list_counts_once(
    hands: Hands,
) -> None:
    """날이 바뀌고 폴이 답을 받기 전의 대사는 쉬어, 뒤의 체결이 한 번만 든다(#4000)."""
    ready = await bench(hands)
    odno = await ready.order("buy")
    await ready.poll(cut=NO_KEYS)
    hands.clock.advance(DAY)
    ready.exchange.fill(4.0, odno=odno)
    ready.exchange.positions = {SYMBOL: HELD + 4}
    await ready.reconcile(NO_KEYS)
    assert (await ready.book())[0] == HELD
    await ready.poll()
    assert (await ready.book())[0] == HELD + 4
    assert await ready.reconcile(NO_KEYS) == []


async def test_a_past_buy_still_explains_when_the_key_is_broken(hands: Hands) -> None:
    """연속 키를 읽을 수 없는 응답으로 만료가 쉬면 대사는 지난 날의 매수를 센다."""
    ready = await world(hands, "buy_past", "broken")
    ready.exchange.positions = {SYMBOL: HELD + 2}
    for shape in (NO_KEYS, WHOLE):
        assert "ante 미반영 체결" in str(said(await ready.reconcile(shape)))
        assert (await ready.book())[0] == HELD
    await ready.poll(cut=NO_KEYS)
    assert UNREAD in str(said(await ready.reconcile(WHOLE)))
    assert (await ready.book())[0] == HELD
    await ready.poll()
    await ready.reconcile(WHOLE)
    assert (await ready.book())[0] == HELD + 2
