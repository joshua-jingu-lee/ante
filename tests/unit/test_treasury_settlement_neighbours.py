"""정산을 기다리는 체결분의 예약은 취소와 앞선 정산과 회수가 풀지 않는다 (#3847).

실제 관리자, 자금 관리, 게이트웨이, 추적기, 발행 대기와 SQLite DB 위에서 보고 증권사와
계좌 조회만 가짜다. 「기록」은 체결을 반영하고 드레인하지 않은 것이고, 「정산」은 발행
대기의 행을 앞에서부터 발행하는 것이다. 칸마다 그 사이의 가용과 끝의 값을 함께 본다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.bot.exceptions import BotStateConflict
from ante.core.account_id import InvalidAccountIdError
from ante.core.database import DatabaseError
from ante.eventbus.events import (
    OrderCancelledEvent,
    OrderFailedEvent,
    OrderFilledEvent,
)
from ante.main import _shutdown
from ante.trade.fill_outbox import make_fill_dedup_key
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    ALLOCATED,
    BOT,
    BUY_RATE,
    LIVE,
    VIRTUAL,
    Stack,
    copy_files,
    count,
    ledger_problems,
    within,
)
from tests.unit.test_bot_gateway_refusal import Hold
from tests.unit.test_treasury_stop_before_settlement import (
    add_rows,
    funds,
    never_publishes,
    released,
    unsettled,
)
from tests.unit.test_virtual_fill_overlap import suspend

PRICE = 50_000.0
LOT = 10.0
COST = round(PRICE * (1 + BUY_RATE), 4)
"수수료까지 더한 한 주의 비용."
RESERVED = LOT * COST
FIRST = 4.0
Boot = Callable[..., Awaitable[Stack]]


@pytest.fixture
async def boot(tmp_path: Path) -> AsyncIterator[Boot]:
    """폴더마다의 ``ledger.db`` 에 서비스를 올린다. 열린 채 남은 것은 끝에 닫는다."""
    opened: list[Stack] = []

    async def start(mode: str = LIVE, folder: str = "a", **options: Any) -> Stack:
        (tmp_path / folder).mkdir(exist_ok=True)
        stack = await Stack(tmp_path / folder / "ledger.db", mode).open(**options)
        opened.append(stack)
        return stack

    try:
        yield start
    finally:
        for stack in reversed(opened):
            stack.watch.release_all()
            try:
                if stack.manager is not None and stack.db._writer is not None:
                    await within(stack.manager.stop_all())
            finally:
                await stack.close()


async def buy(stack: Stack, price: float = PRICE, quantity: float = LOT) -> list[str]:
    """실전 매수 하나를 내고 [주문의 ID, 증권사의 번호]를 준다."""
    known = set(stack.treasury.get_reservations(BOT))
    placed = await stack.order("buy", price, quantity)
    (order_id,) = set(stack.treasury.get_reservations(BOT)) - known
    return [order_id, placed]


async def settle_one(stack: Stack) -> None:
    """발행 대기의 맨 앞 행 하나를 발행하고 발행됨으로 적는다."""
    row = (await stack.outbox.fetch_unpublished())[0]
    await stack.publisher._publish_row(row)
    await stack.outbox.mark_published(int(row["id"]))


def assert_ended(stack: Stack, spent: float, returned: float = 0.0) -> None:
    """정산이 모두 끝난 뒤: 예약과 표지가 없고 가용은 쓴 돈만큼 작다."""
    assert funds(stack) == (round(ALLOCATED - spent + returned, 4), 0.0, spent)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.treasury._released == set()
    assert stack.problems() == []


# ── 재현 ──


async def test_a_stop_that_cancels_keeps_the_unsettled_part(boot: Boot) -> None:
    """부분 체결의 정산 전에 취소돼도 미체결분만 풀린다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    await within(manager.stop_bot(BOT))
    assert stack.broker.cancelled == [placed]
    cost = FIRST * COST
    assert funds(stack) == (ALLOCATED - cost, cost, 0.0)
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: cost})
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, cost)


