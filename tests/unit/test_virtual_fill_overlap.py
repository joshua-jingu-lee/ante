"""예산의 저장이 봇의 정지나 서버의 종료와 겹쳐도 예산의 등식이 선다 (#3781)."""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from ante.eventbus.events import (
    AccountSuspendedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderFilledEvent,
)
from ante.main import _shutdown
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._bot_supervisor_fakes import ParkedClock
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    BOT,
    LIVE,
    RECORDING,
    RESERVING,
    SETTLING,
    SYMBOL,
    VIRTUAL,
    WAIT_SECONDS,
    Held,
    Probe,
    Site,
    Stack,
    copy_files,
    count,
    signal,
    within,
)

Boot = Callable[..., Awaitable[Stack]]


@pytest.fixture
async def boot(tmp_path: Path) -> AsyncIterator[Boot]:
    """폴더마다의 ``ledger.db`` 에 서비스를 올린다. 열린 채 남은 것은 끝에 닫는다."""
    opened: list[Stack] = []

    async def start(mode: str = VIRTUAL, folder: str = "a", **options: Any) -> Stack:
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


# ── 환수와 겹친 정산 ──


def bought(order_id: str = "o1") -> OrderFilledEvent:
    return OrderFilledEvent(
        account_id=ACCOUNT,
        order_id=order_id,
        bot_id=BOT,
        strategy_id="s1",
        side="buy",
        symbol=SYMBOL,
        quantity=1.0,
        price=1_000.0,
        fill_dedup_key=f"{order_id}:1.0",
    )


async def after_ticks(ticks: int, work: Coroutine[Any, Any, Any]) -> None:
    for _ in range(ticks):
        await asyncio.sleep(0)
    await work


@pytest.mark.parametrize("first", ["settle", "refund"])
async def test_settling_never_brings_back_a_refunded_budget(
    boot: Boot, first: str
) -> None:
    """정산과 환수가 어느 간격으로 겹쳐도 환수된 봇의 예산이 되살아나지 않는다."""
    revived = []
    for ticks in range(13):
        stack = await boot(folder=f"{first}{ticks}", fund=True)
        settle = stack.bus.publish(bought())
        refund = stack.treasury.release_budget(BOT)
        pair = (settle, refund) if first == "settle" else (refund, settle)
        await within(asyncio.gather(pair[0], after_ticks(ticks, pair[1])))
        rows = count(stack.path, "bot_budgets")
        if rows or stack.treasury.get_budget(BOT) is not None:
            revived.append((ticks, rows))
        await stack.close()
    assert revived == []


async def test_a_fill_of_a_bot_without_a_budget_does_not_wait(boot: Boot) -> None:
    """예산이 없는 봇의 체결은 차례를 넘기지 않고 지나간다."""
    stack = await boot()
    settling = stack.treasury._on_order_filled(bought())
    with pytest.raises(StopIteration):
        settling.send(None)


# ── 기다림의 자리마다: 취소와 강제 종료 ──

LEGS = [
    (VIRTUAL, "order", "buy", (RESERVING, RECORDING, SETTLING)),
    (VIRTUAL, "order", "sell", (RECORDING, SETTLING)),
    (LIVE, "order", "buy", (RESERVING,)),
    (LIVE, "order", "sell", ()),
    (LIVE, "cancel", "buy", (RESERVING,)),
    (LIVE, "fill", "buy", (RECORDING,)),
    (LIVE, "fill", "sell", (RECORDING,)),
    (LIVE, "settle", "buy", (SETTLING,)),
    (LIVE, "settle", "sell", (SETTLING,)),
]
"배선, 끊는 사슬(주문, 취소, 체결의 반영, 재전달의 드레인), 방향, 지나야 하는 저장."

each_leg = pytest.mark.parametrize(
    ("mode", "chain", "side", "saves"),
    LEGS,
    ids=["-".join(leg[:3]) for leg in LEGS],
)


def chain_of(stack: Stack, chain: str, side: str) -> Coroutine[Any, Any, Any]:
    """끊을 사슬. 주문의 사슬은 검증된 주문에서 시작해 예약의 자리를 지난다."""
    if chain == "order":
        return stack.bus.publish(stack.validated("o1", side, 70_000.0))
    if chain == "cancel":
        return stack.bus.publish(cancel_request("o1"))
    if chain == "fill":
        return stack.fill_open()
    return stack.publisher.catch_up_once()


