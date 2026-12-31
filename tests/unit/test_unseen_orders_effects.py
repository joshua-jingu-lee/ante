"""보이지 않는 주문의 보류가 막는 것과 막지 않는 것, 그 끝 (#3966, 스펙 18 5.4절).

봇, 규칙, 자금, 게이트웨이, 추적기, 반영, 폴러, 대사, DB가 실제이고 증권사의 HTTP와
시계만 가짜다. 근거의 목록을 쓰는 타입의 자리를 국내 어댑터에 그 목록을 주어 만든다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ante.bot.providers.live import LivePortfolioView
from ante.core import clock
from ante.trade.order_tracker import FillDoubt
from tests.unit._fill_verdicts import LOSS, NONE, SAME, SELL, judged, use
from tests.unit._rested_gate import book, held, outside, reconcile
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, signal, within
from tests.unit._unanswered_readers import opened
from tests.unit._unanswered_rig import DAY, OTHER, World, lose
from tests.unit._unfit_rig import FREED, HELD

BLOCKED = "fills_unsettled: held_fill"


def listing(at: World) -> None:
    """지금의 폴러가 묻는 어댑터가 근거의 목록을 쓴다."""
    at.desk.broker.history_proofs = frozenset()


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    """보유가 있는 봇의 체결된 매수 하나가 내역에 보이지 않는다."""
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with opened(tmp_path / "ledger.db", manual) as made:
            made.repeat()
            made.desk.treasury._sync_interval_seconds = 10**9
            await hidden(made)
            yield made


async def hidden(at: World) -> None:
    listing(at)
    [at.order_id] = await at.desk.give(signal("limit"))
    at.number = list(at.exchange.orders)[-1]
    at.exchange.fill(4.0, 995.0)
    at.exchange.hidden = {at.number}


async def polls(at: World, times: int) -> None:
    for _ in range(times):
        at.hands.clock.advance(60.0)
        await at.poll()


async def verdict(at: World, order: str) -> str:
    use(at.desk, LOSS, 90000.0)
    at.desk.treasury.get_synced_price = lambda _: (1000.0, None)  # type: ignore[method-assign]
    found = await judged(at.desk, order)
    use(at.desk, NONE, 0.0)
    return found


def reserved(at: World) -> float:
    return at.desk.reserved().get(at.order_id, 0.0)


async def test_the_hold_stops_the_buy_and_the_reconcile_until_the_row_is_seen(
    at: World,
) -> None:
    """매수와 대사는 막고 매도는 막지 않는다. 보이면 체결이 한 번 반영되고 다 풀린다."""
    kept = reserved(at)
    assert kept > 0
    await polls(at, 2)
    assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is None
    await polls(at, 1)
    assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is FillDoubt.HELD
    assert BLOCKED in await verdict(at, SAME)
    assert await verdict(at, SELL) == ""
    before = await book(at)
    await reconcile(at)
    assert await book(at) == before != held(at)
    await polls(at, 2)
    at.exchange.close()
    await polls(at, 1)
    at.hands.clock.advance(DAY)
    await polls(at, 2)
    assert await at.desk.status(at.order_id) == "open"
    assert reserved(at) == kept
    assert HELD in {n.title for n in at.told}
    at.exchange.hidden = set()
    await polls(at, 2)
    assert await at.desk.status(at.order_id) == "expired"
    assert await book(at) == before + 4.0 == held(at)
    assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is None
    await reconcile(at)
    assert await verdict(at, SAME) == ""
    assert [n.title for n in at.told].count(FREED) == 1
    trades = await at.desk.db.fetch_all(
        "SELECT quantity FROM trades WHERE order_id = ?", (at.order_id,)
    )
    assert [t["quantity"] for t in trades] == [4.0]


async def test_the_sell_and_the_cancel_and_the_stop_are_sent(at: World) -> None:
    """보류된 동안의 매도와 취소와 정지의 취소가 증권사에 닿고 예약은 남는다."""
    [other] = await at.desk.give(signal("limit", quantity=2.0))
    kept = reserved(at)
    await polls(at, 3)
    [found] = at.desk.tracker.held_fills(ACCOUNT)
    assert found.record.order_id == at.order_id
    at.exchange.sent.clear()
    await at.desk.give(signal("limit", "sell", 1.0))
    assert [b["ORD_QTY"] for b in at.exchange.placed] == ["1"]
    at.desk.script.cancels = [at.order_id]
    await at.desk.step()
    assert [b["ORGN_ODNO"] for b in at.exchange.cancel_bodies] == [at.number]
    assert await at.desk.status(at.order_id) == "cancelled"
    assert reserved(at) == kept
    await at.desk.stop()
    assert len(at.exchange.cancel_bodies) == 3
    assert await at.desk.status(other) == "cancelled"
    assert reserved(at) == kept
    at.exchange.hidden = set()
    await polls(at, 1)
    assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is None
    assert reserved(at) == 0.0


@pytest.mark.parametrize("held_first", [False, True])
async def test_a_reboot_and_the_next_day_hold_it_before_it_expires(
    at: World, held_first: bool
) -> None:
    """보류의 앞이나 뒤에 다시 띄우고 하루가 바뀌어도 만료의 앞에 보류한다."""
    kept = reserved(at)
    await polls(at, 3 if held_first else 1)
    assert bool(at.desk.tracker.held_fills(ACCOUNT)) is held_first
    at.exchange.close()
    await at.reboot()
    listing(at)
    at.hands.clock.advance(DAY)
    await polls(at, 1)
    [found] = at.desk.tracker.held_fills(ACCOUNT)
    assert found.record.order_id == at.order_id
    await within(at.desk.treasury._release_expired_reservations())
    assert (await at.desk.status(at.order_id), reserved(at)) == ("open", kept)


async def test_the_deletion_of_the_bot_ends_what_is_never_seen(at: World) -> None:
    """지난 날의 보이지 않는 주문은 삭제를 막지 않고, 환수 뒤에 만료로 닫힌다."""
    await polls(at, 5)
    at.exchange.close()
    at.hands.clock.advance(DAY)
    for _ in range(4):
        at.told.clear()
        at.hands.clock.advance(6 * 60 * 60.0)
        await polls(at, 1)
        assert HELD in {n.title for n in at.told}
        assert await at.desk.status(at.order_id) == "open"
    manager: Any = at.desk.manager
    await within(manager.delete_bot(BOT))
    assert at.desk.treasury.get_budget(BOT) is None
    await polls(at, 1)
    assert await at.desk.status(at.order_id) == "expired"
    assert at.desk.tracker.held_fills(ACCOUNT) == []


async def test_without_the_list_the_same_order_is_left_as_before(at: World) -> None:
    """대조군: 근거의 목록을 쓰지 않으면 보류하지 않고 하루가 바뀐 폴이 끝낸다."""
    at.desk.broker.history_proofs = None
    await polls(at, 4)
    assert at.desk.tracker.held_fills(ACCOUNT) == []
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await polls(at, 1)
    assert await at.desk.status(at.order_id) == "expired"


NEVER = "내역으로 끝내지 않는 증권사면 스스로 풀리지 않습니다."


@pytest.mark.parametrize("lists", [False, True])
async def test_the_refused_buy_says_when_the_unknown_order_never_ends_itself(
    at: World, lists: bool
) -> None:
    """근거의 목록을 쓰는 타입에서만 그 문장이 붙는다. 다른 타입의 글은 그대로다."""
    at.desk.broker.history_proofs = frozenset() if lists else None
    await lose(at, "limit", "buy", None)
    await polls(at, 1)
    at.told.clear()
    use(at.desk, LOSS, 90000.0)
    at.desk.treasury.get_synced_price = lambda _: (1000.0, None)  # type: ignore[method-assign]
    await at.desk.give(replace(signal("limit"), symbol=OTHER))
    [told] = [n for n in at.told if "매수를 내지 않음" in n.title]
    assert at.order_id in told.message
    assert (
        "증권사가 접수했는지 모르는 주문입니다. 체결 내역에서 찾아 붙이거나, 낸 날이 "
        f"지나 그 날의 내역으로 끝내면 풀립니다. {f'{NEVER} ' if lists else ''}"
        "더 기다리지 않으려면 "
        "앱에서 이 주문과 보유를 정리한 뒤 봇을 정지하고 지우세요: "
    ) in told.message


async def test_a_stop_on_the_next_day_tells_the_cleanup_is_not_finished(
    at: World,
) -> None:
    """보류된 지난 날의 주문의 취소는 보내지 않고 실패로 센다. 정지는 끝난다."""
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await polls(at, 1)
    at.told.clear()
    at.exchange.sent.clear()
    assert (await at.desk.stop()).failed == 1
    assert at.exchange.cancel_bodies == []
    assert "봇 정리 미완 — 직접 확인 필요" in {n.title for n in at.told}
    assert at.desk.bot.status == "stopped"


async def test_an_unseen_sell_is_read_from_the_provisional_holding_until_it_is_seen(
    at: World,
) -> None:
    """보이지 않는 매도에 앱의 매도가 겹쳐 대사가 미루면 전략은 잠정 보유로 읽는다. 그
    매도가 뒤에 보여도 두 번 줄지 않고, 다음 대사가 장부를 고치고 표지를 지운다."""
    await at.desk.tracker.mark_terminal(at.order_id, "cancelled")
    at.exchange.row_of(at.number).update(tot_ccld_qty="0", tot_ccld_amt="0")
    at.exchange.hidden = set()
    await polls(at, 1)
    [sell] = await at.desk.give(signal("limit", "sell", 5.0))
    number = list(at.exchange.orders)[-1]
    at.exchange.fill(4.0, 1005.0)
    at.exchange.hidden = {number}
    view = LivePortfolioView(
        at.desk.treasury, at.desk.positions, ACCOUNT, at.desk.tracker
    )

    def seen() -> float:
        return float(view.get_positions(BOT)[SYMBOL]["quantity"])

    await polls(at, 3)
    [hold] = at.desk.tracker.held_fills(ACCOUNT)
    assert hold.record.order_id == sell
    outside(at, "sell")
    await reconcile(at)
    assert (await book(at), seen(), held(at)) == (10.0, 3.0, 3.0)
    assert await verdict(at, SELL) == ""
    at.exchange.hidden = set()
    await polls(at, 1)
    assert (await book(at), seen(), held(at)) == (6.0, 3.0, 3.0)
    await reconcile(at)
    assert at.desk.tracker.rests(ACCOUNT) == []
    assert (await book(at), seen()) == (3.0, 3.0)