async def test_the_first_settlement_keeps_the_part_of_the_second(boot: Boot) -> None:
    """한 주문의 체결 둘이 기다릴 때 첫 정산은 둘째의 몫을 남긴다."""
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    await stack.fill(placed, LOT, PRICE)
    await settle_one(stack)
    first, second = FIRST * COST, (LOT - FIRST) * COST
    assert funds(stack) == (ALLOCATED - first - second, second, first)
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: second})
    await settle_one(stack)
    assert_ended(stack, first + second)


async def test_a_fill_recorded_while_a_later_order_is_checked_is_kept(
    boot: Boot,
) -> None:
    """닫힌 것으로 본 주문의 늦은 체결이 다음 주문의 확인 사이에 기록돼도 남는다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    later = "zz-closed"
    assert await stack.treasury.reserve_for_order(BOT, later, 3_000.0)
    read = stack.tracker.get

    async def slow(asked: str) -> Any:
        if asked == later:
            stack.tracker.get = read  # type: ignore[method-assign]
            await stack.fill(placed, FIRST, PRICE)
        return await read(asked)

    stack.tracker.get = slow  # type: ignore[method-assign]
    await within(manager.stop_bot(BOT))
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, FIRST * COST)


# ── 푸는 길마다: 취소의 네 길, 실패, 만료 ──

A_COST = FIRST * COST
CUMULATIVES = {1: [FIRST], 2: [FIRST, 7.0]}
"기다리는 체결의 수마다의 누적. 어느 쪽도 전량이 아니다."

one_or_two = pytest.mark.parametrize("fills", [1, 2])


async def partly_filled(stack: Stack, fills: int = 1) -> tuple[str, str, float]:
    """체결이 기록되고 정산되지 않은 매수의 (주문의 ID, 증권사의 번호, 체결분)."""
    order_id, placed = await buy(stack)
    for cumulative in CUMULATIVES[fills]:
        await stack.fill(placed, cumulative, PRICE)
    return order_id, placed, CUMULATIVES[fills][-1] * COST


def assert_only_the_fills_are_held(stack: Stack, order_id: str, cost: float) -> None:
    assert funds(stack) == (ALLOCATED - cost, cost, 0.0)
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: cost})


async def _status(stack: Stack, order_id: str) -> str:
    record = await stack.tracker.get(order_id)
    assert record is not None
    return record.status


@one_or_two
@pytest.mark.parametrize("how", ["strategy", "stop", "suspend", "restart"])
async def test_every_way_of_cancelling_frees_only_the_unfilled_part(
    boot: Boot, how: str, fills: int
) -> None:
    """종료는 열린 주문을 취소하지 않으므로, 다시 띄운 뒤 재전달 앞의 취소를 본다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, _, cost = await partly_filled(stack, fills)
    if how == "strategy":
        stack.desk.cancel = order_id
        stack.desk.gate.set()
        await until(lambda: stack.treasury._released, "취소가 반영됐다")
        await within(manager.stop_bot(BOT))
    elif how == "stop":
        await within(manager.stop_bot(BOT))
    elif how == "suspend":
        await within(suspend(stack))
    else:
        await within(_shutdown(stack.services()))
        assert ledger_problems(stack.path, unpublished=fills) == []
        assert stack.broker.cancelled == []
        stack = await boot()
        assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
        await cancelled(stack, order_id)
    assert await _status(stack, order_id) == "cancelled"
    assert_only_the_fills_are_held(stack, order_id, cost)
    assert released(stack) == []
    assert await stack.publisher.catch_up_once() == fills
    assert_ended(stack, cost)


@one_or_two
async def test_a_failed_order_frees_only_the_unfilled_part(
    boot: Boot, fills: int
) -> None:
    stack = await boot(fund=True)
    order_id, _, cost = await partly_filled(stack, fills)
    await stack.bus.publish(
        OrderFailedEvent(account_id=ACCOUNT, order_id=order_id, bot_id=BOT)
    )
    assert await _status(stack, order_id) == "failed"
    assert_only_the_fills_are_held(stack, order_id, cost)
    assert await stack.publisher.catch_up_once() == fills
    assert_ended(stack, cost)


