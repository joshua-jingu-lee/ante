"""빠진 체결이 있음을 아는 동안의 매수의 관문 (#4000, 스펙 rule-engine 07).

규칙 엔진, 자금, 추적기, 반영, 폴러, 국내 어댑터와 DB가 실제이고 증권사의 HTTP와 시계만
가짜다. 규칙의 한도는 넉넉해서 여기의 거부는 모두 이 관문의 것이다. 체결의 꼴의 전수
표는 ``_fill_verdicts.py`` 와 ``_excuse_orders.py`` 다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from itertools import product
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.broker.unfit_fills import UNSEEN
from ante.core import clock
from ante.core.fill_report import UnfitFill
from ante.eventbus.events import (
    NotificationEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
)
from ante.rule.global_rules import DailyLossLimitRule, TotalExposureLimitRule
from ante.rule.strategy_rules import (
    PositionSizeRule,
    TradeFrequencyRule,
    UnrealizedLossLimitRule,
)
from tests.unit._cancel_times import _halt
from tests.unit._fill_verdicts import (
    BOT_APART,
    ELSEWHERE,
    OTHER_BOT,
    SELL,
    SYMBOL_APART,
    judged,
)
from tests.unit._read_deadline import LIMIT
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Desk,
    Hands,
    hands,
    signal,
    within,
)
from tests.unit._unfinished_rig import bind
from tests.unit._unfit_rig import DAY, PRICE, place, polled

__all__ = ["hands"]

TITLE = "체결을 다 반영하지 못해 매수를 내지 않음"
HELD, UNLOOKED, UNOWNED, OVERDUE = (
    f"fills_unsettled: {detail}"
    for detail in ("held_fill", "unseen_day", "unowned_fill", "history_overdue")
)
STATES = (HELD, UNLOOKED, UNOWNED, OVERDUE)


def _all_rules(desk: Desk) -> None:
    """다섯 규칙을 넉넉한 한도로 켠다. 미실현 손실과 포지션 크기는 두 전략에 건다."""
    engine = desk.engine
    engine.clear_rules()
    engine.add_account_rule(DailyLossLimitRule("r", {"max_daily_loss_percent": 1.0}))
    engine.add_account_rule(TradeFrequencyRule("r", {"max_trades_per_hour": 1000}))
    for strategy_id in ("s1", "s2"):
        engine.add_strategy_rule(
            strategy_id, PositionSizeRule("r", {"max_position_percent": 1.0})
        )


def _loss_only(desk: Desk) -> None:
    desk.engine.clear_rules()
    desk.engine.add_account_rule(
        DailyLossLimitRule("r", {"max_daily_loss_percent": 1.0})
    )


async def _held(at: Revised, hands: Hands) -> dict[str, Any]:
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await polled(at)
    return row


async def _unlooked(at: Revised, hands: Hands) -> dict[str, Any]:
    """취소된 주문을 두고 다시 띄운 뒤 아직 이력을 읽지 않았다."""
    row = await place(at, "limit")
    await at.cancel()
    at.desk = await hands.reboot(start=True)
    return row


async def _unowned(at: Revised, hands: Hands) -> dict[str, Any]:
    """이력을 한 번 온전히 읽은 뒤에 온 번호 없는 체결이다."""
    row = await place(at, "limit")
    await at.poll()
    at.exchange.fill(4.0, PRICE)
    row["odno"], row["_kept"] = "", row["odno"]
    assert await polled(at) == "IncompleteListError"
    return row


async def _overdue(at: Revised, hands: Hands) -> dict[str, Any]:
    """읽은 폴의 뒤 기한을 넘기도록 폴이 없었다."""
    row = await place(at, "limit")
    await at.poll()
    hands.clock.advance(LIMIT + 1)
    return row


ARRANGED = {HELD: _held, UNLOOKED: _unlooked, UNOWNED: _unowned, OVERDUE: _overdue}


async def _arranged(hands: Hands, state: str) -> tuple[Revised, dict[str, Any]]:
    at = await revised(hands)
    row = await ARRANGED[state](at, hands)
    _loss_only(at.desk)
    return at, row


# ── 풀림 (T5) ──


@pytest.mark.parametrize("state", STATES)
async def test_the_next_buy_leaves_when_the_state_ends(
    hands: Hands, state: str
) -> None:
    at, row = await _arranged(hands, state)
    assert await judged(at.desk, SYMBOL_APART) == state
    if state == HELD:
        row["tot_ccld_qty"] = "4"
    elif state == UNOWNED:
        row["odno"] = row["_kept"]
    await at.poll()
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_an_answer_without_a_fill_ends_the_hold(hands: Hands) -> None:
    at, row = await _arranged(hands, HELD)
    row.update(tot_ccld_qty="0", tot_ccld_amt="0")
    await at.poll()
    assert await judged(at.desk, SYMBOL_APART) == ""


@pytest.mark.parametrize("state", [HELD, UNOWNED])
async def test_the_deletion_of_the_bot_ends_it(hands: Hands, state: str) -> None:
    """알림이 적는 길이다. 번호 없는 체결은 그 날을 더 묻지 않는 다음 폴에서 풀린다."""
    at, _ = await _arranged(hands, state)
    bind(at.desk)
    at.exchange.close()
    hands.clock.advance(DAY)
    await polled(at)
    hands.clock.advance(DAY)
    await polled(at)
    await at.desk.treasury.allocate(OTHER_BOT, 1_000_000.0)
    assert await judged(at.desk, BOT_APART) == state
    assert at.desk.manager is not None
    await within(at.desk.manager.delete_bot(BOT))
    if state == UNOWNED:
        assert await judged(at.desk, BOT_APART) == state
        hands.clock.advance(2 * DAY)
        await polled(at)
    assert await judged(at.desk, BOT_APART) == ""


async def test_a_day_that_is_asked_no_more_forgets_the_fill_without_a_number(
    hands: Hands,
) -> None:
    """그 날의 주문이 끝나고 감시의 창을 지나면 묻지 않는다. 물을 것이 없는 폴이다."""
    at, _ = await _arranged(hands, UNOWNED)
    await at.cancel()
    assert await polled(at) == "IncompleteListError"
    assert await judged(at.desk, SYMBOL_APART) == UNOWNED
    hands.clock.advance(DAY)
    await polled(at)
    hands.clock.advance(2 * DAY)
    before = at.exchange.queries
    assert await polled(at) == ""
    assert at.exchange.queries == before
    assert await judged(at.desk, SYMBOL_APART) == ""


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("state", [HELD, UNOWNED])
async def test_a_poll_that_did_not_read_ends_nothing(
    hands: Hands, state: str, cut: bool
) -> None:
    at, _ = await _arranged(hands, state)
    at.desk.broker.get_order_history = AsyncMock(
        side_effect=IncompleteListError("cut", query="q", received=[])
        if cut
        else RuntimeError("down")
    )
    assert await polled(at) != ""
    assert await judged(at.desk, SYMBOL_APART) == state


async def test_a_day_asked_apart_keeps_and_ends_its_fill_without_a_number(
    hands: Hands,
) -> None:
    """따로 묻는 날의 이력에서만 본 것도 막고, 폴의 도중에 풀렸다가 다시 서지 않는다."""
    at = await revised(hands)
    row = await _held(at, hands)
    at.exchange.close()
    hands.clock.advance(3 * DAY)
    await polled(at)
    nameless = {**row, "odno": "", "tot_ccld_qty": "1", "tot_ccld_amt": "995"}
    placed = type(at.exchange.orders[row["odno"]])
    at.exchange.orders["없음"] = placed(nameless, 0.0, False)
    engine = at.desk.engine
    engine.clear_rules()
    engine.add_strategy_rule("s1", PositionSizeRule("r", {"max_position_percent": 1.0}))
    assert await judged(at.desk, SYMBOL_APART) == "", "보류는 다른 종목에 닿지 않는다"
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == UNOWNED
    real, during = at.desk.broker.get_order_history, []

    async def asking(**given: Any) -> Any:
        during.append(await judged(at.desk, SYMBOL_APART))
        return await real(**given)

    at.desk.broker.get_order_history = asking
    await polled(at)
    assert during == [UNOWNED]
    assert await judged(at.desk, SYMBOL_APART) == UNOWNED
    del at.exchange.orders["없음"]
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == ""
    assert at.desk.tracker.held_fills(ACCOUNT) != []


async def test_a_whole_list_of_today_ends_it_beside_a_hold_of_today(
    hands: Hands,
) -> None:
    """같은 날에 보류가 남아 있어도, 본 조회가 그 날을 온전히 읽었으면 풀린다."""
    at = await revised(hands)
    row = await _held(at, hands)
    nameless = {**row, "odno": "", "tot_ccld_qty": "1", "tot_ccld_amt": "995"}
    placed = type(at.exchange.orders[row["odno"]])
    at.exchange.orders["없음"] = placed(nameless, 0.0, False)
    engine = at.desk.engine
    engine.clear_rules()
    engine.add_strategy_rule("s1", PositionSizeRule("r", {"max_position_percent": 1.0}))
    assert await polled(at) == "IncompleteListError"
    assert await judged(at.desk, SYMBOL_APART) == UNOWNED
    del at.exchange.orders["없음"]
    await polled(at)
    assert at.desk.tracker.held_fills(ACCOUNT) != []
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_fill_without_a_number_on_a_cut_list_stops_the_buy(
    hands: Hands,
) -> None:
    at = await revised(hands)
    await at.desk.hold()
    await place(at, "limit")
    _loss_only(at.desk)
    cut = IncompleteListError("cut", query="q", received=[])
    at.desk.broker.get_order_history = AsyncMock(side_effect=cut)
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == ""
    cut.nameless = frozenset({SYMBOL})
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == UNOWNED


async def test_the_memory_of_an_older_question_does_not_blink(hands: Hands) -> None:
    """여러 날의 본 조회가 본 번호 없는 체결. 첫날의 주문이 끝나 뒤의 날만 따로 물어도,
    그 답을 기다리는 동안 풀리지 않는다."""
    at = await revised(hands)
    await place(at, "limit", symbol="000100")
    older = at.order_id
    hands.clock.advance(DAY)
    row = await _held(at, hands)
    nameless = {**row, "odno": "", "tot_ccld_qty": "1", "tot_ccld_amt": "995"}
    placed = type(at.exchange.orders[row["odno"]])
    at.exchange.orders["없음"] = placed(nameless, 0.0, False)
    assert await polled(at) == "IncompleteListError"
    await at.cancel(older)
    at.exchange.close()
    hands.clock.advance(DAY)
    await polled(at)
    hands.clock.advance(2 * DAY)
    engine = at.desk.engine
    engine.clear_rules()
    engine.add_strategy_rule("s1", PositionSizeRule("r", {"max_position_percent": 1.0}))
    real, during = at.desk.broker.get_order_history, []

    async def asking(**given: Any) -> Any:
        during.append((given["from_date"], await judged(at.desk, SYMBOL_APART)))
        return await real(**given)

    at.desk.broker.get_order_history = asking
    await polled(at)
    assert during == [(row["ord_dt"], UNOWNED)]
    del at.exchange.orders["없음"]
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_market_fill_whose_amount_did_not_grow_stops_the_buy(
    hands: Hands,
) -> None:
    """수량만 늘고 금액이 그대로인 시장가의 관측(#3989)도 보류라 같은 상세로 막는다."""
    at = await revised(hands)
    row = await place(at, "market")
    at.exchange.fill(2.0, PRICE)
    await polled(at)
    _loss_only(at.desk)
    assert await judged(at.desk, SYMBOL_APART) == ""
    row["tot_ccld_qty"] = "4"
    await polled(at)
    assert at.desk.tracker.held_fills(ACCOUNT) != []
    assert await judged(at.desk, SYMBOL_APART) == HELD
    row["tot_ccld_amt"] = "3980"
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == ""


# ── 매도, 취소, 정정, 정지 (T3) ──

ACTS = ("sell", "cancel", "modify", "stop", "suspend", "halt")


async def _acted(hands: Hands, state: str, act: str, *, gated: bool) -> list[Any]:
    """그 상태에서 손을 댄 뒤 증권사로 나간 요청의 차례."""
    at = await revised(hands)
    await at.desk.hold()
    await ARRANGED[state](at, hands)
    desk = at.desk
    _all_rules(desk)
    kept = at.order_id
    (at.order_id,) = await desk.give(
        replace(signal("limit", quantity=1.0), symbol=ELSEWHERE)
    )
    if not gated:
        desk.engine._missing_fill = lambda *_: None  # type: ignore[method-assign]
    at.exchange.sent.clear()
    if act == "sell":
        await desk.give(signal("market", side="sell", quantity=1.0))
        await desk.give(signal("limit", side="sell", quantity=1.0))
    elif act == "cancel":
        await at.cancel(kept)
    elif act == "modify":
        await at.modify(order_id=kept)
    elif act == "stop":
        await desk.stop()
    elif act == "suspend":
        await desk.suspend()
    else:
        await _halt(at)
    return list(at.exchange.sent)


@pytest.mark.parametrize(("state", "act"), list(product(STATES, ACTS)))
async def test_the_gate_does_not_touch_what_is_not_a_buy(
    tmp_path: Any, hands: Hands, state: str, act: str
) -> None:
    """관문이 있든 없든 나간 요청과 차례가 같다. 다만 재는 매수 하나는 앞에서 뺀다."""
    sent = []
    for gated in (True, False):
        own = Hands(tmp_path / f"{gated}.db")
        own.clock = hands.clock
        try:
            sent.append(await _acted(own, state, act, gated=gated))
        finally:
            for desk in own.opened:
                if desk.db._writer is not None:
                    await within(desk.shut())
    assert sent[0] == sent[1]
    assert sent[0] or act != "sell"


@pytest.mark.parametrize("kind", ["limit", "market", "stop_limit"])
@pytest.mark.parametrize("state", STATES)
async def test_a_stopped_buy_leaves_no_submission(
    hands: Hands, state: str, kind: str
) -> None:
    """거부한 매수는 제출의 기록과 증권사의 요청과 예약을 남기지 않고 보낼 준비도 타지
    않는다(#2998, #3963). 매도와, 규칙을 끈 뒤의 같은 매수는 준비를 타고 나간다."""
    at = await revised(hands)
    await at.desk.hold()
    await ARRANGED[state](at, hands)
    desk = at.desk
    stop = {"stop_price": 990.0} if kind == "stop_limit" else {}
    buy = replace(signal(kind, quantity=1.0, **stop), symbol=ELSEWHERE)

    async def left() -> tuple[Any, dict[str, float], int]:
        rows = await desk.db.fetch_all("SELECT * FROM order_submissions")
        return rows, desk.reserved(), len(at.exchange.placed)

    before = await left()
    prepared = AsyncMock(wraps=desk.broker.prepare_order)
    desk.broker.prepare_order = prepared
    _loss_only(desk)
    await desk.give(buy)
    assert desk.seen[OrderRejectedEvent][-1].reason == state
    assert await left() == before
    assert prepared.await_count == 0
    await desk.give(signal("limit", side="sell", quantity=1.0))
    assert len(at.exchange.placed) == before[2] + 1
    desk.engine.clear_rules()
    await desk.give(buy)
    assert len(at.exchange.placed) == before[2] + 2
    assert prepared.await_count == 2


# ── 사이의 바뀜 (T4) ──

INPUTS = {
    "계좌": ("accounts", "get"),
    "예산과 앞날": ("treasury", "get_prev_day_snapshot"),
    "시세": ("engine", "_market_price_resolver"),
    "포지션": ("trades", "get_positions"),
    "실현 손익": ("trades", "get_realized_pnl"),
    "체결의 수": ("trades", "count_filled_orders"),
}


@pytest.mark.parametrize("begins", [True, False])
@pytest.mark.parametrize("where", INPUTS)
async def test_a_state_that_turns_while_the_inputs_are_read_stops_the_buy(
    hands: Hands, where: str, begins: bool
) -> None:
    """기다림마다 상태를 걸거나 푼다. 어느 쪽에든 보였으면 거부한다."""
    at = await revised(hands)
    market: dict[str, Any] = {"order_type": "market", "price": None}
    await place(at, "limit")
    record = await at.record()
    unfit = UnfitFill(record.broker_order_id, record.submitted_date, "까닭", False)
    tracker = at.desk.tracker
    _all_rules(at.desk)
    service, name = INPUTS[where]
    owner = getattr(at.desk, service)
    real, turned = getattr(owner, name), []

    async def turning(*args: Any, **kwargs: Any) -> Any:
        answer = await real(*args, **kwargs)
        if where != "계좌" or tracker_seen:
            turned.append(where)
            if begins:
                tracker.hold_fill(record, unfit)
            else:
                tracker.release_fill(record.order_id, unfit.key)
        tracker_seen.append(1)
        return answer

    tracker_seen: list[int] = [] if where == "계좌" else [1]
    if not begins:
        tracker.hold_fill(record, unfit)
    setattr(owner, name, turning)
    assert await judged(at.desk, SYMBOL_APART, **market) == HELD
    assert turned
    setattr(owner, name, real)
    assert await judged(at.desk, SYMBOL_APART, **market) == (HELD if begins else "")


async def test_a_state_after_the_judgment_does_not_take_the_buy_back(
    hands: Hands,
) -> None:
    at = await revised(hands)
    await place(at, "limit")
    record = await at.record()
    unfit = UnfitFill(record.broker_order_id, record.submitted_date, "까닭", False)
    _loss_only(at.desk)
    at.desk.bus.subscribe(
        OrderValidatedEvent,
        lambda _: at.desk.tracker.hold_fill(record, unfit),
        priority=1000,
    )
    before = len(at.exchange.placed)
    for sent in (1, 1):
        await at.desk.give(replace(signal("limit", quantity=1.0), symbol=ELSEWHERE))
        assert len(at.exchange.placed) == before + sent


# ── 차례 (T9) ──


async def test_the_first_of_the_reasons_is_told(hands: Hands) -> None:
    """상태의 겹침(못 본 날은 두 가지로 서고, 읽은 폴이 없으면 기한도 없다)과, 있던
    거부의 겹침 열여섯의 곱."""
    at = await revised(hands)
    await at.desk.hold()
    await place(at, "limit", symbol=ELSEWHERE)
    desk = at.desk
    engine: Any = desk.engine
    treasury: Any = desk.treasury
    record = await at.record()
    held = UnfitFill("7", record.submitted_date, "까닭", False)
    unseen = UnfitFill("8", record.submitted_date, UNSEEN, False)
    snapshot, price = treasury.get_prev_day_snapshot, engine._market_price_resolver
    engine.clear_rules()
    engine.add_strategy_rule(
        "s1", UnrealizedLossLimitRule("r", {"max_unrealized_loss_percent": 1.0})
    )
    engine.add_account_rule(TradeFrequencyRule("f", {"max_trades_per_hour": 0}))
    [frequency] = engine._account_rules
    quoted = 0

    async def quoting(symbol: str) -> float:
        nonlocal quoted
        quoted += 1
        return float(await price(symbol))

    for flags in product((False, True), repeat=9):
        no_input, no_quote, no_holding, ruled, unread, *states = flags
        if unread and states[3]:
            continue
        broken = AsyncMock(side_effect=RuntimeError("down"))
        treasury.get_prev_day_snapshot = broken if no_input else snapshot
        engine._market_price_resolver = broken if no_quote else quoting
        missing = (None, "no synced price") if no_holding else (1000.0, None)
        treasury.get_synced_price = lambda _, found=missing: found
        treasury.get_last_sync_coverage = lambda: None
        frequency.config["max_trades_per_hour"] = 0 if ruled else 1000
        tracker = desk.tracker
        tracker._held.clear()
        tracker._nameless.clear()
        for on, unfit in zip(states[:2], (held, unseen), strict=True):
            if on:
                tracker.hold_fill(record, unfit)
        if states[2]:
            tracker.saw_nameless(ACCOUNT, "20261229", frozenset({SYMBOL}))
        tracker._read_at.clear()
        if unread:
            tracker.asking_history(ACCOUNT, "20261229")
        else:
            began = clock.monotonic() - (LIMIT + 1 if states[3] else 0.0)
            tracker.expiry_done(ACCOUNT, began, LIMIT / 2)
        states[1] = states[1] or unread
        failures = [
            (no_input, "account_not_ready: treasury_unavailable"),
            (no_quote, "market_buy_quote_unavailable: down"),
            (no_holding, f"holding_quote_unavailable: {SYMBOL}: no synced price"),
            *zip(states, STATES, strict=True),
            (ruled, "Trade frequency limit exceeded"),
        ]
        expected = next((reason for on, reason in failures if on), "")
        quoted = 0
        told = await judged(desk, SYMBOL_APART, order_type="market", price=None)
        assert told.startswith(expected) and bool(told) == bool(expected), flags
        assert quoted == (0 if no_input or no_quote else 1), (
            "막혀도 시세를 한 번 묻는다"
        )


# ── 알림 (T6) ──


def _told(desk: Desk) -> list[NotificationEvent]:
    return [n for n in desk.seen[NotificationEvent] if n.title == TITLE]


async def _give(at: Revised, bot_id: str = BOT, symbol: str = ELSEWHERE) -> None:
    """버스에 직접 낸다."""
    await at.desk.bus.publish(
        OrderRequestEvent(
            account_id=ACCOUNT,
            bot_id=bot_id,
            strategy_id="s1" if bot_id == BOT else "s2",
            symbol=symbol,
            side="buy",
            quantity=1.0,
            price=1000.0,
            order_type="limit",
        )
    )


async def test_a_person_is_told_once_per_bot_and_again_after_the_interval(
    hands: Hands,
) -> None:
    at, _ = await _arranged(hands, HELD)
    for symbol in (ELSEWHERE, "000100"):
        await _give(at, symbol=symbol)
    await _give(at, OTHER_BOT)
    first, second = _told(at.desk)
    for bot_id, told in ((BOT, first), (OTHER_BOT, second)):
        assert f"봇 `{bot_id}` · 매수" in told.message
    refused = [e.reason for e in at.desk.seen[OrderRejectedEvent]]
    assert refused == [HELD] * 3, "간격 안의 막힘도 사유는 난다"
    hands.clock.advance(timedelta(hours=6).total_seconds() - 1)
    await _give(at)
    assert len(_told(at.desk)) == 2
    hands.clock.advance(1)
    await _give(at)
    assert len(_told(at.desk)) == 3


async def test_a_notice_that_failed_is_sent_at_the_next_refusal(hands: Hands) -> None:
    at, _ = await _arranged(hands, HELD)
    real, fails = at.desk.bus.publish, [1]

    async def publishing(event: Any) -> None:
        if isinstance(event, NotificationEvent) and event.title == TITLE and fails:
            fails.pop()
            raise RuntimeError("down")
        await real(event)

    at.desk.engine._eventbus = type("Bus", (), {"publish": staticmethod(publishing)})()  # type: ignore[assignment]
    await _give(at)
    assert _told(at.desk) == []
    await _give(at)
    assert len(_told(at.desk)) == 1
    assert [e.reason for e in at.desk.seen[OrderRejectedEvent]] == [HELD] * 2


@pytest.mark.parametrize("state", STATES)
async def test_the_notice_says_how_it_ends(hands: Hands, state: str) -> None:
    at, _ = await _arranged(hands, state)
    await _give(at)
    [told] = _told(at.desk)
    assert (told.level, told.category) == ("warning", "trade")
    command = f"`ante bot remove {BOT} --yes`"
    assert (command in told.message) is (state == HELD)
    assert ("풀립니다" in told.message) and f"계좌 `{ACCOUNT}`" in told.message
    assert (at.order_id in told.message) is (state in (HELD, UNLOOKED))
    assert ("ante bot remove <bot_id> --yes" in told.message) is (state == UNOWNED)
    assert ("그 날을 묻는 동안은 막힙니다" in told.message) is (state == UNOWNED)
    assert ("기한 안에" in told.message) is (state == OVERDUE)


async def test_the_notice_of_an_unread_boot_names_no_order(hands: Hands) -> None:
    """다시 띄운 뒤 끊긴 이력만 받았고 남은 것이 열린 주문이면 어느 주문인지 모른다."""
    at = await revised(hands)
    await place(at, "limit")
    at.desk = await hands.reboot(start=True)
    _loss_only(at.desk)
    at.desk.broker.get_order_history = AsyncMock(
        side_effect=IncompleteListError("cut", query="q", received=[])
    )
    await polled(at)
    await _give(at)
    assert at.desk.seen[OrderRejectedEvent][-1].reason == UNLOOKED
    [told] = _told(at.desk)
    assert "끝까지 읽지 못했습니다" in told.message
    assert "주문 `" not in told.message and "ante bot" not in told.message


# ── 대가와 한계 ──


async def test_a_hold_reaches_the_bots_the_rule_reaches(hands: Hands) -> None:
    """계좌의 합을 읽는 규칙은 모든 봇을, 전략에 건 빈도도 다른 봇의 보류로 막는다."""
    at, _ = await _arranged(hands, HELD)
    engine = at.desk.engine
    wide: list[tuple[Any, dict[str, Any]]] = [
        (DailyLossLimitRule, {}),
        (TotalExposureLimitRule, {"max_exposure_percent": 1.0}),
        (TradeFrequencyRule, {}),
    ]
    narrow = [(PositionSizeRule, {}), (UnrealizedLossLimitRule, {})]
    for (kind, given), add in product(wide + narrow, ("account", "strategy")):
        engine.clear_rules()
        if add == "account":
            engine.add_account_rule(kind("r", given))
        else:
            engine.add_strategy_rule("s2", kind("r", given))
        told = await judged(at.desk, BOT_APART)
        assert told == (HELD if (kind, given) in wide else ""), (kind, add)


async def test_a_buy_outside_the_range_leaves_during_a_hold(hands: Hands) -> None:
    """보류가 있어도 규칙이 읽지 않는 몫의 매수는 나간다(18의 5.4절, 06의 범위의 표)."""
    at, _ = await _arranged(hands, HELD)
    engine = at.desk.engine
    for kind, same_bot in ((PositionSizeRule, ""), (UnrealizedLossLimitRule, HELD)):
        engine.clear_rules()
        for strategy_id in ("s1", "s2"):
            engine.add_strategy_rule(strategy_id, kind("r", {}))
        assert await judged(at.desk, SYMBOL_APART) == same_bot
        assert await judged(at.desk, BOT_APART) == ""


@pytest.mark.parametrize("cut", [False, True])
async def test_a_history_that_fails_after_a_whole_one_stops_the_buy_past_the_deadline(
    hands: Hands, cut: bool
) -> None:
    """한계와 대가. 읽은 폴의 뒤 이력의 실패나 끊김이 이어지면 기한부터만 막는다."""
    at = await revised(hands)
    await at.desk.hold()
    await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    at.desk.broker.get_order_history = AsyncMock(
        side_effect=IncompleteListError("cut", query="q", received=[])
        if cut
        else ConnectionRefusedError("down")
    )
    for _ in range(3):
        assert await polled(at) != ""
        hands.clock.advance(60)
    _loss_only(at.desk)
    assert await judged(at.desk, SYMBOL_APART) == ""
    hands.clock.advance(LIMIT + 1 - 3 * 60)
    assert await polled(at) != ""
    assert await judged(at.desk, SYMBOL_APART) == OVERDUE


async def test_an_unread_history_of_open_orders_lasts_until_the_backfill(
    hands: Hands,
) -> None:
    """대가. 열린 주문만 있어도 이력을 다 읽고 메우기까지 끝나야 풀린다."""
    at = await revised(hands)
    await place(at, "limit")
    at.desk = await hands.reboot(start=True)
    _loss_only(at.desk)
    broker = at.desk.broker
    real = broker.get_order_history
    broker.is_paper = True
    broker.get_positions = AsyncMock(side_effect=RuntimeError("down"))
    broker.get_order_history = AsyncMock(
        side_effect=IncompleteListError("cut", query="q", received=[])
    )
    assert await polled(at) == "IncompleteListError"
    assert await judged(at.desk, SYMBOL_APART) == UNLOOKED
    broker.get_order_history = real
    assert await polled(at) == "RuntimeError"
    assert await judged(at.desk, SYMBOL_APART) == UNLOOKED
    broker.get_positions = AsyncMock(return_value=[])
    assert await polled(at) == ""
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_an_unseen_day_of_an_ended_order_lasts_while_the_backfill_fails(
    hands: Hands,
) -> None:
    """대가. 끝난 주문의 것은 이력을 다 읽어도 메우기의 보유 조회까지 끝나야 풀린다."""
    at, _ = await _arranged(hands, UNLOOKED)
    at.desk.engine.clear_rules()
    await place(at, "limit")
    _loss_only(at.desk)
    at.desk.broker.is_paper = True
    at.desk.broker.get_positions = AsyncMock(side_effect=RuntimeError("down"))
    assert await polled(at) == "RuntimeError"
    assert await judged(at.desk, SYMBOL_APART) == UNLOOKED
    at.desk.broker.get_positions = AsyncMock(return_value=[])
    assert await polled(at) == ""
    assert await judged(at.desk, SYMBOL_APART) == ""


@pytest.mark.parametrize("state", STATES)
async def test_a_bot_without_a_limit_is_not_stopped(hands: Hands, state: str) -> None:
    at, _ = await _arranged(hands, state)
    at.desk.engine.clear_rules()
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_disabled_rule_does_not_stop_the_buy(hands: Hands) -> None:
    at, _ = await _arranged(hands, HELD)
    at.desk.engine.clear_rules()
    at.desk.engine.add_account_rule(DailyLossLimitRule("r", {"enabled": False}))
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_boot_that_was_cut_stops_until_the_first_whole_poll(
    hands: Hands,
) -> None:
    at, _ = await _arranged(hands, UNLOOKED)
    real = at.desk.broker.get_order_history
    at.desk.broker.get_order_history = AsyncMock(
        side_effect=IncompleteListError("cut", query="q", received=[])
    )
    assert (await within(at.desk.poller.catch_up_once())).list_incomplete
    assert await judged(at.desk, SYMBOL_APART) == UNLOOKED
    at.desk.broker.get_order_history = real
    await polled(at)
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_day_never_seen_past_the_watch_is_still_an_unseen_day(
    hands: Hands,
) -> None:
    """감시의 창을 지나 그 날을 따로 묻는 보류가 된 뒤에도 같은 상세다."""
    at, _ = await _arranged(hands, UNLOOKED)
    at.desk.broker.get_order_history = AsyncMock(side_effect=RuntimeError("down"))
    for _ in range(3):
        await polled(at)
        hands.clock.advance(DAY)
    await polled(at)
    [held] = at.desk.tracker.held_fills(ACCOUNT)
    assert held.unfit.reason == UNSEEN
    await _give(at)
    assert at.desk.seen[OrderRejectedEvent][-1].reason == UNLOOKED
    assert f"`ante bot remove {BOT} --yes`" in _told(at.desk)[0].message


async def test_a_held_row_gone_before_a_reboot_stops_nothing(hands: Hands) -> None:
    """한계. 다시 띄운 뒤의 온전한 이력에 그 행이 없으면 빠진 것을 모른다."""
    at, row = await _arranged(hands, HELD)
    del at.exchange.orders[row["odno"]]
    at.desk = await hands.reboot(start=True)
    await polled(at)
    _loss_only(at.desk)
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_part_the_backfill_skips_stops_nothing(hands: Hands) -> None:
    """한계. 모의투자의 잔고가 우리 장부보다 많지만 주문의 전량이 아니다."""
    at = await revised(hands)
    await place(at, "limit")
    at.desk.broker.is_paper = True
    at.desk.broker.get_positions = AsyncMock(
        return_value=[{"symbol": SYMBOL, "quantity": 4.0, "avg_price": PRICE}]
    )
    assert await polled(at) == ""
    _loss_only(at.desk)
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_fill_the_history_does_not_show_yet_stops_nothing(
    hands: Hands,
) -> None:
    """한계. 읽은 폴이 그때까지의 체결을 모두 보았다는 뜻은 아니다."""
    at = await revised(hands)
    row = await place(at, "limit")
    at.exchange.fill(4.0, PRICE)
    row.update(tot_ccld_qty="0", tot_ccld_amt="0")
    assert await polled(at) == ""
    _loss_only(at.desk)
    assert await judged(at.desk, SYMBOL_APART) == ""


# ── 없는 곳 (T7) ──


async def test_another_account_is_not_stopped(hands: Hands) -> None:
    at, _ = await _arranged(hands, HELD)
    at.desk.tracker.saw_nameless(ACCOUNT, "20261229", frozenset({""}))
    assert at.desk.tracker.doubts(ACCOUNT) != []
    assert at.desk.tracker.doubts("other") == []


async def test_a_sell_is_not_looked_at(hands: Hands) -> None:
    """매도는 까닭을 묻지도 않는다. 물음이 실패해도 매도는 나간다."""
    at, _ = await _arranged(hands, HELD)

    def broken(_: str) -> Any:
        raise RuntimeError("down")

    at.desk.tracker.doubts = broken  # type: ignore[method-assign]
    assert await judged(at.desk, SELL) == ""
    assert "preflight error" in await judged(at.desk, SYMBOL_APART)