async def prepare(boot: Boot, mode: str, chain: str, side: str) -> Path:
    """그 사슬의 바로 앞까지 온 DB 파일."""
    stack = await boot(mode, "before", fund=True)
    if side == "sell":
        await stack.bus.publish(stack.validated("o0", "buy", 60_000.0))
        await stack.fill_open()
        await stack.publisher.catch_up_once()
    if chain != "order":
        await stack.bus.publish(stack.validated("o1", side, 70_000.0))
    if chain == "settle":
        await stack.fill_open()
    await stack.close()
    return stack.path


def cancel_request(order_id: str) -> OrderCancelEvent:
    return OrderCancelEvent(
        account_id=ACCOUNT,
        order_id=order_id,
        bot_id=BOT,
        strategy_id="s1",
        reason="test",
    )


async def finish(stack: Stack, chain: str = "") -> None:
    """남은 체결의 관측(취소한 주문은 빼고)과 재전달, 봇의 정지의 회수."""
    if chain != "cancel":
        await stack.fill_open()
    await stack.publisher.catch_up_once()
    await stack.treasury.reclaim_bot_reservations(BOT)


async def restarted(boot: Boot, mode: str, folder: str, chain: str = "") -> list[str]:
    """그 DB로 다시 기동하고 정지한 뒤 서지 않는 것."""
    stack = await boot(mode, folder)
    try:
        await finish(stack, chain)
        return stack.problems()
    finally:
        await stack.close()


def uncovered(order_id: str) -> str:
    """취소가 접수됐고 추적기의 종결 표기 전에 끊긴 주문에 남는 판정의 한 줄.

    예약을 푸는 일과 종결 표기가 따로 저장된다. 가용은 맞고 추적기의 상태만 늦다.
    """
    return f"R8 {ACCOUNT}/{BOT}/{order_id}: 예약 없음 != 예약 있음"


async def cut(
    boot: Boot, folder: str, leg: tuple[str, str, str], at: int, *, stays: bool
) -> tuple[list[str], list[str]]:
    """``at`` 번째 자리에서 끊은 뒤 끝까지 가서 서지 않는 것과, 접수된 취소.

    ``stays`` 면 서버가 떠 있어 재전달과 다음 주문의 저장이 오고, 아니면 정지의 회수
    뒤에 곧 종료한다. 접수된 취소는 끊긴 그 기동의 증권사가 받은 것이다.
    """
    mode, chain, side = leg
    stack = await boot(mode, folder)
    found: list[str] = []
    try:
        await Probe(stack.watch, cut_at=at).run(chain_of(stack, chain, side))
        await stack.treasury.reclaim_bot_reservations(BOT)
        if stays:
            await finish(stack, chain)
            assert await stack.treasury.reserve_for_order(BOT, "next", 1_000.0)
            await stack.treasury.release_reservation(BOT, "next")
            found += stack.problems()
    finally:
        await stack.close()
    after = await restarted(boot, mode, folder, chain)
    found += [f"재기동 뒤 {problem}" for problem in after]
    return found, stack.broker.cancelled


def assert_passes(sites: list[Site], saves: tuple[frozenset[str], ...]) -> None:
    """센 자리가 있고 그 가운데 저장마다의 COMMIT이 있다."""
    assert sites
    missing = [
        set(tables)
        for tables in saves
        if not any(site.commit and tables <= site.tables for site in sites)
    ]
    assert missing == []


def assert_late(late: dict[Any, int], chain: str) -> None:
    """``uncovered`` 를 받은 자리마다 그때까지 접수된 취소가 하나다.

    취소의 사슬에는 그런 자리가 있어야 한다.
    """
    assert {at: count for at, count in late.items() if count != 1} == {}
    assert bool(late) == (chain == "cancel")


