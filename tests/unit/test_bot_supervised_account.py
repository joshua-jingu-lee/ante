"""관리자의 새 길에서 계좌의 정지와 재개가 감독자를 거친다 (#3611).

구독자는 그 계좌의 감독자마다 정지의 사건을 동기로 넣고 관리자가 소유한 뒤의 태스크를
띄운 뒤 곧바로 돌아온다. 뒤의 태스크는 봇들이 가라앉기를 함께 기다린 뒤 계좌의 정리를
한 번 띄운다. 시간은 관리자에 주입한 가짜 시계뿐이다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.account.errors import AccountSuspendedError
from ante.account.models import Account, AccountStatus
from ante.account.service import AccountService
from ante.bot import Bot, BotConfig, BotManager, BotStatus
from ante.bot.exceptions import BotStateConflict
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS, Reason, Stage
from ante.core import Database
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    BotStartedEvent,
    NotificationEvent,
    OrderCancelEvent,
    OrderRequestEvent,
    StopOrderExpiredEvent,
)
from ante.gateway.stop_order import StopOrder
from ante.strategy import Strategy, StrategyContext, StrategyMeta
from ante.strategy.registry import StrategyRegistry
from ante.treasury import Treasury
from tests.unit.test_bot_manager_supervised import (
    ACCT,
    BOT,
    COOLDOWN,
    OTHER,
    RUN_TIMEOUT,
    Buyer,
    Calls,
    Failing,
    FailOnce,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Idle,
    Rig,
    Swallow,
    seed_in,
    until,
)

ACCT2 = "acc-two"
KILL_TITLE = "거래 상태 변경 (킬 스위치)"
SWEEP_TITLE = "계좌 정지 — 주문 정리 결과"
FAILURE_TITLE = "계좌 정지 — 주문 정리 실패, 직접 확인 필요"
LATER = RUN_TIMEOUT + 1


class AccountRig(Rig):
    """실제 계좌 서비스를 관리자에 붙인 틀(계좌 둘)."""

    accounts: AccountService


def _account(account_id: str) -> Account:
    return Account(
        account_id=account_id,
        name="테스트",
        exchange="KRX",
        currency="KRW",
        broker_type="test",
        credentials={"app_key": "test", "app_secret": "test"},
    )


def _suspended(account_id: str = ACCT) -> AccountSuspendedEvent:
    return AccountSuspendedEvent(
        account_id=account_id, reason="테스트", suspended_by="test"
    )


async def _publish(rig: Rig, event: Any) -> None:
    await asyncio.wait_for(rig.bus.publish(event), 5)


async def make_bot(
    rig: Rig,
    strategy: type[Strategy] = Idle,
    bot_id: str = BOT,
    account_id: str = ACCT,
    run_timeout: float = RUN_TIMEOUT,
) -> Bot:
    ctx = StrategyContext(
        bot_id=bot_id,
        data_provider=FakeDataProvider(),
        portfolio=FakePortfolioView(),
        order_view=FakeOrderView(),
    )
    config = BotConfig(
        bot_id=bot_id,
        strategy_id=f"s-{bot_id}",
        account_id=account_id,
        step_timeout_seconds=run_timeout,
        restart_cooldown_seconds=COOLDOWN,
        max_restart_attempts=2,
    )
    return await rig.manager.create_bot(config, strategy, ctx)


def spy_cleanups(manager: BotManager) -> list[tuple[str, list[StopOrder]]]:
    """계좌 정리를 띄우는 호출을 기록하고 그대로 넘긴다."""
    calls: list[tuple[str, list[StopOrder]]] = []
    real = manager._schedule_suspension_cleanup

    def schedule(account_id: str, expired: list[StopOrder]) -> None:
        calls.append((account_id, list(expired)))
        real(account_id, expired)

    manager._schedule_suspension_cleanup = schedule  # type: ignore[method-assign]
    return calls


def blocked(rig: Rig, *bot_ids: str) -> tuple[bool, ...]:
    return tuple(rig.sup(b).blocking for b in bot_ids)


def asleep(rig: Rig) -> bool:
    return any(not f.done() for _, f in rig.clock.sleepers)


def gated(rig: Rig, *bots: Bot) -> tuple[bool, ...]:
    """봇의 관문이 닫혔다: 감독자의 막는 사건이 남았거나 실행의 주문이 닫혔다."""
    return tuple(rig.sup(b.bot_id).blocking or b._run.orders_closed for b in bots)


def alive(*bots: Bot) -> tuple[bool, ...]:
    return tuple(b._run.task is not None and not b._run.task.done() for b in bots)


@pytest.fixture(autouse=True)
def _reset_calls() -> None:
    Calls.starts = 0
    Calls.stops = 0
    Calls.steps = 0
    Swallow.made = []


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    await made.setup()
    yield made
    await made.close()


@pytest.fixture
async def arig(tmp_path: Path) -> AsyncIterator[AccountRig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = AccountRig(db, tmp_path)
    accounts = AccountService(db, made.bus)
    await accounts.initialize()
    for account_id in (ACCT, ACCT2):
        await accounts.create(_account(account_id))
    made.accounts = accounts
    await made.setup(account_service=accounts)
    second = Treasury(
        db=db, eventbus=made.bus, account_id=ACCT2, order_tracker=made.tracker
    )
    await second.initialize()
    await second.set_account_balance(10_000_000.0)
    made.treasuries._treasuries[ACCT2] = second
    yield made
    await made.close()


def _kill_switch_rule(rig: AccountRig) -> list[str]:
    """그 봇의 첫 주문 요청에서 계좌를 한 번 정지시킨다(정지가 돌아오면 적는다)."""
    halted: list[str] = []

    async def rule(event: OrderRequestEvent) -> None:
        if event.bot_id != BOT or halted:
            return
        halted.append(event.bot_id)
        await rig.accounts.suspend(ACCT, "규칙", "rule-engine")
        halted.append("returned")

    rig.bus.subscribe(OrderRequestEvent, rule)
    return halted


async def _assert_suspended_and_recorded(rig: AccountRig) -> None:
    account = await rig.accounts.get(ACCT)
    assert account.status is AccountStatus.SUSPENDED
    row = await rig.db.fetch_one(
        "SELECT status FROM accounts WHERE account_id = ?", (ACCT,)
    )
    assert row is not None and row["status"] == "suspended"
    assert not rig.accounts.has_unpersisted_suspensions()


async def test_kill_switch_alert_inside_a_run_is_sent(arig: AccountRig) -> None:
    """실행 안의 규칙이 정지시키면 킬 스위치 알림이 정지 이벤트보다 먼저 나간다."""
    gate = asyncio.Event()
    waiting = asyncio.Event()

    async def record(event: object) -> None:
        if isinstance(event, NotificationEvent) and event.title == KILL_TITLE:
            waiting.set()
            await gate.wait()

    arig.bus.use(record)
    _kill_switch_rule(arig)
    await arig.seed("ord-1")
    bot = await make_bot(arig, Buyer)
    try:
        await asyncio.wait_for(arig.manager.start_bot(BOT), 5)
        await until(waiting.is_set)
        assert arig.bus.get_history(AccountSuspendedEvent) == []
    finally:
        gate.set()
    await until(lambda: arig.cancel_seen != [])
    await until(lambda: bot._run.task is not None and bot._run.task.done())
    assert arig.cancel_seen == ["ord-1"]
    assert len(arig.notes(KILL_TITLE)) == 1
    await _assert_suspended_and_recorded(arig)


async def test_1_start_while_account_suspended_is_refused(rig: Rig) -> None:
    bot = await make_bot(rig)
    await _publish(rig, _suspended())
    await until(lambda: rig.sup().state.account_suspended)
    with pytest.raises(AccountSuspendedError):
        await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    assert bot._run.number == 0
    assert rig.of(BotStartedEvent) == []


async def test_8_resume_starts_nothing_and_keeps_the_reason(rig: Rig) -> None:
    bot = await make_bot(rig)
    await rig.start()
    await _publish(rig, _suspended())
    await until(
        lambda: (
            rig.sup().state.stage is Stage.IDLE and rig.sup().state.account_suspended
        )
    )
    await _publish(rig, AccountActivatedEvent(account_id=ACCT, activated_by="test"))
    await until(lambda: not rig.sup().state.account_suspended)
    await asyncio.wait_for(rig.sup().join(), 5)
    assert rig.sup().state.stage is Stage.IDLE
    assert rig.sup().state.reason is Reason.ACCOUNT_SUSPENDED
    assert bot._run.number == 1
    assert len(rig.of(BotStartedEvent)) == 1
    await rig.start()
    assert bot._run.number == 2


async def test_10_start_while_stopping_then_account_suspended_is_refused(
    rig: Rig,
) -> None:
    await make_bot(rig, Swallow)
    await rig.start()
    stopping = asyncio.ensure_future(rig.manager.stop_bot(BOT))
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    starting = asyncio.ensure_future(rig.manager.start_bot(BOT))
    await until(lambda: len(rig.sup().state.waiters) == 2)
    await _publish(rig, _suspended())
    with pytest.raises(AccountSuspendedError):
        await asyncio.wait_for(starting, 5)
    rig.clock.fire(RUN_TIMEOUT)
    await asyncio.wait_for(stopping, 5)
    assert rig.sup().state.stage is Stage.IDLE
    assert rig.sup().state.account_suspended


async def test_d5_bots_are_blocked_together_and_wait_concurrently(rig: Rig) -> None:
    for bot_id in (BOT, OTHER):
        await make_bot(rig, Swallow, bot_id)
        await rig.start(bot_id)
    await _publish(rig, _suspended())
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 2)
    rig.clock.fire(RUN_TIMEOUT)
    await until(lambda: all(rig.sup(b).state.stage is Stage.IDLE for b in (BOT, OTHER)))
    await until(lambda: rig.manager._settling == set())


async def test_suspend_returns_before_any_deadline_with_bots_blocked(
    arig: AccountRig,
) -> None:
    bots = [await make_bot(arig, Swallow, b) for b in (BOT, OTHER)]
    for bot_id in (BOT, OTHER):
        await arig.start(bot_id)

    async def suspend() -> tuple[Any, ...]:
        await arig.accounts.suspend(ACCT, "테스트", "test")
        return (
            blocked(arig, BOT, OTHER),
            alive(*bots),
            len(arig.notes(KILL_TITLE)),
            arig.clock.live(RUN_TIMEOUT),
        )

    seen = await asyncio.wait_for(suspend(), 5)
    assert seen == ((True, True), (True, True), 1, 0)
    await until(lambda: arig.clock.live(RUN_TIMEOUT) == 2)
    arig.clock.fire(RUN_TIMEOUT)
    await until(
        lambda: all(arig.sup(b).state.stage is Stage.IDLE for b in (BOT, OTHER))
    )


async def test_suspend_all_does_not_wait_for_the_first_account_to_settle(
    arig: AccountRig,
) -> None:
    bots = [
        await make_bot(arig, Swallow, BOT, ACCT),
        await make_bot(arig, Swallow, OTHER, ACCT2),
    ]
    for bot_id in (BOT, OTHER):
        await arig.start(bot_id)

    async def suspend_all() -> tuple[Any, ...]:
        await arig.accounts.suspend_all("테스트", "test")
        return gated(arig, *bots), alive(*bots), len(arig.notes(KILL_TITLE))

    seen = await asyncio.wait_for(suspend_all(), 5)
    assert seen == ((True, True), (True, True), 2)
    await until(lambda: arig.clock.live(RUN_TIMEOUT) == 2)
    arig.clock.fire(RUN_TIMEOUT)
    await until(
        lambda: all(arig.sup(b).state.stage is Stage.IDLE for b in (BOT, OTHER))
    )


async def test_d5_account_sweep_starts_once_after_all_bots_settle(rig: Rig) -> None:
    calls = spy_cleanups(rig.manager)
    await make_bot(rig, Swallow, BOT)
    await make_bot(rig, Swallow, OTHER, run_timeout=LATER)
    for bot_id in (BOT, OTHER):
        await rig.start(bot_id)
    await rig.seed("ord-1")
    stop = await rig.register_stop()
    await _publish(rig, _suspended())
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1 and rig.clock.live(LATER) == 1)
    rig.clock.fire(RUN_TIMEOUT)
    await until(lambda: rig.sup(BOT).state.stage is Stage.IDLE)
    waits = asyncio.gather(rig.sup(BOT).join(), rig.sup(OTHER).join())
    await asyncio.wait_for(waits, 5)
    [settle] = rig.manager._settling
    assert not settle.done()
    assert rig.cancel_seen == []
    assert calls == []
    rig.clock.fire(LATER)
    await until(lambda: rig.cancel_seen != [])
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert rig.cancel_seen == ["ord-1"]
    assert [(a, [o.stop_order_id for o in e]) for a, e in calls] == [(ACCT, [stop])]
    assert len(rig.notes(SWEEP_TITLE)) == 1


async def test_d5_halt_inside_a_run_returns_at_once_and_sweeps_later(
    rig: Rig,
) -> None:
    calls = spy_cleanups(rig.manager)
    other = await make_bot(rig, Swallow, OTHER)
    await rig.start(OTHER)
    seen: list[tuple[Any, ...]] = []

    async def rule(event: OrderRequestEvent) -> None:
        if event.bot_id != BOT or seen:
            return
        await asyncio.wait_for(rig.bus.publish(_suspended()), 5)
        seen.append((blocked(rig, BOT, OTHER), alive(bot, other)))

    rig.bus.subscribe(OrderRequestEvent, rule)
    bot = await make_bot(rig, Buyer)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: seen != [])
    assert seen == [((True, True), (True, True))]
    await until(
        lambda: (
            rig.sup(BOT).state.stage is Stage.IDLE and rig.clock.live(RUN_TIMEOUT) == 1
        )
    )
    assert calls == []
    rig.clock.fire(RUN_TIMEOUT)
    await until(lambda: calls != [])
    await until(lambda: rig.manager._settling == set())
    assert len(calls) == 1


async def test_d5_halt_inside_a_step_task_does_not_wait(rig: Rig) -> None:
    calls = spy_cleanups(rig.manager)
    await make_bot(rig)
    await rig.start()
    await rig.seed("ord-1")
    seen: list[bool] = []

    async def halt(event: OrderCancelEvent) -> None:
        if seen:
            return
        await asyncio.wait_for(rig.bus.publish(_suspended()), 5)
        seen.append(rig.sup().blocking)

    rig.bus.subscribe(OrderCancelEvent, halt)
    await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert seen == [True]
    await until(lambda: calls != [])
    await until(lambda: rig.manager._settling == set())
    assert len(calls) == 1
    assert rig.sup().state.account_suspended


async def test_d5_repeated_suspension_sweeps_at_most_once_more(rig: Rig) -> None:
    calls = spy_cleanups(rig.manager)
    await make_bot(rig, Swallow)
    await rig.start()
    await rig.seed("ord-1")
    await _publish(rig, _suspended())
    await _publish(rig, _suspended())
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    rig.clock.fire(RUN_TIMEOUT)
    await until(lambda: len(calls) == 2)
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert rig.cancel_seen == ["ord-1"]
    assert len(rig.notes(SWEEP_TITLE)) == 1


async def test_d5_settle_failure_is_logged_and_sweeps_with_one_result_alert(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """가라앉기 대기의 실패는 로그로 남기고 정리의 결과 알림 하나로 끝낸다(옛 길)."""
    await make_bot(rig)
    await rig.seed("ord-1")

    async def broken() -> None:
        raise RuntimeError("가라앉기의 가짜 결함")

    monkeypatch.setattr(rig.sup(), "settled", broken)
    await _publish(rig, _suspended())
    await until(lambda: rig.cancel_seen != [])
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert rig.cancel_seen == ["ord-1"]
    assert rig.notes(FAILURE_TITLE) == []
    assert len(rig.notes(SWEEP_TITLE)) == 1


@pytest.mark.deadline_fact(
    "step", "멈춘 편집이 기한을 넘겨 실행기에 넘겨지는 것을 시험한다"
)
async def test_stuck_edit_times_out_and_the_account_sweep_proceeds(
    rig: Rig,
) -> None:
    """결정: 편집이 30초를 넘기면 기한의 실패로 답하고 계좌의 정리가 관문 전에 돈다."""
    await make_bot(rig)
    await make_bot(rig, bot_id=OTHER)
    await rig.start()
    await rig.seed("ord-1")
    rig.gated.prefix = "INSERT INTO bots"
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    editing = asyncio.ensure_future(rig.manager.update_bot(OTHER, name="x"))
    await until(lambda: rig.gated.saving != [])
    await _publish(rig, _suspended())
    await until(
        lambda: (
            rig.sup(BOT).state.stage is Stage.IDLE
            and not rig.sup(BOT).blocking
            and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
        )
    )
    assert rig.sup(OTHER).blocking
    rig.clock.fire(STEP_DEADLINE_SECONDS)
    await until(lambda: rig.cancel_seen != [])
    assert not gate.is_set()
    assert rig.cancel_seen == ["ord-1"]
    with pytest.raises(BotStateConflict, match="기한 30초"):
        await asyncio.wait_for(editing, 5)
    gate.set()
    await until(lambda: rig.manager._executors[OTHER].orphans == frozenset())


async def test_restore_on_a_suspended_account_flags_and_sweeps_once(
    arig: AccountRig, tmp_path: Path
) -> None:
    source = tmp_path / "probe.py"
    source.write_text(
        "from ante.strategy import Strategy, StrategyMeta\n\n\n"
        "class Probe(Strategy):\n"
        "    meta = StrategyMeta(name='probe', version='1.0.0', description='p')\n\n"
        "    async def on_step(self, context):\n"
        "        return []\n",
        "utf-8",
    )
    registry = StrategyRegistry(arig.db)
    await registry.initialize()
    record = await registry.register(
        source, StrategyMeta(name="probe", version="1.0.0", description="p")
    )
    config = BotConfig(bot_id=BOT, strategy_id=record.strategy_id, account_id=ACCT)
    await arig.manager._save_bot_config(config)
    await arig.accounts.suspend(ACCT, "테스트", "test")
    await until(lambda: arig.manager._settling == set())
    await until(lambda: arig.manager._suspension_cleanups == {})
    await arig.seed("ord-1")

    class Factory:
        _virtual_executor = None

        def create(self, config: BotConfig) -> StrategyContext:
            return StrategyContext(
                bot_id=config.bot_id,
                data_provider=FakeDataProvider(),
                portfolio=FakePortfolioView(),
                order_view=FakeOrderView(),
            )

    restored = arig.make(context_factory=Factory(), account_service=arig.accounts)
    calls = spy_cleanups(restored)
    await restored.initialize()
    assert await restored.restore_bots() == 1
    supervisor = restored._supervisors[BOT]
    await until(lambda: supervisor.state.account_suspended)
    await until(lambda: not supervisor.blocking)
    await asyncio.wait_for(supervisor.join(), 5)
    await until(lambda: restored._settling == set())
    await until(lambda: restored._suspension_cleanups == {})
    assert calls == [(ACCT, [])]
    assert arig.cancel_seen == ["ord-1"]
    assert supervisor.state.stage is Stage.IDLE
    await asyncio.wait_for(restored.stop_all(), 5)


async def test_bot_created_on_a_suspended_account_is_flagged_and_refused(
    arig: AccountRig,
) -> None:
    arig.gated.prefix = "INSERT INTO bots"
    gate = asyncio.Event()
    arig.gated.gates.append(gate)
    creating = asyncio.ensure_future(make_bot(arig))
    await until(lambda: arig.gated.saving != [])
    await arig.accounts.suspend(ACCT, "테스트", "test")
    gate.set()
    bot = await asyncio.wait_for(creating, 5)
    await until(lambda: arig.sup().state.account_suspended)
    with pytest.raises(AccountSuspendedError):
        await asyncio.wait_for(arig.manager.start_bot(BOT), 5)
    assert bot._run.number == 0


@pytest.mark.deadline_fact("cap", "취소를 삼키는 전략이라 종료의 상한이 사실이다")
@pytest.mark.deadline_fact("step", "취소를 삼키는 실행의 정지 단계를 기한으로 깨운다")
async def test_d6_stop_all_cancels_a_pending_account_settle(rig: Rig) -> None:
    await make_bot(rig, Swallow)
    await rig.start()
    await rig.seed("ord-1")
    await _publish(rig, _suspended())
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    [settle] = rig.manager._settling
    closing = asyncio.ensure_future(rig.manager.stop_all())
    while not closing.done():
        await until(lambda: closing.done() or asleep(rig))
        rig.clock.wake_including_deadlines()
    await asyncio.wait_for(closing, 5)
    assert settle.cancelled()
    assert rig.manager._settling == set()
    assert rig.manager._suspension_cleanups == {}
    assert rig.cancel_seen == []


async def test_sweep_also_cancels_orders_of_a_deleting_bot(
    rig: Rig,
) -> None:
    """판단: 새 길의 계좌 정리는 삭제 중인 봇의 주문도 취소한다(빠지는 주문이 없게)."""
    await make_bot(rig, bot_id=OTHER)
    gate = asyncio.Event()
    rig.gated.gates.append(gate)
    deleting = asyncio.ensure_future(rig.manager.delete_bot(OTHER))
    await until(lambda: rig.gated.saving != [])
    await rig.seed("ord-b", OTHER)
    await _publish(rig, _suspended())
    await until(lambda: rig.cancel_seen != [])
    assert rig.cancel_seen == ["ord-b"]
    assert rig.sup(OTHER).state.account_suspended
    assert not deleting.done()
    gate.set()
    await asyncio.wait_for(deleting, 5)


async def test_d6_suspension_after_stop_all_starts_no_settle(rig: Rig) -> None:
    await make_bot(rig)
    await asyncio.wait_for(rig.manager.stop_all(), 5)
    await _publish(rig, _suspended())
    assert rig.manager._settling == set()
    assert rig.manager._suspension_cleanups == {}


# ── #3653: 계좌 정지의 정리에 모은 스탑, 등록 때의 칸, 재개의 로그 ──


async def test_stop_expired_after_the_run_ends_reaches_the_sweep(rig: Rig) -> None:
    calls = spy_cleanups(rig.manager)
    await make_bot(rig, Swallow)
    await rig.start()
    await _publish(rig, _suspended())
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1)
    stop = await rig.register_stop()
    rig.clock.fire(RUN_TIMEOUT)
    await until(lambda: calls != [])
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert [(a, [o.stop_order_id for o in e]) for a, e in calls] == [(ACCT, [stop])]
    assert len(rig.notes(SWEEP_TITLE)) == 1


async def test_resume_while_the_sweep_waits_keeps_the_collected_stops(
    rig: Rig,
) -> None:
    calls = spy_cleanups(rig.manager)
    await make_bot(rig, Swallow, BOT)
    await make_bot(rig, Swallow, OTHER, run_timeout=LATER)
    for bot_id in (BOT, OTHER):
        await rig.start(bot_id)
    stop = await rig.register_stop()
    await _publish(rig, _suspended())
    await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1 and rig.clock.live(LATER) == 1)
    rig.clock.fire(RUN_TIMEOUT)
    await until(lambda: rig.sup(BOT).state.stage is Stage.IDLE)
    await _publish(rig, AccountActivatedEvent(account_id=ACCT, activated_by="test"))
    await until(lambda: not rig.sup(BOT).state.account_suspended)
    assert calls == []
    rig.clock.fire(LATER)
    await until(lambda: calls != [])
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert [(a, [o.stop_order_id for o in e]) for a, e in calls] == [(ACCT, [stop])]
    assert len(rig.notes(SWEEP_TITLE)) == 1


async def test_bot_registered_on_a_suspended_account_leaves_no_empty_entry(
    arig: AccountRig, caplog: pytest.LogCaptureFixture
) -> None:
    arig.gated.prefix = "INSERT INTO bots"
    gate = asyncio.Event()
    arig.gated.gates.append(gate)
    creating = asyncio.ensure_future(make_bot(arig))
    await until(lambda: arig.gated.saving != [])
    await arig.accounts.suspend(ACCT, "테스트", "test")
    await until(lambda: arig.manager._settling == set())
    gate.set()
    await asyncio.wait_for(creating, 5)
    await until(lambda: arig.sup().state.account_suspended)
    await asyncio.wait_for(arig.sup().join(), 5)
    assert arig.manager._left_stops == {}
    caplog.set_level(logging.INFO, logger="ante.bot.manager")
    await _publish(arig, AccountActivatedEvent(account_id=ACCT, activated_by="test"))
    assert f"계좌 활성화: account={ACCT}" in caplog.messages


# ── #3658: 전환 전 준비 — 정리와 겹친 정지의 건너뜀, 계좌 정지 E ──

SKIPPED_LINE = (
    "취소하지 않고 남긴 열린 주문: 1건 (다른 정리가 취소 중이거나 실행·삭제 중인 봇)"
)


async def test_stop_overlapping_the_sweep_reports_the_skipped_order(rig: Rig) -> None:
    await make_bot(rig)
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    await _publish(rig, _suspended())
    await until(lambda: rig.cancel_seen == ["ord-1"])
    await _publish(rig, AccountActivatedEvent(account_id=ACCT, activated_by="test"))
    await until(lambda: not rig.sup().state.account_suspended)
    await rig.start()
    cleanup = await asyncio.wait_for(rig.manager.stop_bot(BOT), 5)
    assert cleanup is not None
    assert (cleanup.cancelled, cleanup.failed, cleanup.skipped) == (0, 0, 1)
    assert SKIPPED_LINE in cleanup.summary_lines()
    [note] = rig.notes("봇 중지")
    assert SKIPPED_LINE in note.message.split("\n")
    assert rig.cancel_seen == ["ord-1"]
    rig.cancel_gate.set()
    await until(lambda: rig.manager._suspension_cleanups == {})


async def test_table_account_suspension_in_restart_wait_stops_via_stopping(
    rig: Rig,
) -> None:
    bot = await make_bot(rig, FailOnce)
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    await until(lambda: rig.clock.live(COOLDOWN) == 1)
    assert rig.sup().state.stage is Stage.RESTART_WAIT
    executor = rig.manager._executors[BOT]
    shown: list[BotStatus] = []
    real = executor._show

    def show(after: BotStatus) -> None:
        shown.append(after)
        real(after)

    executor._show = show  # type: ignore[method-assign]
    await _publish(rig, _suspended())
    await until(lambda: rig.sup().state.stage is Stage.IDLE)
    await until(lambda: rig.manager._settling == set())
    assert shown == [BotStatus.STOPPING, BotStatus.STOPPED]
    assert bot.status is BotStatus.STOPPED
    assert rig.sup().state.reason is Reason.ACCOUNT_SUSPENDED
    assert rig.clock.live(COOLDOWN) == 0
    assert bot._run.number == 1


# ── #3662: 옛 길의 테스트로만 잡히던 손실 통제의 칸 — 계좌 정지의 정리 ──

SWEEP_FAILED_LOG = f"계좌 정지 — 주문 정리 실패: account={ACCT}"


def spy_rounds(manager: BotManager) -> list[asyncio.Task[Any]]:
    """정리의 회차마다 그 회차를 돈 태스크를 적는다."""
    rounds: list[asyncio.Task[Any]] = []
    real = manager._sweep_round

    async def counted(account_id: str, expired: list[StopOrder]) -> None:
        task = asyncio.current_task()
        assert task is not None
        rounds.append(task)
        await real(account_id, expired)

    manager._sweep_round = counted  # type: ignore[method-assign]
    return rounds


def break_sweep(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, hold: asyncio.Event | None = None
) -> list[str]:
    """계좌의 정리를 예외로 끝낸다(``hold`` 가 있으면 첫 회차를 그것에 붙잡는다)."""
    entered: list[str] = []

    async def broken(account_id: str, expired: tuple[StopOrder, ...]) -> Any:
        entered.append(account_id)
        if hold is not None and len(entered) == 1:
            await hold.wait()
        raise RuntimeError("정리의 가짜 결함")

    monkeypatch.setattr(rig.manager, "_sweep_account", broken)
    return entered


async def test_sweep_failure_sends_one_critical_alert_and_logs(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """칸 12: 정리의 예외는 critical 알림 하나와 예외 로그로 끝난다(태스크는 조용히)."""
    caplog.set_level(logging.WARNING, logger="ante.bot.manager")
    rounds = spy_rounds(rig.manager)
    break_sweep(rig, monkeypatch)
    await _publish(rig, _suspended())
    await until(lambda: rounds != [] and rounds[0].done())
    assert not rounds[0].cancelled() and rounds[0].exception() is None
    [note] = rig.notes(FAILURE_TITLE)
    assert note.level == "critical"
    assert note.category == "system"
    assert f"계좌 `{ACCT}`" in note.message.split("\n")
    assert rig.notes(SWEEP_TITLE) == []
    [record] = [r for r in caplog.records if r.getMessage() == SWEEP_FAILED_LOG]
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "정리의 가짜 결함"
    assert rig.manager._suspension_cleanups == {}


async def test_failed_critical_alert_publish_is_only_logged(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """칸 12: critical 알림의 발행 실패는 로그만 남긴다(정리 태스크는 조용히)."""
    caplog.set_level(logging.WARNING, logger="ante.bot.manager")
    rounds = spy_rounds(rig.manager)
    break_sweep(rig, monkeypatch)
    publish = rig.bus.publish

    async def refusing(event: Any) -> Any:
        if isinstance(event, NotificationEvent) and event.title == FAILURE_TITLE:
            raise RuntimeError("발행의 가짜 결함")
        return await publish(event)

    monkeypatch.setattr(rig.bus, "publish", refusing)
    await _publish(rig, _suspended())
    await until(lambda: rounds != [] and rounds[0].done())
    assert not rounds[0].cancelled() and rounds[0].exception() is None
    assert rig.notes(FAILURE_TITLE) == []
    assert f"계좌 정지 — 정리 실패 알림 발행 실패: {ACCT}" in caplog.messages
    errors = {r.getMessage(): str(r.exc_info[1]) for r in caplog.records if r.exc_info}
    assert errors[SWEEP_FAILED_LOG] == "정리의 가짜 결함"
    assert errors[f"계좌 정지 — 정리 실패 알림 발행 실패: {ACCT}"] == "발행의 가짜 결함"
    assert rig.manager._suspension_cleanups == {}


async def test_overlapping_suspensions_rerun_the_sweep_once_in_the_same_task(
    rig: Rig,
) -> None:
    """칸 13: 정리 중에 온 정지 둘은 같은 태스크에서 정리를 한 번만 더 돌린다."""
    rounds = spy_rounds(rig.manager)
    await make_bot(rig)
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    try:
        await _publish(rig, _suspended())
        await until(lambda: rig.cancel_seen == ["ord-1"])
        await _publish(rig, _suspended())
        await _publish(rig, _suspended())
        await until(
            lambda: (
                rig.manager._settling == set() and ACCT in rig.manager._suspension_rerun
            )
        )
        assert len(rounds) == 1
    finally:
        rig.cancel_gate.set()
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert len(rounds) == 2 and rounds[0] is rounds[1]
    assert rig.manager._suspension_rerun == {}
    assert rig.cancel_seen == ["ord-1"]
    assert len(rig.notes(SWEEP_TITLE)) == 1


@pytest.mark.parametrize("booked", [0, 1])
async def test_failed_rounds_run_only_what_suspensions_booked(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, booked: int
) -> None:
    """칸 13: 실패한 회차 뒤에도 정리는 그 사이의 정지가 예약한 만큼만 더 돈다."""
    rounds = spy_rounds(rig.manager)
    hold = asyncio.Event()
    entered = break_sweep(rig, monkeypatch, hold)
    try:
        await _publish(rig, _suspended())
        await until(lambda: entered != [])
        for _ in range(booked):
            await _publish(rig, _suspended())
        await until(lambda: rig.manager._settling == set())
        assert (ACCT in rig.manager._suspension_rerun) is bool(booked)
    finally:
        hold.set()
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert len(rounds) == 1 + booked and len(set(rounds)) == 1
    assert len(rig.notes(FAILURE_TITLE)) == 1 + booked
    assert rig.manager._suspension_rerun == {}


async def test_restart_during_the_sweep_recheck_skips_the_order(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """칸 15: 정리의 재확인 중 재개와 시작이 끼면 그 주문은 건너뛴다(결정 D5)."""
    bot = await make_bot(rig)
    await rig.seed("ord-1")
    hold = asyncio.Event()
    held: list[str] = []
    get = rig.tracker.get

    async def slow(order_id: str) -> Any:
        if order_id == "ord-1" and not held:
            task = asyncio.current_task()
            held.append(task.get_name() if task is not None else "")
            await hold.wait()
        return await get(order_id)

    monkeypatch.setattr(rig.tracker, "get", slow)
    try:
        await _publish(rig, _suspended())
        await until(lambda: held != [])
        assert held == [f"suspension-cleanup-{ACCT}"]
        await _publish(rig, AccountActivatedEvent(account_id=ACCT, activated_by="test"))
        await until(lambda: not rig.sup().state.account_suspended)
        await rig.start()
        await until(lambda: bot.status is BotStatus.RUNNING)
    finally:
        hold.set()
    await until(lambda: rig.manager._suspension_cleanups == {})
    assert rig.cancel_seen == []
    assert rig.of(OrderCancelEvent) == []
    [note] = rig.notes(SWEEP_TITLE)
    assert SKIPPED_LINE in note.message.split("\n")
    assert (note.category, note.level) == ("system", "warning")
    assert f"계좌 `{ACCT}`" in note.message.split("\n")


async def test_suspension_sweeps_every_bot_and_orphan_only_in_its_account(
    arig: AccountRig,
) -> None:
    """칸 19: 그 계좌의 봇 모두와 주인 없는 주문만 정리한다(다른 계좌는 그대로)."""
    await make_bot(arig, bot_id="bot-run")
    await arig.start("bot-run")
    await make_bot(arig, bot_id="bot-stp")
    await arig.start("bot-stp")
    await asyncio.wait_for(arig.manager.stop_bot("bot-stp"), 5)
    await make_bot(arig, bot_id="bot-new")
    await make_bot(arig, Failing, "bot-err")
    await make_bot(arig, Failing, "bot-far", ACCT2)
    for bot_id in ("bot-err", "bot-far"):
        await asyncio.wait_for(arig.manager.start_bot(bot_id), 5)
    await until(lambda: arig.clock.live(COOLDOWN) == 2)
    stops = []
    for bot_id in ("bot-run", "bot-stp", "bot-new", "bot-err"):
        await arig.seed(f"ord-{bot_id}", bot_id=bot_id)
        stops.append(await arig.register_stop(bot_id))
    await arig.seed("ord-ghost", bot_id="ghost")
    await seed_in(arig, "ord-far", "bot-far", ACCT2)
    far_stop = await arig.stops.register(
        order_id="req-bot-far",
        bot_id="bot-far",
        strategy_id="s-bot-far",
        symbol="005930",
        side="sell",
        quantity=5.0,
        order_type="stop",
        stop_price=9_000.0,
        account_id=ACCT2,
    )
    await _publish(arig, _suspended())
    await until(lambda: arig.notes(SWEEP_TITLE) != [])
    await until(lambda: arig.manager._suspension_cleanups == {})
    assert sorted(arig.cancel_seen) == sorted(
        ["ord-bot-run", "ord-bot-stp", "ord-bot-new", "ord-bot-err", "ord-ghost"]
    )
    expired = arig.of(StopOrderExpiredEvent)
    assert sorted(e.stop_order_id for e in expired) == sorted(stops)
    assert {e.reason for e in expired} == {"account_suspended"}
    assert [r.order_id for r in await arig.tracker.get_open_orders(ACCT2)] == [
        "ord-far"
    ]
    assert [o.stop_order_id for o in arig.stops.active_orders] == [far_stop]
    assert arig.sup("bot-far").state.stage is Stage.RESTART_WAIT
    assert arig.manager.get_bot("bot-far").status is BotStatus.ERROR
    assert len(arig.notes(SWEEP_TITLE)) == 1
    [note] = arig.notes(SWEEP_TITLE)
    assert (note.category, note.level) == ("system", "info")
    lines = note.message.split("\n")
    assert f"계좌 `{ACCT}`" in lines
    assert "미체결 주문 취소: 5건 (실패 0건)" in lines
    assert "스탑 주문 만료: 4건" in lines
    assert not any(line.startswith("취소하지 않고 남긴") for line in lines)


async def test_sweep_counts_nothing_for_an_order_closed_before_its_request(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """정리가 목록을 읽은 뒤 닫힌 주문은 취소하지 않고 결과에 세지 않는다."""
    await make_bot(rig)
    await rig.seed("ord-1")
    listed: list[str] = []
    real = rig.tracker.get_open_orders

    async def listed_then_closed(account_id: str) -> list[Any]:
        records = await real(account_id)
        listed.extend(r.order_id for r in records)
        await rig.tracker.mark_terminal("ord-1", "cancelled")
        return records

    monkeypatch.setattr(rig.tracker, "get_open_orders", listed_then_closed)
    await _publish(rig, _suspended())
    await until(lambda: listed == ["ord-1"], 5)
    await until(lambda: rig.manager._suspension_cleanups == {}, 5)
    assert rig.cancel_seen == []
    assert rig.notes(SWEEP_TITLE) == []
    assert rig.notes(FAILURE_TITLE) == []


# ── #3720: 버려진 정리 단계의 늦은 스탑 만료, 정리의 기한 ──

LATE_STOP_LOG = (
    f"버린 정리 단계의 늦은 스탑 만료 1건 — 계좌의 정리에 넘기지 않는다: {BOT}"
)


class HeldExpiry:
    """무장한 뒤의 스탑 만료는 만료한 뒤 ``gate`` 가 열릴 때까지 돌려주지 않는다."""

    def __init__(self, rig: Rig) -> None:
        self.gate = asyncio.Event()
        self.armed = False
        self.calls = 0
        self.entered = 0
        real = rig.stops.expire_for_bot

        async def held(bot_id: str, reason: str) -> list[StopOrder]:
            expired = await real(bot_id, reason)
            self.calls += 1
            if self.armed:
                self.entered += 1
                await self.gate.wait()
            return expired

        rig.stops.expire_for_bot = held  # type: ignore[method-assign]


@pytest.mark.deadline_fact("step", "계좌 정지의 스탑 만료 단계를 기한으로 버린다")
@pytest.mark.parametrize("late", ["before_resume", "after_resume", "next_sweep"])
async def test_late_stop_expiry_of_an_abandoned_step_stays_out_of_the_next_sweep(
    rig: Rig, caplog: pytest.LogCaptureFixture, late: str
) -> None:
    """표 3행: 계좌 정지의 정리 단계가 기한에 버려진 뒤 늦게 낸 스탑 만료는 재개 앞,
    재개 뒤, 다음 정지의 정리가 기다리는 동안의 어디에 닿아도 다음 정지의 결과 알림에
    들지 않고 경고 로그만 남긴다.

    ``next_sweep`` 의 차례: 첫 정리가 끝난 뒤에도 그 단계의 만료를 붙든 채 재개하고
    다시 정지한다. 새 정지의 스탑 만료도 같은 관문에 붙들려 그 정리가 기다리는 동안
    관문을 놓는다 — 늦은 만료가 새 정리의 모음에 닿는 자리다.
    """
    caplog.set_level(logging.WARNING, logger="ante.bot")
    held = HeldExpiry(rig)
    manager = rig.manager

    def landed() -> bool:
        return bool(manager._left_stops.get(ACCT)) or LATE_STOP_LOG in caplog.messages

    try:
        await make_bot(rig, Swallow)
        await rig.start()
        await rig.seed("ord-1")
        await _publish(rig, _suspended())
        await until(lambda: rig.clock.live(RUN_TIMEOUT) == 1 and held.calls == 1)
        await rig.register_stop()
        held.armed = True
        rig.clock.fire(RUN_TIMEOUT)
        await until(
            lambda: held.entered == 1 and rig.clock.live(STEP_DEADLINE_SECONDS) == 1
        )
        rig.clock.fire(STEP_DEADLINE_SECONDS)
        await until(
            lambda: (
                len(rig.notes(SWEEP_TITLE)) == 1
                and manager._settling == set()
                and manager._suspension_cleanups == {}
            )
        )
        if late == "before_resume":
            held.gate.set()
            await until(landed)
        await _publish(rig, AccountActivatedEvent(account_id=ACCT, activated_by="test"))
        await until(lambda: not rig.sup().state.account_suspended)
        if late == "after_resume":
            held.gate.set()
            await until(landed)
        await rig.seed("ord-2")
        await _publish(rig, _suspended())
        if late == "next_sweep":
            await until(lambda: held.entered == 2 and len(manager._settling) == 1)
            held.gate.set()
            await until(landed)
        await until(
            lambda: (
                len(rig.notes(SWEEP_TITLE)) == 2
                and manager._settling == set()
                and manager._suspension_cleanups == {}
            )
        )
    finally:
        held.gate.set()
    first, second = rig.notes(SWEEP_TITLE)
    assert "스탑 주문 만료: 0건" in first.message
    assert "스탑 주문 만료: 0건" in second.message
    assert rig.cancel_seen == ["ord-1", "ord-2"]
    assert LATE_STOP_LOG in caplog.messages


async def test_the_account_sweep_has_no_deadline_and_reports_after_the_broker(
    rig: Rig,
) -> None:
    """표 2행: 계좌의 정리는 기한이 없다 — 증권사의 취소를 기다리는 동안 가짜 시계에
    잠든 것이 없고 결과 알림도 없으며, 증권사가 답하면 한 건 낸다."""
    await make_bot(rig)
    await rig.seed("ord-1")
    rig.cancel_gate = asyncio.Event()
    await _publish(rig, _suspended())
    await until(lambda: rig.cancel_seen == ["ord-1"])
    cleanup = rig.manager._suspension_cleanups[ACCT]
    rig.clock.wake_including_deadlines()
    assert rig.clock.describe() == []
    assert not cleanup.done()
    assert rig.notes(SWEEP_TITLE) == []
    rig.cancel_gate.set()
    await until(lambda: cleanup.done())
    assert len(rig.notes(SWEEP_TITLE)) == 1
