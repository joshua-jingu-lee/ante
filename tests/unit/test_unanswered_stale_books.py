"""대사가 쉬는 동안 고쳐지지 않은 장부가 닿는 곳 (#3945, 스펙 18 4.8절의 대가).

증권사의 보유가 장부보다 적으면 전략과 실현 손익은 잠정 보유를 본다. 많으면 장부다.
증권사는 제가 받은 주문과 외부의 매매의 장부로 보유를 답하고, 가진 것보다 많은 매도를
거부한다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from ante.bot.providers.live import LivePortfolioView
from ante.core import clock
from ante.core.fill_report import UnfitFill
from ante.trade.reconciler import REASON_UNATTRIBUTED_HOLDING
from tests.unit._fill_verdicts import (
    BOT_APART,
    LOSS,
    SAME,
    SIZE,
    UNREALIZED,
    judged,
    use,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, signal, within
from tests.unit._unanswered_readers import _row, _written, opened
from tests.unit._unanswered_rig import World, lose
from tests.unit.test_unanswered_books import book, reconcile


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with opened(tmp_path / "ledger.db", manual) as made:
            made.sent_on = clock.now(None).strftime("%Y%m%d")
            yield made


def _outside(at: World, side: str) -> None:
    """앱에서 사람이 낸 매매."""
    code = "02" if side == "buy" else "01"
    at.exchange.extra.append(
        _row(at, "0000000077", 3.0, ord_qty="3", sll_buy_dvsn_cd=code)
    )


def _held(at: World) -> float:
    """증권사에 실제로 있는 수량."""
    ledger: Any = at.exchange
    return float(ledger.holdings().get(SYMBOL, (0.0, 0.0))[0])


async def _sell_all(at: World) -> bool:
    """전략이 보는 보유를 모두 시장가로 판다. 증권사가 받았으면 참이다."""
    desk, exchange = at.desk, at.exchange
    view = LivePortfolioView(desk.treasury, desk.positions, ACCOUNT, desk.tracker)
    quantity = view.get_positions(BOT)[SYMBOL]["quantity"]
    exchange.holding, before = _held(at), len(exchange.orders)
    await desk.give(signal("market", side="sell", quantity=quantity))
    if len(exchange.orders) == before:
        return False
    exchange.fill(quantity, 950.0)
    return True


async def _doubted(at: World, kind: str) -> None:
    """그 까닭 하나로 대사가 그 종목을 쉬게 한다. 빈 글이면 까닭이 없다."""
    tracker, day = at.desk.tracker, at.sent_on
    number = list(at.exchange.orders)[-1]
    if kind == "UNANSWERED":
        await lose(at, "limit", "buy", None)
    elif kind == "NAMELESS":
        tracker.saw_nameless(ACCOUNT, day, frozenset({SYMBOL}))
    elif kind == "HELD":
        [found] = await tracker.orders_by_number(ACCOUNT, number)
        tracker.hold_fill(found.record, UnfitFill(number, day, "까닭", False))
    elif kind == "UNSEEN":
        [order_id] = await at.desk.give(signal("limit"))
        await tracker.mark_terminal(order_id, "cancelled")
        tracker._history_seen.clear()
        tracker.asking_history(ACCOUNT, day)
    elif kind == "UNREAD":
        [order_id] = await at.desk.give(signal("limit"))
        await tracker.mark_terminal(order_id, "cancelled")
        tracker.asking_history(ACCOUNT, day)
    doubt = await tracker.fill_doubt(ACCOUNT, SYMBOL)
    assert (doubt.name if doubt else "") == kind


@pytest.mark.parametrize(
    "kind", ["", "UNANSWERED", "NAMELESS", "HELD", "UNSEEN", "UNREAD"]
)
@pytest.mark.parametrize("side", ["sell", "buy"])
async def test_a_sell_of_the_whole_book_misses_the_real_holding(
    at: World, side: str, kind: str
) -> None:
    """대사가 쉬어도 실제가 장부보다 적으면 그만큼 모두 팔린다. 많으면 장부의 수량만
    나가 남는다. 쉬지 않으면 실제의 보유를 모두 판다."""
    unknown = kind != ""
    await _doubted(at, kind)
    _outside(at, side)
    await reconcile(at)
    assert (await book(at) == _held(at)) is not unknown
    assert await _sell_all(at)
    assert (_held(at) > 0) is (unknown and side == "buy")


@pytest.mark.parametrize("unknown", [False, True])
async def test_what_is_left_after_the_whole_book_is_sold_is_only_told(
    at: World, unknown: bool
) -> None:
    """모두 팔아 장부가 0이 된 뒤 남은 보유는 까닭이 풀린 뒤의 대사도 고치지 않고
    미귀속 보유로 알리기만 한다. 대사가 쉬지 않았으면 남지 않는다."""
    store = at.desk.tracker.submissions
    if unknown:
        await lose(at, "limit", "buy", None)
    _outside(at, "buy")
    await reconcile(at)
    assert await _sell_all(at)
    await at.poll()
    unanswered = [order.order_id for order in store.unknown(ACCOUNT)]
    await store.end(unanswered, "2026-12-29T01:00:00")
    assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is None
    mismatches: list[Any] = at.seen
    for _ in range(3):
        mismatches.clear()
        at.told.clear()
        await reconcile(at)
        assert await book(at) == 0.0
        assert (_held(at) > 0.0) is unknown
        told = [REASON_UNATTRIBUTED_HOLDING] if unknown else []
        assert [event.reason for event in mismatches] == told
        assert [n.title for n in at.told] == ["포지션 불일치"] * len(told)


@pytest.mark.parametrize(
    ("side", "unknown"),
    [("buy", False), ("buy", True), ("sell", False), ("sell", True)],
)
async def test_a_sell_is_booked_at_the_cost_the_reconcile_saw_if_the_broker_has_less(
    at: World, side: str, unknown: bool
) -> None:
    """그동안 판 것의 실현 손익은 실제가 장부보다 적으면 증권사의 평단으로, 많으면
    고쳐지지 않은 평단으로 적히고, 일일 손실의 판정에 닿는다. 뒤의 대사는 적힌 것을
    고치지 않는다."""
    ledger: Any = at.exchange
    counted = ledger.holdings
    ledger.holdings = lambda: {s: (q, q * 1100.0) for s, (q, _) in counted().items()}
    desk = at.desk
    if unknown:
        await lose(at, "limit", "buy", None)
    _outside(at, side)
    await reconcile(at)
    stale = unknown and side == "buy"
    await desk.give(signal("market", side="sell", quantity=5.0))
    at.exchange.fill(5.0, 950.0)
    await at.poll()
    for order in desk.tracker.submissions.unknown(ACCOUNT):
        await desk.tracker.submissions.end([order.order_id], "2026-12-29T01:00:00")
    await reconcile(at)
    assert await book(at) == _held(at)
    row = await desk.db.fetch_one("SELECT SUM(realized_pnl) AS pnl FROM positions")
    assert row is not None
    lost = -float(row["pnl"])
    assert (lost > 5 * (1100.0 - 950.0) - 1.0) is not stale
    use(desk, LOSS, 500.0)
    desk.engine.set_unrecovered_buy_overlap(BOT, True)
    await desk.db.execute(
        "INSERT INTO treasury_daily_snapshots (account_id, snapshot_date, total_asset)"
        " VALUES (?, '2026-12-28', 10000000)",
        (ACCOUNT,),
    )
    assert bool(await judged(desk, BOT_APART)) is not stale


@pytest.mark.parametrize("kind", ["", "UNREAD"])
async def test_outside_trades_that_cancel_out_leave_the_cost_uncorrected(
    at: World, kind: str
) -> None:
    """쉬는 동안의 외부의 매매가 서로 지워져 수량이 같아지면 대사가 평단을 고치지
    않는다. 미실현 손실의 규칙이 그 평단으로 판정하고, 수량이 다시 달라진 뒤의 대사가
    고친다."""
    desk, ledger = at.desk, cast(Any, at.exchange)
    counted, cost = ledger.holdings, 1000.0
    ledger.holdings = lambda: {s: (q, q * cost) for s, (q, _) in counted().items()}
    desk.engine.set_unrecovered_buy_overlap(BOT, True)

    async def bought() -> str:
        desk.treasury._sync_interval_seconds = 10**9
        await within(desk.treasury._do_sync(desk.broker, desk.positions))
        use(desk, UNREALIZED, 5500.0)
        return await judged(desk, SAME)

    await _doubted(at, kind)
    _outside(at, "buy")
    cost = 1100.0
    await reconcile(at)
    at.exchange.extra.append(
        _row(at, "0000000078", 3.0, ord_qty="3", sll_buy_dvsn_cd="01")
    )
    await reconcile(at)
    desk.tracker.history_applied(ACCOUNT)
    await reconcile(at)
    held = await desk.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
    assert held["quantity"] == _held(at) == 10.0
    assert (held["avg_entry_price"] == cost) is (kind == "")
    assert desk.tracker.rests(ACCOUNT) == []
    assert (await bought() == "") is (kind != "")
    at.exchange.extra.append(_row(at, "0000000079", 1.0, ord_qty="1"))
    await reconcile(at)
    assert "exceed" in await bought()


async def test_a_buy_left_open_after_the_rest_keeps_the_difference(at: World) -> None:
    """보내는 중에 대사와 겹친 매수가 열린 채 남으면, 다음 대사가 그 차이를 그 주문의
    것으로 보고 건너뛴다. 그 주문이 끝난 뒤의 대사가 고친다. 그동안 그 보유를 읽는
    규칙의 매수는 막힌다."""
    desk = at.desk
    desk.engine.set_unrecovered_buy_overlap(BOT, True)

    async def bought(limit: float) -> str:
        await within(desk.treasury._do_sync(desk.broker, desk.positions))
        use(desk, SIZE, limit)
        return await judged(desk, SAME)

    tracker = at.desk.tracker
    await _written(at, BOT, sent=False)
    _outside(at, "buy")
    before = await book(at)
    await reconcile(at)
    await tracker.open(
        order_id=at.order_id,
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id="0000000088",
        symbol=SYMBOL,
        side="buy",
        order_type="limit",
        ordered_qty=10.0,
        submitted_date=at.sent_on,
        submitted_at=clock.now(None).isoformat(),
        order_price=1000.0,
    )
    for _ in range(2):
        await reconcile(at)
        assert await book(at) == before != _held(at)
        for limit in (12000.0, 90000.0):
            assert await bought(limit) == "fills_unsettled: reconcile_pending"
    await tracker.mark_terminal(at.order_id, "cancelled")
    await reconcile(at)
    assert await book(at) == _held(at)
    assert tracker.doubts(ACCOUNT) == []
    assert "exceed" in await bought(12000.0)
    assert await bought(90000.0) == ""