@each_leg
async def test_budget_adds_up_after_a_cut_at_any_wait(
    boot: Boot,
    tmp_path: Path,
    mode: str,
    chain: str,
    side: str,
    saves: tuple[frozenset[str], ...],
) -> None:
    """사슬이 기다리는 자리마다 취소해도 예산과 거래와 보유의 등식이 선다.

    취소의 사슬에서만, 취소가 접수된 뒤의 자리에서 그 주문의 ``uncovered`` 를 받는다.
    판정마다 그 한 줄뿐이어야 한다.
    """
    before = await prepare(boot, mode, chain, side)
    copy_files(before, tmp_path / "whole")
    stack = await boot(mode, "whole")
    probe = Probe(stack.watch)
    await probe.run(chain_of(stack, chain, side))
    await finish(stack, chain)
    assert stack.problems() == []
    await stack.close()
    assert_passes(probe.sites, saves)

    broken, late = {}, {}
    for at in range(1, len(probe.sites) + 1):
        for stays in (True, False):
            folder = f"{at}{stays}"
            copy_files(before, tmp_path / folder)
            leg = (mode, chain, side)
            found, cancelled = await cut(boot, folder, leg, at, stays=stays)
            line = uncovered("o1")
            known = [line] * stays + [f"재기동 뒤 {line}"]
            if chain == "cancel" and found == known:
                late[(at, stays)] = len(cancelled)
            elif found:
                broken[(at, stays)] = found
    places = len({at for at, _ in broken})
    assert broken == {}, f"자리 {len(probe.sites)} 가운데 {places}"
    assert_late(late, chain)


@each_leg
async def test_budget_adds_up_after_a_kill_at_any_wait(
    boot: Boot,
    tmp_path: Path,
    mode: str,
    chain: str,
    side: str,
    saves: tuple[frozenset[str], ...],
) -> None:
    """사슬이 기다리는 자리마다 프로세스가 죽어도 다음 기동 뒤 등식이 선다.

    취소의 사슬에서 받는 것은 취소하는 테스트와 같다. 실전의 주문의 사슬은 적은 뒤
    추적 기록이 생기기 앞에 죽으면 끝을 모르는 제출의 행이 남는다(#2998).
    """
    before = await prepare(boot, mode, chain, side)
    copy_files(before, tmp_path / "whole")
    stack = await boot(mode, "whole")
    cancelled = {}

    def snapshot(at: int) -> None:
        copy_files(stack.path, tmp_path / str(at))
        cancelled[at] = len(stack.broker.cancelled)

    probe = Probe(stack.watch, at_site=snapshot)
    await probe.run(chain_of(stack, chain, side))
    await stack.close()
    assert_passes(probe.sites, saves)

    broken, late, unknown = {}, {}, []
    for at in range(1, len(probe.sites) + 1):
        found = await restarted(boot, mode, str(at), chain)
        if chain == "cancel" and found == [uncovered("o1")]:
            late[at] = cancelled[at]
        elif chain == "order" and found == [f"R10 {ACCOUNT}/{BOT}/o1: 모름 != 끝남"]:
            unknown.append(at)
        elif found:
            broken[at] = found
    assert broken == {}, f"자리 {len(probe.sites)} 가운데 {len(broken)}"
    assert_late(late, chain)
    assert bool(unknown) is ((mode, chain) == (LIVE, "order"))
    assert unknown == list(range(min(unknown, default=0), max(unknown, default=-1) + 1))


# ── 정지의 길마다: 실제 봇 관리자와 서버의 종료 ──


async def cut_by(
    held: Held, stopping: Coroutine[Any, Any, Any], task: asyncio.Task[Any]
) -> None:
    """붙든 저장을 기다리는 ``task`` 를 ``stopping`` 이 취소한 뒤 저장을 놓는다."""
    await within(held.entered.wait())
    stop = asyncio.ensure_future(stopping)
    try:
        await until(lambda: task.cancelling() or task.done(), "정지가 취소를 냈다")
        assert not stop.done()
    finally:
        held.release()
        await within(stop)


def assert_quiet(caplog: pytest.LogCaptureFixture) -> None:
    """미뤄진 취소가 오류나 트레이스백으로 남지 않는다."""
    gc.collect()
    loud = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.ERROR or record.exc_info
    ]
    assert loud == []