@one_or_two
async def test_an_expiry_frees_and_logs_only_the_unfilled_part(
    boot: Boot, caplog: pytest.LogCaptureFixture, fills: int
) -> None:
    """만료의 회수가 발행 대기를 읽은 뒤 저장을 기다리는 사이에 늦은 체결이 기록된다."""
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    read = stack.tracker.awaiting_settlement

    async def then_filled() -> frozenset[str]:
        answer = await read()
        for cumulative in CUMULATIVES[fills]:
            await stack.fill(placed, cumulative, PRICE)
        return answer

    stack.tracker.awaiting_settlement = then_filled  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="ante.treasury.treasury"):
        await stack.treasury._release_expired_reservations()
    cost = CUMULATIVES[fills][-1] * COST
    assert_only_the_fills_are_held(stack, order_id, cost)
    [line] = [m for m in caplog.messages if m.startswith("만료 주문 예약 회수:")]
    assert f"1건, {RESERVED - cost:,.0f}원" in line
    assert await stack.publisher.catch_up_once() == fills
    assert_ended(stack, cost)


@one_or_two
async def test_the_last_settlement_of_an_expired_order_frees_the_rest(
    boot: Boot, fills: int
) -> None:
    """만료된 주문의 남은 예약은 다음 회차가 아니라 마지막 정산이 푼다."""
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    for cumulative in CUMULATIVES[fills]:
        await stack.fill(placed, cumulative, PRICE)
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert await stack.publisher.catch_up_once() == fills
    assert_ended(stack, CUMULATIVES[fills][-1] * COST)


async def cancelled(stack: Stack, order_id: str) -> None:
    """취소가 접수됐다는 이벤트. Treasury가 받은 뒤 추적기가 종결로 적는다."""
    await stack.bus.publish(
        OrderCancelledEvent(account_id=ACCOUNT, order_id=order_id, bot_id=BOT)
    )


@pytest.mark.parametrize("cut", ["marked", "before the mark"])
async def test_the_kept_part_settles_after_a_kill(
    boot: Boot, tmp_path: Path, cut: str
) -> None:
    """표지는 재시작에 남지 않는다. 종결로 적기 전에 죽으면 0원의 항목만 남는다."""
    stack = await boot(fund=True)
    order_id, _, cost = await partly_filled(stack)
    if cut == "marked":
        await cancelled(stack, order_id)
    else:
        await stack.treasury.release_reservation(BOT, order_id)
        assert await _status(stack, order_id) == "partially_filled"
    copy_files(stack.path, tmp_path / "killed")
    again = await boot(folder="killed")
    assert again.treasury._released == set()
    assert_only_the_fills_are_held(again, order_id, cost)
    assert await again.publisher.catch_up_once() == 1
    if cut == "marked":
        assert_ended(again, cost)
    else:
        assert funds(again) == (ALLOCATED - cost, 0.0, cost)
        assert again.treasury.get_reservations(BOT) == {order_id: 0.0}


# ── 몫의 크기와 고르기 ──


async def test_a_fill_that_costs_more_than_the_reservation_holds_all_of_it(
    boot: Boot,
) -> None:
    stack = await boot(fund=True)
    order_id, placed = await buy(stack)
    await stack.fill(placed, 9.0, 60_000.0)
    await cancelled(stack, order_id)
    assert_only_the_fills_are_held(stack, order_id, RESERVED)
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, 540_081.0)


@pytest.mark.parametrize("closed_by", ["full", "cancel"])
async def test_a_fractional_price_leaves_nothing_and_warns_nothing(
    boot: Boot, caplog: pytest.LogCaptureFixture, closed_by: str
) -> None:
    """실수의 끝자리가 어긋나도 거짓 부족 경고와 남는 예약이 없다."""
    stack = await boot(fund=True)
    price = 33.337
    order_id, placed = await buy(stack, price)
    cumulatives = [0.1, 0.3, 0.7, 1.9, LOT if closed_by == "full" else 7.3]
    for cumulative in cumulatives:
        await stack.fill(placed, cumulative, price)
    if closed_by == "cancel":
        await cancelled(stack, order_id)
    assert await stack.publisher.catch_up_once() == len(cumulatives)
    assert "market_order_reserve_shortfall" not in caplog.text
    assert_ended(stack, round(cumulatives[-1] * price * (1 + BUY_RATE), 4))


