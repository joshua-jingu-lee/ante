"""접수 여부를 모르는 주문이 막는 것의 끝과 범위와 알림 (#3945, 스펙 18 4.8절).

판정의 전수 표는 ``test_unanswered_readers.py`` 다. 여기는 넷이 함께 풀리는 때, 끝나지
않는 날, 폴러가 없는 계좌, 모의투자의 메우기, 봇의 삭제다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import ante.main as main_module
from ante.account.models import AccountStatus, TradingMode
from ante.account.readiness import ReadinessFlag
from ante.account.service import AccountService
from ante.core import clock
from ante.eventbus.events import NotificationEvent, OrderApprovedEvent
from tests.unit._fill_verdicts import (
    LOSS,
    NONE,
    SAME,
    SELL,
    SYMBOL_APART,
    judged,
    use,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, signal, within
from tests.unit._unanswered_readers import opened
from tests.unit._unanswered_rig import DAY, GONE, OTHER, TITLE, World, lose
from tests.unit._unanswered_table import _stray
from tests.unit._unfinished_rig import services

REFUSED = "체결을 다 반영하지 못해 매수를 내지 않음"
UNANSWERED = "fills_unsettled: unanswered_order"
GUARD = "Unrecovered buy guard: "


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with opened(tmp_path / "ledger.db", manual) as made:
            yield made


async def sending(at: World, *, account: str = ACCOUNT, side: str = "buy") -> str:
    """제품의 함수로 보내는 중인 주문 하나를 적는다."""
    order_id = f"{account}-{side}"
    await at.desk.tracker.record_submission(
        OrderApprovedEvent(
            account_id=account,
            order_id=order_id,
            bot_id=BOT,
            strategy_id="s1",
            symbol=SYMBOL,
            side=side,
            quantity=10.0,
            price=1000.0,
            order_type="limit",
            exchange="KRX",
        )
    )
    return order_id


async def readers(at: World) -> tuple[bool, bool, bool, bool]:
    """대사, 관문, 가드, 메우기가 그 종목에서 쉬거나 막는지."""
    desk = at.desk
    doubt = await desk.tracker.fill_doubt(ACCOUNT, SYMBOL)
    desk.treasury.get_synced_price = lambda _: (1000.0, None)
    use(desk, LOSS, 90000.0)
    gate = await judged(desk, SYMBOL_APART)
    use(desk, NONE, 0.0)
    guard = await judged(desk, SAME)
    assert (gate in ("", UNANSWERED), guard[: len(GUARD)] in ("", GUARD)) == (True,) * 2
    return doubt is not None, bool(gate), bool(guard), not await backfills(at)


async def backfills(at: World, during: Any = None) -> bool:
    """이력에는 없고 잔고에만 있는 우리 매수 하나를 메우는지. 되돌려 놓는다."""
    desk, poller = at.desk, at.desk.poller
    record = next(iter(await desk.open_orders()), None)
    assert record is not None and record.symbol == SYMBOL
    applied: list[str] = []

    async def positions() -> list[dict[str, Any]]:
        if during is not None:
            await during()
        held = 10.0 + record.ordered_qty
        return [{"symbol": SYMBOL, "quantity": held, "avg_price": 1000.0}]

    async def apply(**given: Any) -> float:
        applied.append(given["report"].number)
        return 0.0

    real = desk.broker.get_positions, poller._applier.apply_cumulative
    desk.broker.is_paper = True
    desk.broker.get_positions = positions
    poller._applier.apply_cumulative = apply  # type: ignore[assignment]
    try:
        await within(poller._apply_position_fallback())
    finally:
        desk.broker.is_paper = False
        desk.broker.get_positions = real[0]
        poller._applier.apply_cumulative = real[1]  # type: ignore[method-assign]
    return applied == [record.broker_order_id]


async def _ours(at: World) -> None:
    """메울 우리 매수 하나를 오늘의 열린 주문으로 낸다. 겹침은 이때만 허용한다."""
    at.desk.engine.clear_rules()
    at.desk.engine.set_unrecovered_buy_overlap(BOT, True)
    await at.desk.give(signal("limit", quantity=2.0))
    at.desk.engine.set_unrecovered_buy_overlap(BOT, False)


async def _next_day(at: World) -> None:
    at.exchange.close()
    at.hands.clock.advance(DAY)


NOTHING, ALL = (False,) * 4, (True,) * 4


async def test_the_four_let_go_in_the_poll_that_ends_the_order(at: World) -> None:
    await lose(at, "limit", "buy", None)
    await _ours(at)
    assert await readers(at) == ALL
    await at.poll()
    assert await readers(at) == ALL
    await _next_day(at)
    await _ours(at)
    assert await readers(at) == ALL
    await at.poll()
    assert [s.absent_at is None for s in at.desk.tracker.submissions.left(ACCOUNT)] == [
        False
    ]
    assert await readers(at) == NOTHING


async def test_an_order_being_sent_stops_the_two_that_write(at: World) -> None:
    await _ours(at)
    assert await readers(at) == NOTHING
    order_id = await sending(at)
    assert await readers(at) == (True, False, False, True)
    await at.desk.tracker.submissions.close(order_id, alive=False, number=None)
    assert await readers(at) == NOTHING
    await sending(at, side="sell")
    assert await readers(at) == (True, False, False, False)


async def test_a_refused_order_whose_row_is_left_stops_nothing(at: World) -> None:
    """분명히 거부됐는데 행을 지우지 못한 주문은 이번 실행에서 보내는 중이 아니다."""
    await _ours(at)
    order_id = await sending(at)
    db: Any = at.desk.db
    real, db.execute = db.execute, AsyncMock(side_effect=OSError("disk I/O error"))
    try:
        await at.desk.tracker.submissions.close(order_id, alive=False, number=None)
    finally:
        db.execute = real
    rows = await db.fetch_all("SELECT order_id FROM order_submissions")
    assert [row["order_id"] for row in rows] == [order_id]
    assert await readers(at) == NOTHING


async def test_an_order_sent_while_the_holdings_are_read_stops_the_backfill(
    at: World,
) -> None:
    """보유를 읽는 사이에 보내기 시작했거나, 읽기 전에 보내던 것이 끝났다."""
    await _ours(at)

    async def begins() -> None:
        await sending(at)

    async def ends() -> None:
        await at.desk.tracker.submissions.close(
            f"{ACCOUNT}-buy", alive=False, number=None
        )

    assert not await backfills(at, begins)
    assert not await backfills(at, ends)
    assert await backfills(at)


@pytest.mark.parametrize("other", ["계좌", "종목"])
async def test_another_account_or_symbol_is_not_stopped(at: World, other: str) -> None:
    await _ours(at)
    if other == "계좌":
        order_id = await sending(at, account="acc-2")
        assert await readers(at) == NOTHING, "보내는 중일 때도 같다"
        await at.desk.tracker.submissions.close(order_id, alive=True, number=None)
        assert at.desk.tracker.doubts("acc-2") != []
        assert await readers(at) == NOTHING
    else:
        at.exchange.refusals = [TimeoutError] * 8
        await at.desk.give(replace(signal("limit"), symbol="000270"))
        assert await readers(at) == (False, True, False, False)


async def test_a_spelling_of_the_same_symbol_is_stopped(at: World) -> None:
    await _ours(at)
    at.exchange.refusals = [TimeoutError] * 8
    await at.desk.give(replace(signal("limit"), symbol=SYMBOL.lstrip("0")))
    assert await readers(at) == ALL


async def test_an_order_that_does_not_end_is_told_every_six_hours(at: World) -> None:
    """받아들이는 대가: 그 날에 가를 수 없는 체결이 있으면 끝나지 않고 계속 막는다.
    그동안 알림이 이어지고, 봇을 지우면 다음 폴이 끝낸다."""
    await lose(at, "limit", "buy", None)
    at.exchange.extra = [_stray(at)]
    await _next_day(at)
    await at.poll()
    for _ in range(4):
        at.told.clear()
        at.hands.clock.advance(6 * 60 * 60.0)
        await at.poll()
        assert TITLE in {n.title for n in at.told}
        use(at.desk, NONE, 0.0)
        assert (await judged(at.desk, SAME)).startswith(GUARD)
        assert await judged(at.desk, SELL) == ""
        assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is not None
    manager = at.desk.manager
    assert manager is not None
    await within(manager.delete_bot(BOT))
    await at.poll()
    assert GONE in {n.title for n in at.told}
    assert at.desk.tracker.submissions.unknown(ACCOUNT) == []
    assert await at.desk.tracker.fill_doubt(ACCOUNT, SYMBOL) is None


async def test_the_refusal_is_told_with_the_order_and_the_way_out(at: World) -> None:
    await lose(at, "limit", "buy", None)
    use(at.desk, LOSS, 90000.0)
    at.desk.treasury.get_synced_price = lambda _: (1000.0, None)
    at.told.clear()
    for _ in range(2):
        await at.desk.give(replace(signal("limit"), symbol=OTHER))
    [told] = [n for n in at.told if n.title == REFUSED]
    assert isinstance(told, NotificationEvent) and told.level == "warning"
    for word in (at.order_id, "풀립니다", f"`ante bot remove {BOT} --yes`"):
        assert word in told.message


@pytest.mark.parametrize("unknown", [False, True])
async def test_the_deletion_refunds_the_same(at: World, unknown: bool) -> None:
    """모르는 주문이 있어도 봇을 지울 때의 환수와 남은 예약이 없을 때와 같다."""
    if unknown:
        await lose(at, "limit", "buy", None)
    treasury, manager = at.desk.treasury, at.desk.manager
    assert manager is not None
    budget = treasury.get_budget(BOT)
    assert budget is not None
    free, back = treasury.unallocated, budget.available + budget.reserved
    assert (budget.reserved > 0) is unknown
    await within(manager.delete_bot(BOT))
    assert treasury.unallocated == pytest.approx(free + back)
    assert (treasury.get_budget(BOT), treasury.get_reservations(BOT)) == (None, {})


NOT_READY = "account_not_ready"
ACCOUNTS: dict[str, tuple[int, str, bool, str]] = {
    "폴러가 있음": (1, "", True, ""),
    "정지됨": (1, "suspended", True, "suspended"),
    "카치업이 실패함": (1, GUARD, True, ""),
    "연결하지 못함": (0, NOT_READY, False, ""),
    "어댑터를 얻지 못함": (0, NOT_READY, False, ""),
    "DB를 고쳐 가상으로 바꿈": (0, GUARD, False, GUARD),
}
"폴러의 수, 등록 뒤의 같은 종목의 매수의 거부, 이 주문의 알림이 났는가, 나은 뒤의 거부."


@pytest.mark.parametrize("kind", ACCOUNTS)
async def test_an_account_without_a_poller(at: World, kind: str) -> None:
    """실제 기동의 등록으로 띄운다. 스펙의 표의 줄마다 막히는 것과 알림과 끝이 같다."""
    await lose(at, "limit", "buy", None)
    await at.reboot()
    at.hands.clock.advance(DAY)
    at.told.clear()
    desk, account = at.desk, at.desk.account
    made = services(desk)
    ready = made.runtime_readiness
    assert ready is not None
    accounts, real = [account], desk.accounts.get_broker
    if kind == "연결하지 못함":
        ready.mark_not_ready(ACCOUNT, ReadinessFlag.BROKER, "down")
        accounts = main_module._broker_ready_init_accounts(made, accounts)
    elif kind == "어댑터를 얻지 못함":
        desk.accounts.get_broker = AsyncMock(side_effect=ConnectionError("down"))
    elif kind == "DB를 고쳐 가상으로 바꿈":
        account.trading_mode = TradingMode.VIRTUAL
    elif kind == "정지됨":
        account.status = AccountStatus.SUSPENDED
    elif kind == "카치업이 실패함":
        at.exchange.down = True  # type: ignore[attr-defined]
        desk.tracker.asking_history(ACCOUNT, "20261229")
        await _ours(at)
    use(desk, NONE, 0.0)

    async def register(given: list[Any]) -> int:
        try:
            await within(main_module._init_fill_recovery_schedulers(made, given))
        finally:
            for poller in made.fill_schedulers.values():
                await poller.stop()
        return len(made.fill_schedulers)

    pollers, refused, told, after = ACCOUNTS[kind]
    assert await register(accounts) == pollers
    reason = await judged(desk, SAME)
    assert refused in reason and bool(reason) == bool(refused)
    assert any(at.order_id in n.message for n in at.told) is told
    desk.accounts.get_broker = real
    for flag in set(ReadinessFlag) - {ReadinessFlag.FILL_RECONCILE}:
        ready.mark_ready(ACCOUNT, flag)
    at.exchange.down = False  # type: ignore[attr-defined]
    await register([account])
    reason = await judged(desk, SAME)
    assert after in reason and bool(reason) == bool(after)
    ended = desk.tracker.submissions.unknown(ACCOUNT) == []
    assert ended is (account.trading_mode is TradingMode.LIVE)
    if not ended:
        account.trading_mode = TradingMode.LIVE
        assert await register([account]) == 1
        assert desk.tracker.submissions.unknown(ACCOUNT) == []


async def test_a_deleted_account_stops_no_other_account(at: World) -> None:
    """삭제된 계좌의 모르는 주문은 남지만 다른 계좌의 같은 봇과 종목을 막지 않는다."""
    order_id = await sending(at, account="deleted")
    await at.desk.tracker.submissions.close(order_id, alive=True, number=None)
    await at.reboot()
    await _next_day(at)
    await at.poll()
    await _ours(at)
    assert [s.order_id for s in at.desk.tracker.submissions.unknown("deleted")] == [
        order_id
    ]
    assert await readers(at) == NOTHING


def test_the_mode_of_an_account_is_not_changed_by_the_product() -> None:
    assert "trading_mode" in AccountService.IMMUTABLE_FIELDS