async def suspend(stack: Stack) -> None:
    await stack.bus.publish(AccountSuspendedEvent(account_id=ACCOUNT, reason="test"))
    assert stack.manager is not None
    manager = stack.manager
    await until(
        lambda: not manager._settling and not manager._suspension_cleanups,
        "계좌의 정리가 끝났다",
    )


def stopping_by(stack: Stack, how: str) -> Coroutine[Any, Any, Any]:
    assert stack.manager is not None
    if how == "stop":
        return stack.manager.stop_bot(BOT)
    if how == "suspend":
        return suspend(stack)
    if how == "delete":
        return stack.manager.delete_bot(BOT)
    return _shutdown(stack.services())


@pytest.mark.parametrize("saving", [RECORDING, SETTLING], ids=["fill", "settlement"])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("how", ["stop", "suspend", "delete", "shutdown"])
async def test_virtual_fill_overlapping_a_stop_adds_up(
    boot: Boot,
    caplog: pytest.LogCaptureFixture,
    how: str,
    side: str,
    saving: frozenset[str],
) -> None:
    """가상 체결의 저장이 정지의 길 하나와 겹쳐도 예산의 등식이 선다."""
    stack = await boot(fund=True)
    if side == "sell":
        await stack.order("buy", 60_000.0)
    await stack.publisher.start()
    await stack.manage()
    held = stack.watch.hold(saving)
    stack.desk.signals = [signal(side, 70_000.0)]
    stack.desk.gate.set()
    task = stack.run_task()
    await cut_by(held, stopping_by(stack, how), task)
    assert task.cancelled()
    assert "bot_" not in "".join(name for _, name in stack.desk.fills)
    if how != "shutdown":
        await until(
            lambda: not count(stack.path, "fill_outbox WHERE published = 0"),
            "끊긴 체결이 재전달됐다",
        )
        assert stack.problems() == []
        await within(_shutdown(stack.services()))
    assert count(stack.path, "trades WHERE side = 'sell'") == (side == "sell")
    assert count(stack.path, "bot_budgets") == (how != "delete")
    assert await restarted(boot, VIRTUAL, "a") == []
    assert_quiet(caplog)


async def test_stop_waits_for_the_save_and_not_for_the_strategy(boot: Boot) -> None:
    """정지는 진행 중인 저장 하나만 기다린다 — 그 뒤의 전략의 콜백은 돌지 않는다."""
    stack = await boot(fund=True)
    manager = await stack.manage()
    held = stack.watch.hold(SETTLING)
    stack.desk.signals = [signal("buy", 70_000.0)]
    stack.desk.gate.set()
    task = stack.run_task()
    await within(held.entered.wait())
    stop = asyncio.ensure_future(manager.stop_bot(BOT))
    await until(task.cancelling, "정지가 취소를 냈다")
    held.release()
    await within(stop)
    assert task.cancelled()
    assert stack.desk.fills == []
    assert stack.outbox._held == set()
    assert await stack.publisher.catch_up_once() == 1
    assert [key.endswith(":1.0") for key, _ in stack.desk.fills] == [True]
    assert stack.problems() == []


@pytest.mark.deadline_fact("step", "저장이 멈춘 실행을 단계의 기한이 버린다")
async def test_a_stuck_save_does_not_hold_the_stop_past_its_deadline(
    boot: Boot,
) -> None:
    """저장이 멈추면 정지는 단계의 기한에 답하고, 늦게 끝난 저장도 등식을 지킨다."""
    clock = ParkedClock()
    stack = await boot(fund=True)
    manager = await stack.manage(sleep=clock.sleep)
    held = stack.watch.hold(RECORDING)
    stack.desk.signals = [signal("buy", 70_000.0)]
    stack.desk.gate.set()
    task = stack.run_task()
    await within(held.entered.wait())
    stop = asyncio.ensure_future(manager.stop_bot(BOT))
    await until(task.cancelling, "정지가 취소를 냈다")

    def answered() -> bool:
        clock.wake_including_deadlines()
        return stop.done()

    await until(answered, "정지가 기한에 답했다")
    assert not held.gate.is_set()
    assert not task.done()
    held.release()
    await until(task.done, "버린 실행이 끝났다")
    assert task.cancelled()
    await until(lambda: not manager._executors[BOT].orphans, "버린 단계가 끝났다")
    assert await stack.publisher.catch_up_once() == 1
    assert stack.problems() == []


