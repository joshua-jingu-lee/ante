"""대사가 미룬 종목의 표지를 세우고 남기고 내리는 때 (#4000 PR 3b의 W2).

스펙 trade/03-07 「대사가 미룬 종목의 표지」의 두 표의 줄마다 하나다. 장부, 추적, 폴,
대사, DB가 실제이고 봇의 목록과 증권사의 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.unfit_fills import FillScope, missing_fill, missing_notice
from ante.core.fill_report import UnfitFill
from ante.eventbus.events import (
    NotificationEvent,
    OrderRequestEvent,
    PositionMismatchEvent,
)
from ante.rule.strategy_rules import PositionSizeRule
from ante.trade.order_tracker import FillDoubt
from ante.trade.reconciler import (
    REASON_EXTERNAL_BUY,
    REASON_SELL_UNCONFIRMED,
    REASON_UNATTRIBUTED_HOLDING,
)
from tests.unit._async_test_utils import until
from tests.unit._fill_verdicts import SAME, judged
from tests.unit._received_rows_table import HELD, NEW, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import BOT, SYMBOL, Hands, hands
from tests.unit._unanswered_readers import NAMELESS, SENDING, _written
from tests.unit._unfinished_rig import ACCOUNT, HOLDINGS, NO_KEYS
from tests.unit.ipc.test_broker_commands import _Harness

__all__ = ["hands"]

PENDING = "fills_unsettled: reconcile_pending"
DAY_ = "20261229"
LOST, HELD_FILL = "모르는 주문", "보류"
UNSEEN, UNREAD = "기동 뒤 못 읽음", "마지막 이력"


@pytest.fixture
async def ready(hands: Hands) -> AsyncIterator[Bench]:
    """한도를 넉넉히 켠 봇. 장부는 열 주이고 증권사가 세 주 많다."""
    made = await bench(hands)
    made.exchange.positions = {SYMBOL: HELD + 3}
    engine = made.desk.engine
    engine._allow_unrecovered_buy_overlap_default = True
    made.desk.treasury.get_synced_price = lambda _: (1000.0, None)
    engine.add_account_rule(PositionSizeRule("r", {"max_position_amount": 1e9}))
    yield made


def marks(ready: Bench) -> list[tuple[str, str, str]]:
    return [(m.bot_id, m.symbol, m.reason) for m in ready.desk.tracker.rests(ACCOUNT)]


def doubt(ready: Bench) -> None:
    """그 종목의 주문번호 없는 체결."""
    ready.desk.tracker.saw_nameless(ACCOUNT, DAY_, frozenset({SYMBOL}))


def clear(ready: Bench) -> None:
    ready.desk.tracker.drop_nameless(ACCOUNT, DAY_)


async def rested(ready: Bench) -> Any:
    """까닭으로 쉬어 표지가 서고, 까닭은 끝났다."""
    doubt(ready)
    await ready.reconcile()
    clear(ready)
    [mark] = ready.desk.tracker.rests(ACCOUNT)
    assert await judged(ready.desk, SAME) == PENDING
    return mark


MARK = (BOT, SYMBOL, FillDoubt.NAMELESS.value)


async def test_what_no_round_has_compared_is_not_known(ready: Bench) -> None:
    """받아들이는 대가: 대사가 견주기 앞의 외부의 매매는 까닭이 있든 없든 판정에 없다.
    앞의 매수는 장부로 판정한다."""
    engine = ready.desk.engine
    engine.clear_rules()
    limit = (HELD + 2) * 1000.0
    engine.add_account_rule(PositionSizeRule("r", {"max_position_amount": limit}))
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")
    await ready.reconcile()
    assert "exceed" in await judged(ready.desk, SAME)


async def test_a_mark_of_another_account_does_nothing_here(ready: Bench) -> None:
    tracker = ready.desk.tracker
    tracker.rest("another", BOT, SYMBOL, "까닭")
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")
    assert not tracker.only_rested(ACCOUNT)
    await ready.reconcile()
    assert [m.symbol for m in tracker.rests("another")] == [SYMBOL]


# ── 세운다 ──


async def test_a_rest_carries_the_reason_and_the_order(ready: Bench) -> None:
    """표지는 그 대사가 맞추던 봇, 사유, 메모리에서 아는 까닭의 주문을 든다."""
    tracker = ready.desk.tracker
    odno = await ready.order("sell", "failed")
    [record] = [await tracker.get(odno)]
    assert record is not None
    tracker.hold_fill(record, UnfitFill("1", record.submitted_date, "까닭", False))
    await ready.reconcile()
    [mark] = tracker.rests(ACCOUNT)
    assert (mark.bot_id, mark.symbol) == (BOT, SYMBOL)
    assert (mark.reason, mark.order_ids) == (FillDoubt.HELD, {odno})


async def test_the_exception_for_the_shrinking_rests(ready: Bench) -> None:
    await ready.order("sell", "failed")
    tracker = ready.desk.tracker
    tracker._history_whole.clear()
    ready.exchange.positions = {SYMBOL: 3.0}
    await ready.reconcile(NO_KEYS)
    assert marks(ready) == [(BOT, SYMBOL, REASON_SELL_UNCONFIRMED)]


async def test_an_outside_buy_put_off_by_the_first_round_rests(ready: Bench) -> None:
    await ready.reconcile(skip_external_buy=True)
    assert marks(ready) == [(BOT, SYMBOL, REASON_EXTERNAL_BUY)]
    await ready.reconcile()
    assert (marks(ready), (await ready.book())[0]) == ([], HELD + 3)


async def test_a_question_that_fails_rests_that_symbol_and_goes_on(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """까닭을 읽지 못한 종목만 쉬고 다음 종목으로 간다."""
    tracker: Any = ready.desk.tracker
    await ready.put(5.0, NEW)
    ready.exchange.positions = {SYMBOL: HELD + 3, NEW: 6.0}
    tracker.asking_history(ACCOUNT, DAY_)
    real = tracker._may_fill

    async def broken(account_id: str, symbol: str) -> Any:
        if symbol == SYMBOL:
            raise RuntimeError("fake")
        return await real(account_id, symbol)

    monkeypatch.setattr(tracker, "_may_fill", broken)
    await ready.reconcile()
    assert marks(ready) == [(BOT, SYMBOL, FillDoubt.UNREAD.value)]
    assert (await ready.book(NEW))[0] == 6.0


async def test_an_ordinary_correction_never_sets_a_mark(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """까닭이 없는 외부의 매매를 바로 고치는 회에는 표지가 서지 않는다."""
    set_: list[Any] = []
    monkeypatch.setattr(ready.desk.tracker, "rest", lambda *a: set_.append(a))
    for actual in (HELD + 3, HELD - 3, 1.0):
        ready.exchange.positions = {SYMBOL: actual}
        for shape in (WHOLE, NO_KEYS):
            await ready.reconcile(shape)
            assert (await ready.book())[0] == actual
    assert set_ == []


# ── 새로 세우지 않고, 있으면 남긴다 ──


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_difference_an_open_order_explains_keeps_the_mark(
    ready: Bench, side: str
) -> None:
    """받아들이는 대가: 표지가 있으면 그 주문이 끝난 뒤의 대사까지 막히고, 없으면
    그 대사까지 판정대로다."""
    ready.exchange.positions = {SYMBOL: HELD + (3 if side == "buy" else -3)}
    odno = await ready.order(side)
    await ready.reconcile()
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")
    await ready.desk.tracker.mark_terminal(odno, "cancelled")
    await rested(ready)
    again = await ready.order(side)
    for shape in (WHOLE, NO_KEYS, WHOLE):
        await ready.reconcile(shape)
        assert marks(ready) == [MARK]
        assert await judged(ready.desk, SAME) == PENDING
    await ready.desk.tracker.mark_terminal(again, "cancelled")
    await ready.reconcile()
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")


@pytest.mark.parametrize(
    ("how", "why"),
    [("멈춘 봇", False), ("--fix 없는 대사", False), ("--fix 없는 대사", True)],
)
async def test_a_round_that_only_looks_neither_sets_nor_clears(
    ready: Bench, how: str, why: bool
) -> None:
    """받아들이는 대가: 멈춘 봇의 까닭 없는 차이에는 세우지 않는다. 보기만 하는 명령은
    까닭이 있어도 세우지 않는다."""

    async def look() -> None:
        if how == "멈춘 봇":
            ready.bots = "stopped"
            await ready.reconcile()
            ready.bots = "running"
        else:
            answer = await manual(ready, fix=False)
            assert answer["result"]["corrections"] == 0

    if why:
        doubt(ready)
    await look()
    assert marks(ready) == []
    assert (await judged(ready.desk, SAME) == "") is not why
    mark = await rested(ready)
    if why:
        doubt(ready)
    await look()
    assert ready.desk.tracker.rests(ACCOUNT) == [mark]
    clear(ready)
    ready.exchange.positions = {SYMBOL: HELD}
    await look()
    assert marks(ready) == []


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
async def test_a_stopped_bot_rests_for_a_reason_as_a_running_one_does(
    ready: Bench, shape: str
) -> None:
    """멈춘 봇의 까닭으로 쉰 종목에도 선다. 장부는 고치지 않고, 까닭이 끝나도 봇이
    도는 대사까지 남는다(#3945)."""
    ready.bots = "stopped"
    doubt(ready)
    await ready.reconcile(shape)
    clear(ready)
    await ready.reconcile(shape)
    assert marks(ready) == [MARK]
    assert await judged(ready.desk, SAME) == PENDING
    assert (await ready.book())[0] == HELD
    ready.bots = "running"
    await ready.reconcile(shape)
    assert (marks(ready), (await ready.book())[0]) == ([], HELD + 3)


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
async def test_a_stopped_bot_keeps_its_mark_while_the_reason_stands(
    ready: Bench, shape: str
) -> None:
    """까닭이 선 채 수량이 같으면 멈춘 봇에서도 새로 세우지 않고, 선 것은 남긴다. 까닭이
    끝난 뒤의 같음은 봇이 멈춰 있어도 내린다."""
    ready.bots = "stopped"
    doubt(ready)
    ready.exchange.positions = {SYMBOL: HELD}
    await ready.reconcile(shape)
    assert marks(ready) == []
    ready.exchange.positions = {SYMBOL: HELD + 3}
    await ready.reconcile(shape)
    [mark] = ready.desk.tracker.rests(ACCOUNT)
    ready.exchange.positions = {SYMBOL: HELD}
    await ready.reconcile(shape)
    assert ready.desk.tracker.rests(ACCOUNT) == [mark]
    clear(ready)
    assert await judged(ready.desk, SAME) == PENDING
    await ready.reconcile(shape)
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")


async def test_a_stopped_bot_rests_for_the_shrinking_too(ready: Bench) -> None:
    """줄이는 보정의 예외로 쉰 종목도 같다. 체결을 다 확인하지 못한 것이다."""
    await ready.order("sell", "failed")
    ready.desk.tracker._history_whole.clear()
    ready.exchange.positions = {SYMBOL: 3.0}
    ready.bots = "stopped"
    await ready.reconcile(NO_KEYS)
    assert marks(ready) == [(BOT, SYMBOL, REASON_SELL_UNCONFIRMED)]


async def test_an_outside_buy_of_a_stopped_bot_is_not_put_off(ready: Bench) -> None:
    """기동의 첫 대사가 미루는 외부 매수는 까닭이 아니다. 멈춘 봇에는 서지 않는다."""
    ready.bots = "stopped"
    await ready.reconcile(skip_external_buy=True)
    assert marks(ready) == []


# ── 내린다 ──


@pytest.mark.parametrize("shape", [WHOLE, NO_KEYS])
@pytest.mark.parametrize(
    ("actual", "bots", "told"),
    [
        (HELD, "running", 0),
        (HELD + 3, "running", 1),
        (HELD - 3, "running", 1),
        (HELD + 3, "two", 1),
        (HELD, "two", 0),
    ],
)
async def test_a_judged_symbol_loses_its_mark(
    ready: Bench, actual: float, bots: str, told: int, shape: str
) -> None:
    """같음, 고침, 봇이 둘 이상이라 알리기만 함. 내린 회에 critical 알림이 난다(같으면
    없다). 봇이 둘 이상이면 끊긴 보유의 회에는 남는다."""
    await rested(ready)
    ready.exchange.positions = {SYMBOL: actual}
    ready.bots = bots
    events = await ready.reconcile(shape)
    critical = [e for e in events if getattr(e, "level", "") == "critical"]
    assert len(critical) == told
    kept = bots == "two" and shape == NO_KEYS
    assert marks(ready) == [MARK] * kept
    assert await judged(ready.desk, SAME) == (PENDING if kept else "")
    if bots == "two":
        assert (await ready.book())[0] == HELD
        ready.bots = "running"
        await ready.reconcile()
        assert (await ready.book())[0] == actual


@pytest.mark.parametrize("bots", ["running", "stopped"])
@pytest.mark.parametrize("why", [False, True])
async def test_a_holding_left_to_nobody_loses_its_mark(
    ready: Bench, bots: str, why: bool
) -> None:
    """받아들이는 대가: 쉬는 사이에 장부가 0이 되면 까닭이 서 있어도(``why``) 미귀속
    보유로 정하고, 표지는 내려가고 장부는 다른 채다."""
    await rested(ready)
    await ready.put(0.0)
    ready.bots = bots
    if why:
        doubt(ready)
    events = await ready.reconcile()
    assert REASON_UNATTRIBUTED_HOLDING in str(events)
    assert "critical" in [getattr(e, "level", "") for e in events]
    assert marks(ready) == []


async def test_a_symbol_on_neither_side_loses_its_mark(ready: Bench) -> None:
    await rested(ready)
    await ready.put(0.0)
    ready.exchange.positions = {NEW: 1.0}
    await ready.reconcile(NO_KEYS)
    assert marks(ready) == [MARK]
    await ready.reconcile()
    assert marks(ready) == []


async def test_a_round_of_an_account_with_no_bot_changes_nothing(ready: Bench) -> None:
    """지운 봇의 표지는 새 봇의 첫 대사가 내린다. 그 앞은 계좌를 읽는 규칙만 막는다."""
    await rested(ready)
    listed, ready._listed = ready._listed, lambda: []  # type: ignore[method-assign]
    await ready.reconcile()
    assert marks(ready) == [MARK]
    ready._listed = listed  # type: ignore[method-assign]
    await ready.reconcile()
    assert marks(ready) == []


async def _stands(ready: Bench, why: str) -> Callable[[], Awaitable[None]]:
    """그 까닭을 세우고, 끝내는 함수를 준다."""
    tracker = ready.desk.tracker
    at: Any = SimpleNamespace(desk=ready.desk, order_id="")
    if why == NAMELESS:
        doubt(ready)
    elif why in (SENDING, LOST):
        await _written(at, BOT, sent=why == LOST)
    else:
        odno = await ready.order("sell", "failed")
        record = await tracker.get(odno)
        assert record is not None
        if why == HELD_FILL:
            unfit = UnfitFill("1", record.submitted_date, "까닭", False)
            tracker.hold_fill(record, unfit)
        else:
            tracker.asking_history(ACCOUNT, record.submitted_date)
        if why == UNSEEN:
            tracker._history_seen.clear()

    async def end() -> None:
        clear(ready)
        if why == SENDING:
            await tracker.submissions.close(at.order_id, alive=False, number=None)
        elif why == LOST:
            await tracker.submissions.end([at.order_id], "2026-12-29T01:00:00")
        elif why == HELD_FILL:
            tracker.release_fill(odno, "1")
        elif why != NAMELESS:
            tracker.history_applied(ACCOUNT)

    return end


@pytest.mark.parametrize("path", ["주기", "받은 행", "수동"])
@pytest.mark.parametrize("filled", [False, True])
@pytest.mark.parametrize("why", [NAMELESS, HELD_FILL, UNSEEN, UNREAD, LOST, SENDING])
async def test_an_equal_quantity_does_not_clear_while_the_reason_stands(
    ready: Bench, why: str, filled: bool, path: str
) -> None:
    """까닭이 선 채 외부의 매매나 까닭의 주문의 체결(``filled``)로 수량이 우연히 같아진
    회는 표지를 내리지 않는다. 까닭이 끝난 뒤의 같음이나 고침이 내린다."""
    end = await _stands(ready, why)
    ready.exchange.positions = {SYMBOL: HELD - 3}
    await _round(ready, path)
    before = ready.desk.tracker.rests(ACCOUNT)
    assert [m.symbol for m in before] == [SYMBOL]
    ready.exchange.positions = {SYMBOL: HELD}
    for _ in range(2):
        await _round(ready, path)
        assert ready.desk.tracker.rests(ACCOUNT) == before
    await end()
    assert await judged(ready.desk, SAME) == PENDING
    if filled:
        odno = await ready.order("sell")
        ready.exchange.fill(3.0, odno=odno)
        ready.exchange.cut = {}
        await ready.poll()
        assert (await ready.book())[0] == HELD - 3
        await ready.desk.tracker.mark_terminal(odno, "cancelled")
        assert await judged(ready.desk, SAME) == PENDING
    await _round(ready, path)
    assert (marks(ready), (await ready.book())[0]) == ([], HELD)
    assert await judged(ready.desk, SAME) == ""


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("when", ["체결의 폴 앞", "한 회의 안"])
async def test_limit_an_equal_quantity_before_the_fill_is_applied_clears(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, when: str, marked: bool
) -> None:
    """받아들이는 대가: 까닭은 끝났으나 그 주문의 체결을 아직 반영하지 못한 때의 같음은
    표지를 내린다. 그 체결을 반영한 뒤 다음 대사까지 판정대로다. ``marked`` 가 거짓이면
    표지가 없던 때와 견주는 대조이고 매수의 답이 같다. 뒤의 PR이 닫는다."""
    tracker, engine = ready.desk.tracker, ready.desk.engine
    if not marked:
        monkeypatch.setattr(tracker, "rest", lambda *_: None)
    engine.clear_rules()
    limit = (HELD + 0.5) * 1000.0
    engine.add_account_rule(PositionSizeRule("r", {"max_position_amount": limit}))
    end = await _stands(ready, SENDING)
    ready.exchange.positions = {SYMBOL: HELD - 3}
    await ready.reconcile()
    assert bool(marks(ready)) is marked

    async def answered() -> None:
        await end()
        ready.exchange.fill(3.0, odno=await ready.order("sell"))

    ready.exchange.positions = {SYMBOL: HELD}
    if when == "체결의 폴 앞":
        await answered()
        await ready.reconcile()
        assert marks(ready) == []
        await ready.poll()
    else:
        await ready.put(1.0, NEW)

        async def meanwhile(event: PositionMismatchEvent) -> None:
            if event.symbol == NEW:
                await answered()
                await ready.poll()

        ready.desk.bus.subscribe(PositionMismatchEvent, meanwhile)
        await ready.reconcile()
        ready.desk.bus.unsubscribe(PositionMismatchEvent, meanwhile)
    assert (marks(ready), (await ready.book())[0]) == ([], HELD - 3)
    assert await judged(ready.desk, SAME) == ""
    await ready.reconcile()
    assert (await ready.book())[0] == HELD
    assert "exceed" in await judged(ready.desk, SAME)


async def test_an_empty_symbol_keeps_its_mark_while_the_reason_stands(
    ready: Bench,
) -> None:
    """장부와 증권사가 모두 0인 것도 같음이다. 까닭이 끝난 뒤의 온전한 대사가 내린다."""
    await rested(ready)
    doubt(ready)
    await ready.put(0.0)
    ready.exchange.positions = {NEW: 0.0}
    await ready.reconcile()
    assert marks(ready) == [MARK]
    clear(ready)
    await ready.reconcile()
    assert marks(ready) == []


# ── 그대로 둔다 ──


async def test_what_was_not_compared_keeps_its_mark(ready: Bench) -> None:
    """끊긴 보유에 없는 종목, 읽지 못한 보유, 예외로 끝난 대사."""
    mark = await rested(ready)
    ready.exchange.hidden = {SYMBOL}
    await ready.reconcile(NO_KEYS)
    ready.exchange.hidden = set()
    broker: Any = ready.desk.broker
    trades: Any = ready.desk.trades

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("fake")

    for owner, name in (
        (broker, "get_account_positions"),
        (trades, "get_positions"),
        (trades, "correct_position"),
    ):
        real = getattr(owner, name)
        setattr(owner, name, broken)
        await ready.reconcile()
        setattr(owner, name, real)
    assert ready.desk.tracker.rests(ACCOUNT) == [mark]
    assert await judged(ready.desk, SAME) == PENDING


async def test_two_spellings_of_a_symbol_have_a_mark_each(ready: Bench) -> None:
    """한 줄이 견줘지지 않은 회에는 둘 다 남고, 온전한 대사가 둘 다 내린다."""
    await ready.put(2.0, "5930")
    doubt(ready)
    await ready.reconcile()
    clear(ready)
    both = {(BOT, SYMBOL, MARK[2]), (BOT, "5930", MARK[2])}
    assert set(marks(ready)) == both
    await ready.reconcile(NO_KEYS)
    assert set(marks(ready)) == both
    await ready.reconcile()
    assert marks(ready) == []


@pytest.mark.parametrize("name", [SYMBOL, "5930", " 5930 ", "", NEW])
async def test_the_reconcile_does_not_read_its_own_mark(
    ready: Bench, name: str
) -> None:
    """읽으면 영영 풀리지 않는다."""
    await rested(ready)
    tracker = ready.desk.tracker
    assert [d.kind for d in tracker.doubts(ACCOUNT)] == [FillDoubt.RESTED]
    assert tracker.known_doubt(ACCOUNT, name) is None
    assert await tracker.fill_doubt(ACCOUNT, name) is None


async def test_an_account_may_rest_whenever_a_symbol_of_it_would(
    ready: Bench,
) -> None:
    """다시 띄운 뒤의 대사를 돌릴지는 대사가 쉬는 까닭보다 좁지 않다. 번호 없는 체결만
    있던 첫 이력의 그 날을 따로 본 뒤에는 까닭의 목록이 비어도 그 종목이 쉰다."""
    tracker = ready.desk.tracker
    assert not tracker.may_rest(ACCOUNT)
    await ready.order("sell", "failed")
    tracker._history_seen.clear()
    tracker.asking_history(ACCOUNT, DAY_)
    assert tracker.may_rest(ACCOUNT)
    doubt(ready)
    tracker.others_applied(ACCOUNT)
    clear(ready)
    assert tracker.doubts(ACCOUNT) == []
    assert await tracker.fill_doubt(ACCOUNT, SYMBOL) is FillDoubt.UNSEEN
    assert tracker.may_rest(ACCOUNT)


# ── 겹친 대사 ──


@pytest.mark.parametrize("first", ["앞의 회", "뒤의 회"])
async def test_a_round_clears_only_the_marks_it_began_with(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """앞의 회가 장부를 읽고 멈춘 사이에 뒤의 회가 표지를 세우거나 다시 세우면, 앞의
    회가 어느 차례로 끝나든 그 표지를 내리지 않는다."""
    await rested(ready)
    trades: Any = ready.desk.trades
    real, reached, go = trades.get_positions, asyncio.Event(), asyncio.Event()
    calls: list[int] = []

    async def held(*a: Any, **k: Any) -> Any:
        found = await real(*a, **k)
        calls.append(1)
        if len(calls) == 1:
            reached.set()
            await go.wait()
        return found

    monkeypatch.setattr(trades, "get_positions", held)
    ready.exchange.positions = {SYMBOL: HELD}
    older = asyncio.ensure_future(ready.scheduler().run_once())
    try:
        await until(reached.is_set, "앞의 회가 장부를 읽음")
        ready.exchange.positions = {SYMBOL: HELD + 3}
        doubt(ready)
        if first == "앞의 회":
            entered, rest = asyncio.Event(), asyncio.Event()

            async def slow(event: Any) -> None:
                entered.set()
                await rest.wait()

            ready.desk.bus.subscribe(PositionMismatchEvent, slow)
            newer = asyncio.ensure_future(ready.scheduler().run_once())
            await until(entered.is_set, "뒤의 회가 쉼")
            go.set()
            await asyncio.wait_for(older, 10)
            assert marks(ready) == [MARK]
            rest.set()
            await asyncio.wait_for(newer, 10)
        else:
            await ready.scheduler().run_once()
            go.set()
            await asyncio.wait_for(older, 10)
    finally:
        go.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({older}, timeout=10)
    assert marks(ready) == [MARK]
    clear(ready)
    assert await judged(ready.desk, SAME) == PENDING


async def _round(ready: Bench, how: str) -> None:
    """주기 대사(보유가 끊기면 받은 행)나 서버의 수동 대사 한 회."""
    ready.exchange.cut = {HOLDINGS: NO_KEYS} if how == "받은 행" else {}
    if how == "수동":
        await manual(ready, fix=True)
        return
    await ready.scheduler().run_once()


@pytest.mark.parametrize("why", [NAMELESS, SENDING, LOST])
@pytest.mark.parametrize("newer", ["주기", "수동"])
@pytest.mark.parametrize("older", ["주기", "수동", "받은 행", "봇이 둘"])
@pytest.mark.parametrize("before", [False, True])
async def test_a_round_that_asked_first_does_not_clear_a_later_mark(
    ready: Bench,
    monkeypatch: pytest.MonkeyPatch,
    older: str,
    newer: str,
    why: str,
    before: bool,
) -> None:
    """앞의 회가 보유의 답을 기다리는 사이에 뒤의 회가 표지를 세우거나(``before`` 면
    다시) 세운다. 앞의 회는 낡은 보유로 같다고 보지만 그 표지를 내리지 않는다."""
    if before:
        await rested(ready)
    broker: Any = ready.desk.broker
    store = ready.desk.tracker.submissions
    real, reached, go = broker.get_account_positions, asyncio.Event(), asyncio.Event()

    async def held() -> Any:
        if reached.is_set():
            return await real()
        try:
            return await real()
        finally:
            reached.set()
            await go.wait()

    monkeypatch.setattr(broker, "get_account_positions", held)
    ready.exchange.positions = {SYMBOL: HELD}
    ready.bots = "two" if older == "봇이 둘" else "running"
    first = asyncio.ensure_future(_round(ready, older))
    try:
        await until(reached.is_set, "앞의 회가 보유를 물음")
        ready.bots = "running"
        ready.exchange.positions = {SYMBOL: HELD + 3}
        at: Any = SimpleNamespace(desk=ready.desk, order_id="")
        if why == NAMELESS:
            doubt(ready)
        else:
            await _written(at, BOT, sent=why == LOST)
        await _round(ready, newer)
        [mark] = ready.desk.tracker.rests(ACCOUNT)
        go.set()
        await asyncio.wait_for(first, 10)
    finally:
        go.set()
        await asyncio.wait({first}, timeout=10)
    clear(ready)
    if why == SENDING:
        await store.close(at.order_id, alive=False, number=None)
    if why == LOST:
        await store.end([at.order_id], "2026-12-29T01:00:00")
    assert ready.desk.tracker.rests(ACCOUNT) == [mark]
    assert await judged(ready.desk, SAME) == PENDING
    await _round(ready, newer)
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")


# ── 알림과 수동 대사 ──


async def manual(ready: Bench, *, fix: bool) -> dict[str, Any]:
    """서버의 ``ante broker reconcile``."""
    harness = _Harness(
        bots=[{"bot_id": BOT, "account_id": ACCOUNT}],
        reconciler=ready.reconciler,  # type: ignore[arg-type]
    )
    harness.account.get_broker = AsyncMock(return_value=ready.desk.broker)
    asked = {"account_id": ACCOUNT, "fix": fix}
    return await harness.send("broker.reconcile", asked)


async def test_the_refusal_tells_the_command_that_ends_it(ready: Bench) -> None:
    """주기 대사를 껐어도 끝이 있다. 거부의 알림이 명령을 적고, 그 명령이 푼다."""
    told: list[NotificationEvent] = []
    doubt(ready)
    await manual(ready, fix=True)
    assert marks(ready) == [MARK]
    clear(ready)
    ready.desk.bus.subscribe(NotificationEvent, told.append)
    for _ in range(3):
        await ready.desk.engine._on_order_request(_buy())
    [notice] = [n for n in told if "매수를 내지 않음" in n.title]
    assert notice.level == "warning"
    assert f"봇 `{BOT}` · 종목 `{SYMBOL}`" in notice.message
    command = f"`ante broker reconcile --account {ACCOUNT} --fix`"
    assert command in notice.message
    answer = await manual(ready, fix=True)
    assert answer["result"]["corrections"] == 1
    assert (marks(ready), await judged(ready.desk, SAME)) == ([], "")


def _buy() -> OrderRequestEvent:
    return OrderRequestEvent(
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        symbol=SYMBOL,
        side="buy",
        quantity=1.0,
        price=1000.0,
        order_type="limit",
    )


async def test_the_notice_of_an_order_is_unchanged(ready: Bench) -> None:
    """까닭이 함께 서 있으면 앞의 까닭의 상세와 글이다."""
    await rested(ready)
    doubt(ready)
    found = missing_fill(
        ready.desk.tracker.doubts(ACCOUNT), FillScope.ACCOUNT, BOT, SYMBOL
    )
    assert found is not None and found.detail == "unowned_fill"
    assert "주문번호가 없는 체결" in missing_notice(_buy(), found).message


async def test_a_mark_does_not_survive_a_restart(ready: Bench, hands: Hands) -> None:
    """받아들이는 대가: 표지는 메모리에 있다. 다시 띄우면 대사가 다시 세울 때까지
    판정대로다. 기동의 차례는 ``test_restart_rests.py`` 가 본다."""
    await rested(ready)
    await ready.desk.shut()
    again = Bench(await hands.boot(start=False), ready.exchange)
    engine = again.desk.engine
    engine._allow_unrecovered_buy_overlap_default = True
    again.desk.treasury.get_synced_price = lambda _: (1000.0, None)
    engine.add_account_rule(PositionSizeRule("r", {"max_position_amount": 1e9}))
    await again.poll()
    assert (marks(again), await judged(again.desk, SAME)) == ([], "")
    again.bots = "stopped"
    doubt(again)
    await again.reconcile()
    assert marks(again) == [MARK]
    clear(again)
    again.bots = "running"
    await again.reconcile()
    assert (marks(again), (await again.book())[0]) == ([], HELD + 3)