async def test_the_share_counts_only_the_unsettled_buys_of_the_order(
    boot: Boot,
) -> None:
    """다른 주문, 매도, 다른 계좌, 정산이 끝난 체결의 행은 세지 않는다."""
    stack = await boot(fund=True)
    order_id, _, cost = await partly_filled(stack)
    _, placed = await buy(stack, 1_000.0)
    await stack.fill(placed, FIRST, 1_000.0)
    done = make_fill_dedup_key(order_id, 5.0)

    async def row(number: float, **changed: Any) -> None:
        payload = {
            "account_id": ACCOUNT,
            "order_id": order_id,
            "side": "buy",
            "quantity": 1.0,
            "price": 7.0,
            "commission": 1.0,
            "fill_dedup_key": make_fill_dedup_key(order_id, number),
            **changed,
        }
        await stack.outbox.enqueue(
            fill_dedup_key=payload["fill_dedup_key"], payload=payload
        )

    async with stack.db.transaction():
        await row(5.0)
        await stack.db.execute(
            "INSERT INTO treasury_fill_dedup (fill_dedup_key) VALUES (?)", (done,)
        )
        await row(6.0, side="sell")
        await row(7.0, account_id="other")
    async with stack.db.transaction():
        assert await stack.treasury._awaiting_cost(order_id) == cost
        await row(8.0)
    async with stack.db.transaction():
        assert await stack.treasury._awaiting_cost(order_id) == cost + 8.0


async def test_a_row_that_waited_for_days_still_holds_its_share(boot: Boot) -> None:
    """발행이 오래 막힌 뒤에 취소돼도 체결분은 풀리지 않는다."""
    stack = await boot(fund=True)
    order_id, _, cost = await partly_filled(stack)
    await stack.db.execute(
        "UPDATE fill_outbox SET created_at = datetime('now', '-400 days')"
    )
    await cancelled(stack, order_id)
    assert_only_the_fills_are_held(stack, order_id, cost)


async def test_a_virtual_row_in_its_first_delivery_holds_its_share(boot: Boot) -> None:
    """첫 발행이 붙든 가상의 행도 정산되기 전에는 몫에 든다."""
    stack = await boot(VIRTUAL, fund=True)
    order_id = await unsettled(stack)
    before = funds(stack)
    [row] = await stack.outbox.fetch_unpublished()
    with stack.outbox.held(row["fill_dedup_key"]):
        await stack.treasury.release_reservation(BOT, order_id)
    assert funds(stack) == before
    assert set(stack.treasury.get_reservations(BOT)) == {order_id}


async def test_a_settled_row_waiting_for_its_mark_holds_nothing(boot: Boot) -> None:
    """정산은 끝났고 발행됨의 표시만 남은 체결의 몫은 취소가 붙들지 않는다."""
    stack = await boot(fund=True)
    order_id, _, cost = await partly_filled(stack)
    [row] = await stack.outbox.fetch_unpublished()
    await stack.publisher._publish_row(row)
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED - cost, cost)
    await cancelled(stack, order_id)
    assert funds(stack) == (ALLOCATED - cost, 0.0, cost)
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, cost)


async def test_a_broken_row_stops_only_the_release_of_its_own_order(
    boot: Boot,
) -> None:
    """읽지 못하는 행은 그 주문의 해제만 막고, 그 해제는 아무것도 풀지 않는다."""
    stack = await boot(fund=True)
    order_id, _ = await buy(stack)
    broken, _ = await buy(stack, 1_000.0)
    await add_rows(stack, broken, f"{order_id}:1", f"a:{order_id}")
    before = funds(stack)
    with pytest.raises(InvalidAccountIdError):
        await stack.treasury.release_reservation(BOT, broken)
    assert funds(stack) == before
    await cancelled(stack, order_id)
    assert set(stack.treasury.get_reservations(BOT)) == {broken}
    assert funds(stack)[1] == round(LOT * 1_000.0 * 1.00015, 4)


async def test_a_reservation_without_a_budget_is_dropped_whole(boot: Boot) -> None:
    """예산이 없는 봇의 체결은 정산되지 않으므로, 그 항목은 몫을 남기지 않고 지운다."""
    stack = await boot(fund=True)
    order_id, _, _ = await partly_filled(stack)
    del stack.treasury._budgets[BOT]
    await cancelled(stack, order_id)
    assert stack.treasury.get_reservations(BOT) == {}
    assert stack.treasury._released == set()
    assert count(stack.path, "treasury_reservations") == 0