@pytest.mark.parametrize("other", [False, True], ids=["alone", "with_a_reservation"])
@pytest.mark.parametrize("kind", ["full", "partial", "sell"])
async def test_live_settlement_overlapping_a_shutdown_adds_up(
    boot: Boot, caplog: pytest.LogCaptureFixture, kind: str, other: bool
) -> None:
    """실전의 정산이 서버의 종료와 겹쳐도 예산의 등식이 선다."""
    stack = await boot(LIVE, fund=True)
    await stack.manage()
    if kind == "sell":
        await stack.fill(await stack.order("buy", 10_000.0, 10.0), 10.0, 10_000.0)
        await stack.publisher.catch_up_once()
    side = "sell" if kind == "sell" else "buy"
    placed = await stack.order(side, 10_000.0, 10.0)
    if other:
        assert await stack.treasury.reserve_for_order(BOT, "other", 1_000.0)
    await stack.publisher.start()
    held = stack.watch.hold(SETTLING)
    await stack.fill(placed, 4.0 if kind == "partial" else 10.0, 10_000.0)
    task = stack.publisher._task
    assert task is not None
    await cut_by(held, _shutdown(stack.services()), task)
    after = await boot(LIVE)
    await after.publisher.catch_up_once()
    await after.treasury.reclaim_bot_reservations(BOT)
    assert after.problems() == []
    assert_quiet(caplog)


@pytest.mark.parametrize("then", ["next_order", "shutdown", "other_reservation"])
async def test_reservation_overlapping_a_stop_adds_up(
    boot: Boot, caplog: pytest.LogCaptureFixture, then: str
) -> None:
    """예약의 저장이 봇의 정지나 서버의 종료와 겹쳐도 예산의 등식이 선다."""
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    await stack.publisher.start()
    if then == "other_reservation":
        assert await stack.treasury.reserve_for_order(BOT, "other", 1_000.0)
    held = stack.watch.hold(RESERVING)
    stack.desk.signals = [signal("buy", 50_000.0, 10.0)]
    stack.desk.gate.set()
    how = "shutdown" if then == "shutdown" else "stop"
    await cut_by(held, stopping_by(stack, how), stack.run_task())
    assert stack.broker.placed == []
    if how == "stop":
        assert stack.problems() == []
        if then == "next_order":
            await manager.start_bot(BOT)
            await stack.fill(await stack.order("buy", 1_000.0), 1.0, 1_000.0)
            await stack.publisher.catch_up_once()
            assert stack.problems() == []
        await within(_shutdown(stack.services()))
    assert await restarted(boot, LIVE, "a") == []
    assert_quiet(caplog)


async def test_releasing_a_reservation_overlapping_a_stop_adds_up(
    boot: Boot, caplog: pytest.LogCaptureFixture
) -> None:
    """전략의 취소가 낸 예약의 해제가 봇의 정지와 겹쳐도 예산의 등식이 선다.

    증권사가 첫 취소를 받았고 정지가 다시 낸 취소는 받지 않아 주문이 추적기에 열린 채
    남는다. 그 주문의 ``uncovered`` 한 줄만 받는다.
    """
    stack = await boot(LIVE, fund=True)
    manager = await stack.manage()
    await stack.publisher.start()
    placed = await stack.order("buy", 50_000.0, 10.0)
    [order_id] = stack.treasury.get_reservations(BOT)
    stack.broker.cancels = [True, False]
    held = stack.watch.hold(RESERVING)
    stack.desk.cancel = order_id
    stack.desk.gate.set()
    await cut_by(held, manager.stop_bot(BOT), stack.run_task())
    await manager.start_bot(BOT)
    await stack.fill(await stack.order("buy", 1_000.0), 1.0, 1_000.0)
    await stack.publisher.catch_up_once()
    assert stack.broker.cancelled == [placed]
    assert stack.problems() == [uncovered(order_id)]
    await within(_shutdown(stack.services()))
    after = await boot(LIVE)
    await after.publisher.catch_up_once()
    await after.treasury.reclaim_bot_reservations(BOT)
    assert after.problems() == [uncovered(order_id)]
    assert_quiet(caplog)


