"""대사가 쉬는 동안의 잠정 보유 (#3945 X1, X2, X3, 스펙 trade/03-07).

표는 고치기 전의 소스에서 뜬 것(``fixtures/provisional_before.json``)과 칸마다 견준다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ante.bot.providers.live import LivePortfolioView
from ante.core import clock
from ante.ipc.registry import _handle_broker_reconcile
from ante.ipc.requests import BrokerReconcileRequest
from ante.main import Services
from ante.trade.models import TradeRecord, TradeStatus
from ante.trade.order_tracker import Provisional, Rested
from ante.trade.reconciler import PositionReconciler
from tests.unit._fill_verdicts import NONE, SAME, SIZE, judged, use
from tests.unit._provisional_table import (
    AFTER,
    BEFORE,
    FILLS,
    FIRST,
    KINDS,
    LOOKS,
    OTHERS,
    PARTS,
    PRICES,
    SALES,
    SELLS,
    SIDES,
    SOLD,
    TURNS,
    Walk,
    bought,
    bought_since,
    key,
    sold,
    sold_unseen,
    table,
    view,
    walked,
)
from tests.unit._received_rows_table import HELD, Bench, bench
from tests.unit._restart_rig import (
    DOUBTED,
    UNSEEN,
    WHYS,
    Restart,
    bot_of,
    down,
    poll,
    restart,
)
from tests.unit._restart_rig import book as booked
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, hands, signal
from tests.unit._unanswered_readers import opened
from tests.unit._unanswered_rig import OTHER, World
from tests.unit.test_rested_marks import manual
from tests.unit.test_unanswered_books import reconcile

__all__ = ["hands"]

FIXTURE = Path(__file__).parents[1] / "fixtures" / "provisional_before.json"
OLD: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_the_table_has_every_cell_and_every_value_of_the_axes() -> None:
    assert list(OLD) == [key(cell) for cell in [*LOOKS, *SALES]]
    axes = (KINDS, SIDES, FILLS, BEFORE, AFTER, OTHERS)
    for n, values in enumerate(axes):
        assert {cell[n] for cell in LOOKS} == set(values)
    sold_axes = (*axes[:4], (0, 3), OTHERS, SELLS, PARTS, PRICES, TURNS)
    for n, values in enumerate(sold_axes):
        assert {cell[n] for cell in SALES} == set(values)


async def test_a_sell_of_all_is_never_refused_anew_and_leaves_only_what_is_named(
    tmp_path: Path,
) -> None:
    """모두 파는 매도: 전에 받아진 것이 거부되는 칸은 없고, 덜 나가는 칸은 대사가 본
    뒤에 산 것이 있거나 까닭이 아닌 주문의 매도가 뒤에 반영된 칸뿐이다."""
    now = await table(tmp_path, LOOKS, walked)
    better = less = 0
    for cell in LOOKS:
        name = key(cell)
        old, new = OLD[name], now[name]
        assert [row[2:] for row in new["때"]] == [row[2:] for row in old["때"]], name
        if not new["쉼"]:
            assert new["때"] == old["때"], name
        for (was, *_), (seen, _, actual, _, book) in zip(
            old["때"], new["때"], strict=True
        ):
            assert was == book, name
            assert seen <= book, name
            assert seen <= actual or was > actual, name
            better += seen <= actual < was
            if was <= actual and seen < was:
                less += 1
                assert bought_since(cell) or sold_unseen(cell), name
        quantity, _, actual, _, book = new["끝"]
        assert quantity == book == actual, name
    assert better > 50
    assert less > 5


async def test_the_realized_loss_is_never_smaller_than_before(tmp_path: Path) -> None:
    """같은 수량을 판 칸에서, 매수의 값이 평단보다 싸든 비싸든 손실이 전보다 적게 적히지
    않는다. 증권사에서 난 것보다 많이 적히는 칸에는 그 뒤의 매수가 있다."""
    now = await table(tmp_path, SALES, sold)
    exact = more = changed = 0
    for cell in SALES:
        name = key(cell)
        old, new = OLD[name], now[name]
        (asked, took), (_, before_took) = new["팔았다"], old["팔았다"]
        assert took or not before_took or not asked, name
        (written, actual), (before, _) = new["손익"][-1], old["손익"][-1]
        if new["팔았다"] == old["팔았다"]:
            assert written <= before + 0.05, name
            changed += written < before - 0.05
        exact += abs(written - actual) < 0.05
        if written < actual - 0.05 and new != old:
            more += 1
            assert bought(cell), name
    assert exact > 50
    assert more > 5
    assert changed > 5


# ── 하나씩 ──


@pytest.fixture
async def walk(tmp_path: Path) -> AsyncIterator[Walk]:
    """장부와 증권사가 서른 주인 봇."""
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with opened(tmp_path / "ledger.db", manual) as at:
            await at.desk.hold(20.0)
            yield Walk(at)


async def rest(walk: Walk, outside: float) -> Any:
    """접수 여부를 모르는 매도로 쉰다."""
    await walk.order("그", "sell", 10.0, True)
    walk.truth.trade(outside, SOLD)
    await reconcile(walk.at)
    [mark] = walk.at.desk.tracker.rests(ACCOUNT)
    return mark


async def test_the_book_and_the_strategy_differ_while_it_rests(walk: Walk) -> None:
    """받아들이는 대가: 전략은 잠정을 보고 `bot positions` 와 규칙과 결재가 읽는 것은
    장부다. 장부에는 쓰지 않는다."""
    mark = await rest(walk, -3.0)
    desk = walk.at.desk
    assert view(walk.at)["quantity"] == mark.held.quantity == 27.0
    [shown] = await desk.trades.get_positions(BOT, account_id=ACCOUNT)
    [cached] = desk.positions.get_positions_sync(BOT, account_id=ACCOUNT)
    assert shown.quantity == cached.quantity == 30.0


async def test_more_at_the_broker_leaves_the_book(walk: Walk) -> None:
    """받아들이는 대가: 증권사의 보유가 더 많으면 표지만 서고 전략은 장부를 본다."""
    walk.truth.trade(3.0, 1100.0)
    mark = await rest(walk, 0.0)
    assert mark.held is None
    assert view(walk.at)["quantity"] == 30.0


async def test_what_is_sold_outside_afterwards_refuses_the_book_too(walk: Walk) -> None:
    """받아들이는 대가: 대사가 본 뒤에 밖에서 판 것은 모른다. 장부의 수량도 거부된다."""
    await rest(walk, -3.0)
    walk.truth.trade(-2.0, SOLD)
    seen = view(walk.at)["quantity"]
    assert walk.truth.quantity < seen < 30.0
    assert not await walk.sell(seen)
    assert not await walk.sell(30.0)


async def test_more_than_the_book_is_booked_whole(walk: Walk) -> None:
    """체결의 수량이 장부보다 커도 손익은 그 전부의 것이다."""
    await rest(walk, -3.0)
    walk.truth.trade(20.0, FIRST)
    assert await walk.sell(40.0)
    written, actual = await walk.lost()
    assert written == actual == 40.0 * (SOLD - FIRST)
    assert (await walk.look())[4] == 0.0


@pytest.mark.parametrize("names", [("그", "다른"), ("다른", "그")])
async def test_a_cheap_buy_does_not_lower_the_cost_of_what_was_sold_before_it(
    walk: Walk, names: tuple[str, str]
) -> None:
    """싼 매수로 낮아진 증권사의 평단을, 그 매수의 앞에 판 것에 쓰지 않는다. 매수가 먼저
    반영되면 장부의 평단이다."""
    walk.own = 900.0
    await walk.order("다른", "buy", 4.0, False)
    await walk.order("그", "sell", 10.0, True)
    walk.fill("그", 10.0)
    walk.fill("다른", 4.0)
    await walk.doubt("HELD", "다른")
    await reconcile(walk.at)
    assert view(walk.at)["avg_entry_price"] < FIRST
    await walk.report(names[0])
    await walk.report(names[1])
    written, actual = await walk.lost()
    assert actual == 10.0 * (SOLD - FIRST)
    booked = FIRST if names[0] == "그" else (30.0 * FIRST + 4.0 * 900.0) / 34.0
    assert written == round(10.0 * (SOLD - booked), 2)


async def test_a_dear_buy_of_the_doubt_raises_the_cost(walk: Walk) -> None:
    """대사가 본 뒤에 비싸게 체결된 까닭이던 매수는 수량은 두고 평단만 올린다."""
    await walk.order("그", "buy", 10.0, True)
    walk.truth.trade(-13.0, SOLD)
    await reconcile(walk.at)
    walk.fill("그", 10.0)
    await walk.report("그")
    seen = view(walk.at)
    assert (seen["quantity"], walk.truth.quantity) == (17.0, 27.0)
    assert seen["avg_entry_price"] == pytest.approx(walk.truth.cost)
    assert await walk.sell(5.0)
    written, actual = await walk.lost()
    assert written == actual


async def test_the_cost_outlives_the_last_share(walk: Walk) -> None:
    """잠정 수량이 0이 되어도, 뒤에 반영되는 매도는 그 평단으로 적는다."""
    mark = await rest(walk, -20.0)
    assert await walk.sell(10.0)
    assert (mark.held.quantity, mark.held.avg_price) == (0.0, FIRST)
    assert view(walk.at) == {}
    walk.at.exchange.orders[walk.numbers["그"]].open = True
    walk.fill("그", 10.0)
    await walk.report("그")
    written, actual = await walk.lost()
    assert written == actual == 20.0 * (SOLD - FIRST)


async def test_a_fill_that_is_rolled_back_moves_nothing(
    walk: Walk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """메모리는 커밋의 뒤에만 옮긴다."""
    mark = await rest(walk, -3.0)
    outbox: Any = walk.at.desk.applier._outbox
    real = outbox.enqueue

    async def broken(**_: Any) -> None:
        assert mark.held.quantity == 27.0
        raise OSError("disk I/O error")

    monkeypatch.setattr(outbox, "enqueue", broken)
    await walk.sell(5.0)
    assert (mark.held.quantity, (await walk.look())[4]) == (27.0, 30.0)
    monkeypatch.setattr(outbox, "enqueue", real)
    await walk.at.poll()
    assert (mark.held.quantity, (await walk.look())[4]) == (22.0, 25.0)


async def test_a_fill_booked_while_the_holdings_are_asked_is_not_judged(
    walk: Walk,
) -> None:
    """보유를 물은 뒤 장부에 든 체결은 그 답에 있는지 모른다. 새로 적지 않는다."""
    desk = walk.at.desk
    broker: Any = desk.broker
    real = broker.get_account_positions

    async def late() -> Any:
        answer = await real()
        await walk.sell(5.0)
        return answer

    broker.get_account_positions = late
    mark = await rest(walk, -3.0)
    assert mark.held is None
    broker.get_account_positions = real
    await reconcile(walk.at)
    [mark] = desk.tracker.rests(ACCOUNT)
    assert (mark.held.quantity, mark.held.ahead) == (22.0, 3.0)
    broker.get_account_positions = late
    await reconcile(walk.at)
    [again] = desk.tracker.rests(ACCOUNT)
    assert again.held.quantity == walk.truth.quantity == 17.0


async def test_an_order_from_before_an_ownerless_doubt_is_counted_once(
    walk: Walk,
) -> None:
    """어느 주문의 체결인지 모르는 까닭이면 표지의 앞에 낸 주문의 체결은 이미 든 것이고,
    뒤에 낸 주문의 체결은 새것이다."""
    await walk.order("그", "sell", 4.0, False)
    walk.fill("그", 4.0)
    walk.truth.trade(-3.0, SOLD)
    await walk.doubt("NAMELESS")
    await reconcile(walk.at)
    assert view(walk.at)["quantity"] == walk.truth.quantity == 23.0
    assert await walk.sell(5.0)
    assert view(walk.at)["quantity"] == walk.truth.quantity == 18.0
    await walk.report("그")
    assert view(walk.at)["quantity"] == walk.truth.quantity == 18.0


@pytest.mark.parametrize("names", [("그", "다른"), ("다른", "그")])
async def test_a_buy_and_a_sell_of_the_doubt_meet_in_either_order(
    walk: Walk, names: tuple[str, str]
) -> None:
    """까닭이던 매수와 매도가 쉬기 앞에 모두 체결됐으면 어느 차례로 반영돼도 실제와
    같다."""
    await walk.order("다른", "buy", 4.0, False)
    await walk.order("그", "sell", 10.0, True)
    walk.fill("다른", 4.0)
    walk.fill("그", 10.0)
    await walk.doubt("HELD", "다른")
    await reconcile(walk.at)
    for name in names:
        await walk.report(name)
    quantity, _, actual, _, book = await walk.look()
    assert quantity == actual == book == 24.0


async def test_the_strategy_never_sees_more_than_the_book(walk: Walk) -> None:
    mark = await rest(walk, -3.0)
    mark.held.quantity = 31.0
    assert view(walk.at)["quantity"] == 30.0


async def _manual(at: World, *, fix: bool) -> Any:
    """서버의 ``ante broker reconcile`` 의 처리기."""
    desk: Any = at.desk
    desk.accounts.ensure_reconcile_applicable = AsyncMock()
    desk.accounts.get_broker = AsyncMock(return_value=desk.broker)
    bots = [{"bot_id": BOT, "account_id": ACCOUNT}]
    services: Any = SimpleNamespace(
        account=desk.accounts,
        bot_manager=SimpleNamespace(list_bots=lambda: bots),
        reconciler=_reconciler(at),
        audit_logger=AsyncMock(),
    )
    asked = BrokerReconcileRequest(account_id=ACCOUNT, fix=fix)
    return await _handle_broker_reconcile(services, asked, "ops")


def _reconciler(at: World) -> PositionReconciler:
    desk = at.desk
    return PositionReconciler(
        trade_service=desk.trades,
        eventbus=desk.bus,
        order_tracker=desk.tracker,
        account_service=desk.accounts,
    )


OVERLAPS: dict[str, Any] = {
    "없음": None,
    "주기의 대사": reconcile,
    "--fix": lambda at: _manual(at, fix=True),
    "--fix 없는 명령": lambda at: _manual(at, fix=False),
    "표지의 목록": lambda at: asyncio.sleep(0, _reconciler(at).rests(ACCOUNT)),
}


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("between", OVERLAPS)
async def test_another_round_does_not_forget_what_was_booked_since_the_first_asked(
    walk: Walk, side: str, between: str
) -> None:
    """한 회가 보유를 물은 뒤 체결이 들고 다른 회나 명령이 끼어들어도, 앞의 회는 낡은
    보유로 새로 적지 않는다."""
    await rest(walk, -3.0)
    broker: Any = walk.at.desk.broker
    real = broker.get_account_positions

    async def late() -> Any:
        answer = await real()
        broker.get_account_positions = real
        if side == "sell":
            assert await walk.sell(5.0)
        else:
            walk.at.repeat()
            await walk.at.desk.give(signal("market", "buy", 5.0))
            walk.at.exchange.fill(5.0, FIRST)
            walk.truth.trade(5.0, FIRST)
            await walk.at.poll()
        if OVERLAPS[between] is not None:
            await OVERLAPS[between](walk.at)
        return answer

    broker.get_account_positions = late
    await reconcile(walk.at)
    quantity, _, actual, _, book = await walk.look()
    assert quantity == actual == (32.0 if side == "buy" else 22.0)
    assert book == actual + 3.0


async def test_an_unread_history_makes_every_earlier_order_a_cause(walk: Walk) -> None:
    """아는 까닭과 마지막 이력의 까닭이 함께 서면, 다른 주문의 앞의 체결도 이미 든
    것이다."""
    await walk.order("그", "sell", 10.0, False)
    await walk.order("다른", "sell", 4.0, False)
    walk.fill("그", 10.0)
    walk.fill("다른", 4.0)
    walk.truth.trade(-3.0, SOLD)
    await walk.doubt("HELD", "그")
    await walk.doubt("UNREAD")
    await reconcile(walk.at)
    for name in ("다른", "그"):
        await walk.report(name)
        assert view(walk.at)["quantity"] == walk.truth.quantity == 13.0


@pytest.mark.parametrize(
    ("side", "outside", "kept"),
    [("", -2.0, False), ("sell", -2.0, True), ("buy", 2.0, True), ("", 2.0, False)],
)
async def test_the_next_rest_keeps_what_an_open_order_explains(
    walk: Walk, side: str, outside: float, kept: bool
) -> None:
    """앞의 값과의 차이가 열린 자기 주문으로 설명되면 그대로, 아니면 새로 적는다."""
    mark = await rest(walk, -8.0)
    if side:
        await walk.order("다른", side, 4.0, False)
    walk.truth.trade(outside, FIRST)
    held = mark.held
    await reconcile(walk.at)
    [again] = walk.at.desk.tracker.rests(ACCOUNT)
    assert (again.held is held) is kept
    assert view(walk.at)["quantity"] == (22.0 if kept else walk.truth.quantity)


@pytest.mark.parametrize("doubted", [True, False])
@pytest.mark.parametrize("outside", [8.0, 11.0])
async def test_the_book_is_read_again_when_the_broker_has_no_less(
    walk: Walk, outside: float, doubted: bool
) -> None:
    """수량이 같아지거나 증권사가 많아지면 까닭이 서 있어도 장부를 본다."""
    await rest(walk, -8.0)
    if not doubted:
        await walk.report("그")
    walk.truth.trade(outside, FIRST)
    await reconcile(walk.at)
    marks = walk.at.desk.tracker.rests(ACCOUNT)
    assert [m.held for m in marks] == [None] * doubted
    [held] = await walk.at.desk.trades.get_positions(BOT, account_id=ACCOUNT)
    assert view(walk.at)["quantity"] == held.quantity


async def test_only_the_difference_from_the_book_explained_reads_the_book(
    walk: Walk,
) -> None:
    """장부와의 차이만 열린 매도로 설명되면 잠정을 지운다."""
    await walk.order("다른", "sell", 4.0, False)
    mark = await rest(walk, -12.0)
    assert view(walk.at)["quantity"] == 18.0
    walk.truth.trade(8.0, FIRST)
    await reconcile(walk.at)
    assert walk.at.desk.tracker.rests(ACCOUNT) == [mark]
    assert (mark.held, view(walk.at)["quantity"]) == (None, 30.0)


async def test_a_bot_with_no_limit_may_buy_again_what_it_sees_as_gone(
    walk: Walk,
) -> None:
    """받아들이는 대가: 대사의 뒤에 되사진 종목을 전략은 없다고 본다. 그 보유를 읽는
    한도를 켠 봇의 매수는 막히고, 켜지 않은 봇의 매수의 답은 잠정 보유와 상관없다."""
    mark = await rest(walk, -30.0)
    walk.truth.trade(30.0, FIRST)
    assert (view(walk.at), walk.truth.quantity) == ({}, 30.0)
    desk = walk.at.desk
    await desk.tracker.submissions.end([walk.ids["그"]], "2026-12-29T01:00:00")
    use(desk, SIZE, 1e9)
    assert await judged(desk, SAME) == "fills_unsettled: reconcile_pending"
    use(desk, NONE, 0.0)
    assert await judged(desk, SAME) == ""
    mark.held = None
    assert view(walk.at)["quantity"] == 30.0
    assert await judged(desk, SAME) == ""


async def test_a_split_after_the_round_leaves_some(walk: Walk) -> None:
    """받아들이는 대가: 대사의 뒤의 분할도 는 것이다. 모두 팔아도 남는다."""
    await rest(walk, -3.0)
    walk.truth.quantity, walk.truth.cost = 54.0, FIRST / 2
    seen = view(walk.at)["quantity"]
    assert seen == 27.0
    assert await walk.sell(seen)
    assert walk.truth.quantity == 27.0


async def test_a_merger_after_the_sell_writes_more_loss(walk: Walk) -> None:
    """받아들이는 대가: 판 뒤에 병합이 끼면 병합된 평단으로 많이 적는다."""
    await walk.order("그", "sell", 10.0, True)
    walk.fill("그", 10.0)
    walk.truth.quantity, walk.truth.cost = 10.0, FIRST * 2
    await reconcile(walk.at)
    await walk.report("그")
    written, actual = await walk.lost()
    assert written == 10.0 * (SOLD - FIRST * 2) < actual


async def test_a_held_sell_is_seen_as_unsold_only_until_a_round(walk: Walk) -> None:
    """보류된 매도의 몫은 대사가 견주기 앞까지만 그대로 보인다(18의 5.4절)."""
    await walk.order("그", "sell", 10.0, False)
    walk.fill("그", 10.0)
    walk.truth.trade(-1.0, SOLD)
    await walk.doubt("HELD", "그")
    assert view(walk.at)["quantity"] == 30.0
    await reconcile(walk.at)
    assert view(walk.at)["quantity"] == walk.truth.quantity == 19.0


async def test_a_round_that_ends_last_leaves_what_it_saw_first(walk: Walk) -> None:
    """받아들이는 대가: 체결 없이 외부의 매수만 낀 겹친 대사에서는 늦게 끝난 회의 옛
    보유가 남는다. 매도는 받아지고 그 사이에 산 것이 남는다. 다음 대사가 맞춘다."""
    await rest(walk, -8.0)
    broker: Any = walk.at.desk.broker
    real = broker.get_account_positions

    async def late() -> Any:
        answer = await real()
        broker.get_account_positions = real
        walk.truth.trade(3.0, FIRST)
        await reconcile(walk.at)
        assert view(walk.at)["quantity"] == 25.0
        return answer

    broker.get_account_positions = late
    await reconcile(walk.at)
    assert (view(walk.at)["quantity"], walk.truth.quantity) == (22.0, 25.0)
    await reconcile(walk.at)
    assert view(walk.at)["quantity"] == walk.truth.quantity == 25.0


# ── 변형이 살아남던 자리 ──


async def test_a_missing_cost_falls_back_to_the_book(walk: Walk) -> None:
    """증권사에 행이 없으면 평단은 그때의 장부의 것이다. 장부가 0이 된 뒤에 반영된
    매도의 손실이 이익으로 적히지 않는다."""
    await walk.order("그", "sell", 10.0, True)
    walk.fill("그", 10.0)
    walk.truth.trade(-20.0, SOLD)
    await reconcile(walk.at)
    [mark] = walk.at.desk.tracker.rests(ACCOUNT)
    assert (mark.held.quantity, mark.held.avg_price) == (0.0, FIRST)
    walk.truth.trade(30.0, FIRST)
    assert await walk.sell(30.0)
    assert (await walk.look())[4] == 0.0
    await walk.report("그")
    written, actual = await walk.lost()
    assert written == actual == 40.0 * (SOLD - FIRST)


async def test_a_buy_booked_while_the_first_round_asks_is_not_judged(
    walk: Walk,
) -> None:
    """표지가 아직 없던 회에서도, 묻는 사이에 든 체결이 있으면 새로 적지 않는다."""
    broker: Any = walk.at.desk.broker
    real = broker.get_account_positions

    async def late() -> Any:
        answer = await real()
        broker.get_account_positions = real
        walk.at.repeat()
        await walk.at.desk.give(signal("market", "buy", 5.0))
        walk.at.exchange.fill(5.0, FIRST)
        walk.truth.trade(5.0, FIRST)
        await walk.at.poll()
        return answer

    broker.get_account_positions = late
    mark = await rest(walk, -3.0)
    assert mark.held is None
    assert view(walk.at)["quantity"] == 35.0


async def test_a_fill_in_another_spelling_is_the_same_symbol(walk: Walk) -> None:
    """물은 뒤의 체결은 증권사로 보내는 꼴로 견준다."""
    tracker = walk.at.desk.tracker
    began = tracker.asks(ACCOUNT)
    tracker.mirror_rested(
        TradeRecord(
            trade_id=uuid4(),
            bot_id=BOT,
            strategy_id="s1",
            symbol="5930",
            side="buy",
            quantity=1.0,
            price=FIRST,
            status=TradeStatus.FILLED,
            account_id=ACCOUNT,
        )
    )
    for symbol, fresh in (("5930", False), ("005930", False), (OTHER, True)):
        mark = Rested(BOT, symbol, "까닭", frozenset())
        held = Provisional(1.0, FIRST, 1.0)
        assert tracker.renew(ACCOUNT, mark, held, began.nth) is fresh


async def test_a_kept_value_keeps_its_orders(walk: Walk) -> None:
    """앞의 값을 두면, 그 표지의 뒤에 낸 주문은 다시 쉰 뒤에도 새것이다."""
    await walk.order("그", "sell", 10.0, False)
    walk.truth.trade(-20.0, SOLD)
    await walk.doubt("NAMELESS")
    await reconcile(walk.at)
    await walk.order("다른", "sell", 4.0, False)
    [mark] = walk.at.desk.tracker.rests(ACCOUNT)
    await reconcile(walk.at)
    [again] = walk.at.desk.tracker.rests(ACCOUNT)
    assert again is not mark and again.held is mark.held
    walk.fill("다른", 4.0)
    await walk.report("다른")
    assert view(walk.at)["quantity"] == walk.truth.quantity == 6.0


async def test_the_quantity_stops_at_nothing(walk: Walk) -> None:
    """보이는 것보다 많이 판 뒤에 산 것의 평단은 그 매수의 값이다."""
    mark = await rest(walk, -3.0)
    walk.truth.trade(20.0, FIRST)
    assert await walk.sell(40.0)
    assert mark.held.quantity == 0.0
    walk.at.repeat()
    await walk.at.desk.give(signal("limit", "buy", 10.0))
    walk.at.exchange.fill(10.0, 900.0)
    await walk.at.poll()
    seen = view(walk.at)
    assert (seen["quantity"], seen["avg_entry_price"]) == (10.0, 900.0)


async def test_another_bot_or_symbol_reads_its_own_book(walk: Walk) -> None:
    """표지가 없는 종목과 다른 봇의 보유는 장부 그대로다."""
    desk = walk.at.desk
    await rest(walk, -3.0)
    for bot, symbol in ((BOT, OTHER), ("bot2", SYMBOL), ("bot2", OTHER)):
        await desk.trades.correct_position(
            bot, symbol, 7.0, account_id=ACCOUNT, avg_price=500.0
        )
    seen = LivePortfolioView(desk.treasury, desk.positions, ACCOUNT, desk.tracker)
    plain = LivePortfolioView(desk.treasury, desk.positions, ACCOUNT)
    mine, book = seen.get_positions(BOT), plain.get_positions(BOT)
    assert mine[SYMBOL].pop("quantity") == book[SYMBOL].pop("quantity") - 3.0
    assert mine == book
    assert set(mine) == {SYMBOL, OTHER}
    assert seen.get_positions("bot2") == plain.get_positions("bot2")


async def test_a_sell_asks_nothing_more_while_it_rests(tmp_path: Path) -> None:
    """매도의 길에 조회도 DB의 부름도 늘지 않는다. 표지만 선 종목과 견준다."""
    counted: dict[float, tuple[int, int]] = {}
    for outside in (3.0, -3.0):
        manual = Hands(tmp_path / "clock").clock
        with clock.use_clock(manual):
            async with opened(tmp_path / f"{outside}.db", manual) as at:
                await at.desk.hold(20.0)
                walk = Walk(at)
                mark = await rest(walk, outside)
                assert (mark.held is None) is (outside > 0)
                calls: list[str] = []
                db: Any = at.desk.db
                for name in (
                    "_read",
                    "execute",
                    "execute_fetch_one",
                    "execute_fetch_all",
                ):
                    setattr(db, name, _noting(getattr(db, name), name, calls))
                asked = len(at.exchange.asked)
                view(at)
                assert await walk.sell(5.0)
                counted[outside] = (len(calls), len(at.exchange.asked) - asked)
    assert counted[3.0] == counted[-3.0]
    assert counted[3.0][0] > 10


def _noting(real: Any, name: str, calls: list[str]) -> Any:
    async def noted(*given: Any, **more: Any) -> Any:
        calls.append(name)
        return await real(*given, **more)

    return noted


# ── 봇의 수와 상태, 보기만 하는 명령 ──


@pytest.fixture
async def ready(hands: Hands) -> Bench:
    """장부는 열 주이고 증권사가 세 주 적다."""
    made = await bench(hands)
    made.exchange.positions = {SYMBOL: HELD - 3}
    made.desk.tracker.saw_nameless(ACCOUNT, "20261229", frozenset({SYMBOL}))
    return made


def helds(ready: Bench) -> list[float | None]:
    marks = ready.desk.tracker.rests(ACCOUNT)
    return [m.held.quantity if m.held else None for m in marks]


async def test_an_account_with_two_bots_has_none(ready: Bench) -> None:
    """받아들이는 대가: 봇이 둘 이상인 계좌의 대사는 두지 않는다."""
    ready.bots = "two"
    await ready.reconcile()
    assert helds(ready) == []


async def test_a_command_that_only_looks_changes_none(ready: Bench) -> None:
    await manual(ready, fix=False)
    assert helds(ready) == []
    await ready.reconcile()
    ready.exchange.positions = {SYMBOL: HELD - 5}
    await manual(ready, fix=False)
    assert helds(ready) == [HELD - 3]
    await manual(ready, fix=True)
    assert helds(ready) == [HELD - 5]


async def test_a_stopped_bot_is_followed_even_after_the_reason_ends(
    ready: Bench,
) -> None:
    ready.bots = "stopped"
    await ready.reconcile()
    assert helds(ready) == [HELD - 3]
    ready.desk.tracker.drop_nameless(ACCOUNT, "20261229")
    ready.exchange.positions = {SYMBOL: HELD - 5}
    await ready.reconcile()
    assert (helds(ready), (await ready.book())[0]) == ([HELD - 5], HELD)


# ── 다시 띄움 ──


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Restart]:
    with restart(tmp_path, monkeypatch) as made:
        yield made


def strategy_sees(s: Services) -> float:
    """기동이 만든 봇의 전략이 보는 수량."""
    bot: Any = s.bot_manager.get_bot(bot_of(DOUBTED))
    return float(bot._ctx.get_positions()[SYMBOL]["quantity"])


@pytest.mark.parametrize("why", WHYS)
async def test_a_restored_bot_sees_it_before_it_starts(
    server: Restart, why: str
) -> None:
    await down(server, why, 7.0)

    async def body(s: Services) -> None:
        assert strategy_sees(s) == 7.0
        assert await booked(s, DOUBTED) == 10.0

    await server.up(body)


@pytest.mark.parametrize(
    "how", ["보유를 읽지 못함", "기동의 조회가 끝냄", "겹친 폴이 끝냄"]
)
async def test_a_boot_without_the_mark_sells_by_the_book(
    server: Restart, how: str
) -> None:
    """받아들이는 대가: 표지가 서지 않은 재기동의 뒤에는 첫 대사까지 장부다."""
    await down(server, UNSEEN, 7.0)
    shop = server.shops[DOUBTED]
    if how == "보유를 읽지 못함":
        shop.holdings = "down"
    elif how == "기동의 조회가 끝냄":
        shop.history = ""
    else:

        async def overlapped(s: Services) -> None:
            async def reads() -> None:
                shop.history = ""
                await poll(s, DOUBTED)

            shop.during = reads

        server.before_restore = overlapped

    async def body(s: Services) -> None:
        assert s.order_tracker.rests(DOUBTED) == []
        assert strategy_sees(s) == 10.0
        shop.holdings = shop.history = ""
        await poll(s, DOUBTED)
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        await s.reconcile_schedulers[DOUBTED].run_once()
        assert strategy_sees(s) == await booked(s, DOUBTED) == 7.0

    await server.up(body)