# ── 발행이나 정산이나 저장이 실패하면 ──


async def test_a_cancelled_fill_that_never_publishes_stays_held(boot: Boot) -> None:
    """발행이 늘 실패하면 체결분만 묶이고 정지, 종료, 재기동이 풀지 않는다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, _, cost = await partly_filled(stack)
    never_publishes(stack, order_id)
    for _ in range(2):
        await within(manager.stop_bot(BOT))
        assert await stack.publisher.catch_up_once() == 0
        await stack.treasury._release_expired_reservations()
        assert_only_the_fills_are_held(stack, order_id, cost)
        await manager.start_bot(BOT)
    await within(_shutdown(stack.services()))
    stack = await boot()
    never_publishes(stack, order_id)
    assert await stack.publisher.catch_up_once() == 0
    manager = await stack.manage()
    await within(manager.stop_bot(BOT))
    assert_only_the_fills_are_held(stack, order_id, cost)
    assert released(stack) == []


@pytest.mark.parametrize("broken", ["{", "{}", "[]", "lookup"])
async def test_a_settlement_that_cannot_read_the_other_fill_keeps_the_rest(
    boot: Boot, caplog: pytest.LogCaptureFixture, broken: str
) -> None:
    """자기 정산은 끝나 지출에 들고, 다른 몫은 알 수 없으므로 남은 예약을 모두 둔다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, placed = await buy(stack)
    await stack.fill(placed, FIRST, PRICE)
    await stack.fill(placed, LOT, PRICE)
    rows = await stack.outbox.fetch_unpublished()
    if broken == "lookup":
        stack.outbox.unpublished_fills = _lookup_down  # type: ignore[method-assign]
        await settle_one(stack)
    else:
        await stack.db.execute(
            "UPDATE fill_outbox SET payload = ? WHERE id = ?", (broken, rows[1]["id"])
        )
        assert await stack.publisher.catch_up_once() == 1
    kept = (ALLOCATED - RESERVED, RESERVED - A_COST, A_COST)
    assert funds(stack) == kept
    assert stack.treasury.get_reservations(BOT) == {
        order_id: pytest.approx(RESERVED - A_COST)
    }
    [warned] = [
        r for r in caplog.records if "다른 체결을 읽지 못했다" in r.getMessage()
    ]
    assert (warned.levelname, order_id in warned.getMessage()) == ("WARNING", True)
    await within(manager.stop_bot(BOT))
    assert funds(stack) == kept


async def _lookup_down(_: str) -> Any:
    raise DatabaseError("읽기 실패")


@pytest.mark.parametrize("freed_by", ["stop", "shutdown", "expiry", "delete"])
async def test_a_failed_lookup_in_the_last_settlement_is_freed_by(
    boot: Boot, freed_by: str
) -> None:
    """마지막 정산의 조회가 한 번 실패하면 남은 예약은 다음의 푸는 길이 푼다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    treasury = stack.treasury
    order_id, placed = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    await stack.fill(placed, FIRST, PRICE)
    read = stack.outbox.unpublished_fills
    stack.outbox.unpublished_fills = _lookup_down  # type: ignore[method-assign]
    assert await stack.publisher.catch_up_once() == 1
    stack.outbox.unpublished_fills = read  # type: ignore[method-assign]
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED - A_COST, A_COST)
    if freed_by == "stop":
        await within(manager.stop_bot(BOT))
    elif freed_by == "shutdown":
        await within(_shutdown(stack.services()))
    elif freed_by == "expiry":
        await treasury._release_expired_reservations()
    else:
        await within(manager.delete_bot(BOT))
        assert treasury.get_budget(BOT) is None
        assert treasury.get_reservations(BOT) == {}
        return
    assert_ended(stack, A_COST)


async def test_a_broken_row_holds_the_whole_reservation_and_stops_the_delete(
    boot: Boot,
) -> None:
    """행이 깨진 주문은 취소와 정지와 만료의 회수도, 실전의 삭제도 풀지 않는다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, _, _ = await partly_filled(stack)
    await stack.db.execute("UPDATE fill_outbox SET payload = '{'")
    held = (ALLOCATED - RESERVED, RESERVED, 0.0)
    await within(manager.stop_bot(BOT))
    assert await _status(stack, order_id) == "cancelled"
    assert funds(stack) == held
    assert await stack.publisher.catch_up_once() == 0
    await stack.treasury._release_expired_reservations()
    await stack.treasury.reclaim_bot_reservations(BOT)
    assert funds(stack) == held
    unallocated = stack.treasury.unallocated
    with pytest.raises(BotStateConflict, match="다시 삭제하세요"):
        await within(manager.delete_bot(BOT))
    assert funds(stack) == held
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
    assert stack.treasury.unallocated == unallocated