async def test_redelivery_overlapping_a_delete_leaves_no_budget(
    boot: Boot, caplog: pytest.LogCaptureFixture
) -> None:
    """끊긴 체결의 재전달이 봇의 삭제의 환수와 겹쳐도 예산이 되살아나지 않는다."""
    for ticks in range(8):
        stack = await boot(folder=str(ticks), fund=True)
        manager = await stack.manage()
        held = stack.watch.hold(RECORDING)
        stack.desk.signals = [signal("buy", 70_000.0)]
        stack.desk.gate.set()
        await cut_by(held, manager.stop_bot(BOT), stack.run_task())
        redelivery = refund_with_a_redelivery(stack, ticks)
        await within(manager.delete_bot(BOT))
        assert await within(redelivery) == 1
        assert count(stack.path, "bot_budgets") == 0
        assert stack.problems() == []
        await stack.close()
    assert_quiet(caplog)


def refund_with_a_redelivery(stack: Stack, ticks: int) -> asyncio.Future[int]:
    """환수가 재전달의 정산이 시작된 때에서 ``ticks`` 뒤에 돌게 한다."""
    treasury = stack.treasury
    release = treasury.release_budget
    arrived = asyncio.Event()
    result: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    stack.bus.subscribe(OrderFilledEvent, lambda _: arrived.set(), priority=1_000)

    async def redeliver() -> None:
        result.set_result(await stack.publisher.catch_up_once())

    async def overlapped(bot_id: str) -> float:
        redelivery = asyncio.create_task(redeliver())
        await within(arrived.wait())
        for _ in range(ticks):
            await asyncio.sleep(0)
        released = await release(bot_id)
        await within(redelivery)
        return released

    treasury.release_budget = overlapped  # type: ignore[method-assign]
    return result


# ── 한 스텝, 겹친 발행, 재전달의 후속 주문 ──


async def test_buying_with_the_proceeds_of_a_sale_in_one_step(boot: Boot) -> None:
    """한 스텝에서 매도한 대금으로 하는 매수가 받아들여진다."""
    stack = await boot(fund=True)
    await stack.order("buy", 900_000.0)
    await stack.manage()
    stack.desk.signals = [signal("sell", 900_000.0), signal("buy", 800_000.0)]
    stack.desk.gate.set()
    await until(lambda: len(stack.desk.fills) == 2, "두 주문이 체결됐다")
    await until(
        lambda: not count(stack.path, "fill_outbox WHERE published = 0"),
        "둘째 체결이 발행됨으로 적혔다",
    )
    assert count(stack.path, "trades WHERE side = 'buy'") == 2
    assert stack.problems() == []


async def test_a_second_delivery_of_the_same_fill_changes_nothing(boot: Boot) -> None:
    """같은 체결이 두 번 발행돼도 정산과 알림과 on_fill은 한 번이다."""
    stack = await boot(fund=True)
    await stack.manage()
    notices: list[str] = []
    stack.bus.subscribe(NotificationEvent, lambda e: notices.append(e.title))
    [order] = await delivered_twice(stack)
    assert [key for key, _ in stack.desk.fills] == [f"{order}:1.0"]
    assert sum("체결" in title for title in notices) == 1
    assert count(stack.path, "treasury_transactions WHERE transaction_type='fill'") == 1
    assert stack.problems() == []


async def delivered_twice(stack: Stack) -> list[str]:
    """한 번 체결하고 그 outbox 행을 퍼블리셔가 한 번 더 발행하게 한다."""
    orders: list[str] = []
    stack.bus.subscribe(OrderFilledEvent, lambda e: orders.append(e.order_id))
    await stack.order("buy", 70_000.0)
    await stack.db.execute("UPDATE fill_outbox SET published = 0")
    assert await stack.publisher.catch_up_once() == 1
    await hooks_done(stack.manager)
    assert len(orders) == 2
    return sorted(set(orders))