async def _broken(*_: Any) -> None:
    raise RuntimeError("저장 실패")


async def settle_and_fail(stack: Stack) -> None:
    """맨 앞 체결을 발행하지만 그 정산의 저장이 실패한다."""
    persist = stack.treasury._persist_fill_settlement
    stack.treasury._persist_fill_settlement = _broken  # type: ignore[method-assign]
    try:
        await settle_one(stack)
    finally:
        stack.treasury._persist_fill_settlement = persist  # type: ignore[method-assign]


@pytest.mark.parametrize(
    "freed_by", ["last settlement", "cancel", "fail", "expiry", "delete"]
)
async def test_a_fill_whose_settlement_failed_is_freed_by(
    boot: Boot, freed_by: str
) -> None:
    """발행됐지만 정산이 실패한 체결의 예약은 남고, 푸는 길마다 다시 쓸 돈이 된다."""
    stack = await boot(fund=True)
    order_id, placed, _ = await partly_filled(stack)
    await settle_and_fail(stack)
    assert await stack.publisher.catch_up_once() == 0
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    treasury, spent = stack.treasury, 0.0
    if freed_by == "last settlement":
        await stack.fill(placed, LOT, PRICE)
        assert await stack.publisher.catch_up_once() == 1
        spent = (LOT - FIRST) * COST
    elif freed_by == "cancel":
        await cancelled(stack, order_id)
    elif freed_by == "fail":
        await stack.bus.publish(
            OrderFailedEvent(account_id=ACCOUNT, order_id=order_id, bot_id=BOT)
        )
    elif freed_by == "expiry":
        await stack.tracker.mark_terminal(order_id, "expired")
        await treasury._release_expired_reservations()
    else:
        unallocated = treasury.unallocated
        assert await treasury.release_budget(BOT) == ALLOCATED
        assert treasury.unallocated == pytest.approx(unallocated + ALLOCATED)
        assert treasury.get_reservations(BOT) == {}
        return
    assert funds(stack) == (ALLOCATED - spent, 0.0, spent)
    assert treasury.get_reservations(BOT) == {}


async def test_a_cancel_that_could_not_be_saved_is_finished_by_the_settlement(
    boot: Boot,
) -> None:
    """취소의 저장이 실패하면 예약이 그대로 남고, 정산이 미체결분까지 푼다."""
    stack = await boot(fund=True)
    order_id, _, cost = await partly_filled(stack)
    save = stack.treasury._save_budget
    stack.treasury._save_budget = _broken  # type: ignore[method-assign]
    await cancelled(stack, order_id)
    stack.treasury._save_budget = save  # type: ignore[method-assign]
    assert await _status(stack, order_id) == "cancelled"
    assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
    assert stack.treasury._released == set()
    assert stack.treasury.get_reservations(BOT) == pytest.approx({order_id: RESERVED})
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, cost)


# ── 표지는 예약의 항목과 함께 있다 ──


async def marked(stack: Stack, fills: int = 1) -> tuple[str, float]:
    """해제가 체결분을 남겼고 추적기는 아직 종결로 적지 않은 매수."""
    order_id, _, cost = await partly_filled(stack, fills)
    await stack.treasury.release_reservation(BOT, order_id)
    assert stack.treasury._released == {order_id}
    assert_only_the_fills_are_held(stack, order_id, cost)
    return order_id, cost


@pytest.mark.parametrize("by", ["settlement", "release", "stop", "delete", "reload"])
async def test_the_mark_leaves_with_the_reservation(boot: Boot, by: str) -> None:
    stack = await boot(fund=True)
    order_id, cost = await marked(stack)
    treasury = stack.treasury
    if by == "settlement":
        assert await stack.publisher.catch_up_once() == 1
    elif by == "reload":
        await treasury.load_from_db()
        assert treasury.get_reservations(BOT) == pytest.approx({order_id: cost})
    elif by == "delete":
        await treasury.release_budget(BOT)
    else:
        await settle_and_fail(stack)
        assert treasury._released == {order_id}
        await stack.tracker.mark_terminal(order_id, "cancelled")
        if by == "release":
            await treasury.release_reservation(BOT, order_id)
        else:
            await treasury.reclaim_bot_reservations(BOT)
    assert treasury._released == set()
    if by != "reload":
        assert treasury.get_reservations(BOT) == {}


async def test_the_mark_of_a_virtual_buy_leaves_with_its_settlement(
    boot: Boot,
) -> None:
    """추적 기록이 없는 가상 매수도 실패의 해제가 체결분을 남기고 정산이 지운다."""
    stack = await boot(VIRTUAL, fund=True)
    order_id = await unsettled(stack)
    await stack.bus.publish(
        OrderFailedEvent(account_id=ACCOUNT, order_id=order_id, bot_id=BOT)
    )
    assert set(stack.treasury.get_reservations(BOT)) == {order_id}
    assert stack.treasury._released == {order_id}
    assert await stack.publisher.catch_up_once() == 1
    assert_ended(stack, COST)


@pytest.mark.parametrize("by", ["settlement", "release", "stop"])
async def test_a_failed_save_puts_the_mark_back(boot: Boot, by: str) -> None:
    """되돌림이 표지까지 되돌려, 추적기가 아직 열렸다는 주문도 다음 정산이 닫는다."""
    stack = await boot(fund=True)
    order_id, cost = await marked(stack, 2)
    treasury = stack.treasury
    await settle_and_fail(stack)
    if by != "settlement":
        persist = treasury._persist_reservation
        treasury._persist_reservation = _broken  # type: ignore[method-assign]
        if by == "stop":
            stack.outbox.unpublished_order_ids = _no_rows  # type: ignore[method-assign]
            stack.tracker.get = _no_record  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            if by == "release":
                await treasury.release_reservation(BOT, order_id)
            else:
                await treasury.reclaim_bot_reservations(BOT)
        treasury._persist_reservation = persist  # type: ignore[method-assign]
        stack.tracker.__dict__.pop("get", None)
    assert treasury._released == {order_id}
    assert_only_the_fills_are_held(stack, order_id, cost)
    await settle_one(stack)
    assert treasury._released == set()
    assert treasury.get_reservations(BOT) == {}
    assert funds(stack) == (ALLOCATED - (cost - A_COST), 0.0, cost - A_COST)


async def _no_rows() -> list[str]:
    return []


async def _no_record(_: str) -> None:
    return None


async def test_a_settlement_between_the_release_and_the_terminal_mark_ends_the_order(
    boot: Boot,
) -> None:
    """추적기가 종결로 적기 전에 정산돼도 0원의 항목이 남지 않는다."""
    stack = await boot(fund=True)
    order_id, cost = await marked(stack)
    assert await _status(stack, order_id) == "partially_filled"
    assert await stack.publisher.catch_up_once() == 1
    await stack.tracker.mark_terminal(order_id, "cancelled")
    assert_ended(stack, cost)


# ── 마지막 기다림 뒤의 값 ──


async def test_a_stop_frees_what_is_left_when_it_gets_the_lock(boot: Boot) -> None:
    """회수가 쓰기 잠금을 기다리는 사이에 줄어든 예약은 줄어든 만큼만 풀고 적는다."""
    stack = await boot(fund=True)
    treasury = stack.treasury
    for order_id in ("gone", "less", "same"):
        assert await treasury.reserve_for_order(BOT, order_id, 3_000.0)
    async with stack.db.transaction():
        stop = asyncio.create_task(treasury.reclaim_bot_reservations(BOT))
        await until(lambda: stack.db._write_lock._waiters, "회수가 잠금을 기다린다")
        budget = treasury.get_budget(BOT)
        assert budget is not None
        budget.reserved -= 5_000.0
        budget.spent += 5_000.0
        del treasury._reservations["gone"]
        treasury._reservations["less"] = (BOT, 1_000.0)
        await treasury._save_budget(budget)
        await treasury._persist_reservation("gone")
        await treasury._persist_reservation("less")
    await within(stop)
    assert funds(stack) == (ALLOCATED - 5_000.0, 0.0, 5_000.0)
    assert released(stack) == [(4_000.0, "2건 예약 해제, 0건 유지(열린 주문)")]