async def test_follow_up_of_a_redelivered_fill_goes_through(boot: Boot) -> None:
    """재전달의 on_fill이 낸 후속 가상 주문이 막히지 않고 체결된다."""
    stack = await boot(fund=True)
    await stack.manage()
    stack.desk.follow_ups = [signal("sell", 71_000.0)]
    held = stack.watch.hold(RECORDING)
    run = asyncio.create_task(stack.order("buy", 70_000.0))
    await within(held.entered.wait())
    run.cancel()
    held.release()
    await asyncio.wait({run}, timeout=WAIT_SECONDS)
    assert run.cancelled()
    await within(stack.publisher.catch_up_once())
    await hooks_done(stack.manager)
    assert len(stack.desk.fills) == 2
    assert count(stack.path, "trades") == 2
    assert stack.problems() == []


# ── 붙든 키와 드레인 ──


async def test_drain_passes_over_a_held_row_and_returns(boot: Boot) -> None:
    """붙든 행이 앞에 있어도 뒤의 행이 나가고, 다시 드레인해도 조회가 늘지 않는다."""
    stack = await boot(fund=True)
    sent: list[str] = []
    stack.bus.subscribe(OrderFilledEvent, lambda e: sent.append(e.fill_dedup_key))
    for key in ("held", "one", "two"):
        event = dict(account_id=ACCOUNT, order_id=key, bot_id="x", fill_dedup_key=key)
        await stack.outbox.enqueue(fill_dedup_key=key, payload=event)
    looks = 0
    fetch = stack.outbox.fetch_unpublished

    async def counted(limit: int = 100) -> list[dict[str, Any]]:
        nonlocal looks
        looks += 1
        assert looks < 10, "드레인이 끝나지 않는다"
        return await fetch(limit)

    stack.outbox.fetch_unpublished = counted  # type: ignore[method-assign]
    with stack.outbox.held("held"):
        assert await within(stack.publisher.catch_up_once()) == 2
        assert (sent, looks) == (["one", "two"], 2)
        assert await within(stack.publisher.catch_up_once()) == 0
        assert (sent, looks) == (["one", "two"], 3)
    assert await within(stack.publisher.catch_up_once()) == 1
    assert sent == ["one", "two", "held"]


async def test_first_delivery_is_always_the_one_in_place(boot: Boot) -> None:
    """기록과 발행 사이에 드레인이 돌아도 첫 발행은 주문을 낸 태스크의 것이다."""
    stack = await boot(fund=True)
    senders: list[Any] = []
    stack.bus.subscribe(
        OrderFilledEvent, lambda _: senders.append(asyncio.current_task())
    )
    publish = stack.applier.publish_direct
    drained: list[int] = []

    async def after_a_drain(event: OrderFilledEvent) -> None:
        assert count(stack.path, "fill_outbox WHERE published = 0") == 1
        drain = asyncio.create_task(stack.publisher.catch_up_once())
        drained.append(await within(drain))
        await publish(event)

    stack.applier.publish_direct = after_a_drain  # type: ignore[method-assign]
    await stack.order("buy", 70_000.0)
    assert drained == [0]
    assert senders == [asyncio.current_task()]
    assert stack.problems() == []


async def test_a_cut_delivery_lets_go_of_the_row_and_wakes_the_publisher(
    boot: Boot,
) -> None:
    """발행이 끊기면 붙든 것을 놓은 뒤 퍼블리셔를 깨우고, 그 행이 나간다."""
    stack = await boot(fund=True, drain_interval=3_600.0)
    await stack.publisher.start()
    state: list[set[str]] = []
    notify = stack.publisher.notify

    def noting() -> None:
        state.append(set(stack.outbox._held))
        notify()

    stack.publisher.notify = noting  # type: ignore[method-assign]
    held = stack.watch.hold(RECORDING)
    run = asyncio.create_task(stack.order("buy", 70_000.0))
    await within(held.entered.wait())
    assert len(stack.outbox._held) == 1
    run.cancel()
    held.release()
    await asyncio.wait({run}, timeout=WAIT_SECONDS)
    assert run.cancelled()
    await until(
        lambda: not count(stack.path, "fill_outbox WHERE published = 0"),
        "끊긴 체결이 재전달됐다",
    )
    assert state == [set()]
    assert stack.problems() == []