@pytest.mark.parametrize("by", ["stop", "expiry"])
async def test_a_reclaim_overlapping_a_release_frees_and_records_nothing_twice(
    boot: Boot, caplog: pytest.LogCaptureFixture, by: str
) -> None:
    """앞의 해제가 다 푼 예약은 잠금을 기다린 회수가 풀지도, 풀었다고 적지도 않는다."""
    stack = await boot(fund=True)
    order_id, _ = await buy(stack)
    await stack.tracker.mark_terminal(order_id, "expired")
    treasury = stack.treasury
    async with stack.db.transaction():
        first = asyncio.create_task(treasury.release_reservation(BOT, order_id))
        await until(lambda: stack.db._write_lock._waiters, "해제가 잠금을 기다린다")
        second = asyncio.create_task(
            treasury.reclaim_bot_reservations(BOT)
            if by == "stop"
            else treasury._release_expired_reservations()
        )
        await until(lambda: len(stack.db._write_lock._waiters or ()) == 2, "회수도")
    with caplog.at_level(logging.INFO, logger="ante.treasury.treasury"):
        assert await within(first) == pytest.approx(RESERVED)
        await within(second)
    assert released(stack) == []
    assert [m for m in caplog.messages if "예약 회수" in m or "예약 해제" in m] == []
    assert_ended(stack, 0.0)


# ── 취소는 드레인을 기다리지 않는다 ──


@pytest.mark.parametrize("how", ["stop", "suspend", "shutdown"])
async def test_a_stop_that_cancels_ends_while_the_delivery_is_stuck(
    boot: Boot, how: str
) -> None:
    """체결의 구독자가 멈춰 있어도 취소가 있는 정지가 끝난다. 종료는 취소하지 않는다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    order_id, _, cost = await partly_filled(stack)
    hold = Hold()
    hold.close()

    async def stuck(_: Any) -> None:
        await hold.pass_by()

    stack.bus.subscribe(OrderFilledEvent, stuck, priority=1_000)
    await stack.publisher.start()
    stack.publisher.notify()
    try:
        await until(lambda: hold.seen, "드레인이 구독자를 기다린다")
        if how == "stop":
            await within(manager.stop_bot(BOT))
        elif how == "suspend":
            await within(suspend(stack))
        else:
            await within(_shutdown(stack.services()))
        assert not hold.gate.is_set()
        if how == "shutdown":
            assert funds(stack) == (ALLOCATED - RESERVED, RESERVED, 0.0)
        else:
            assert len(stack.broker.cancelled) == 1
            assert_only_the_fills_are_held(stack, order_id, cost)
    finally:
        hold.open()
    if how == "shutdown":
        stack = await boot()
        await cancelled(stack, order_id)
        assert await stack.publisher.catch_up_once() == 1
    await until(lambda: not stack.treasury.get_reservations(BOT), "정산됐다")
    await until(lambda: not stack.publisher._drain_lock.locked(), "드레인이 끝났다")
    assert_ended(stack, cost)


@pytest.mark.parametrize(("fills", "reads"), [(0, 1), (1, 2), (2, 2)])
async def test_a_release_adds_at_most_two_reads(
    boot: Boot, fills: int, reads: int
) -> None:
    """취소 하나가 더 읽는 것은 발행 대기 한 번과, 체결이 있으면 멱등 표 한 번이다."""
    stack = await boot(fund=True)
    if fills:
        order_id, _, _ = await partly_filled(stack, fills)
    else:
        order_id, _ = await buy(stack)
    seen: list[str] = []
    for name in ("fetch_all", "fetch_one", "execute_fetch_all", "execute_fetch_one"):
        setattr(stack.db, name, _counted(getattr(stack.db, name), seen))
    await stack.treasury.release_reservation(BOT, order_id)
    assert len(seen) == reads


def _counted(call: Callable[..., Any], seen: list[str]) -> Callable[..., Any]:
    async def counted(sql: str, *args: Any) -> Any:
        seen.append(sql)
        return await call(sql, *args)

    return counted
