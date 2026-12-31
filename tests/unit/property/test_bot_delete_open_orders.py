"""삭제의 환수가 불린 자리에는 추적기에 열린 그 봇의 주문이 없다는 속성 (#3744).

실제 ``BotManager`` 와 실행기에 명령(시작, 정지, 삭제), 계좌 정지, 가짜 시계의 발화,
취소의 결말(성공, 실패, 늦음), 종료를 넣는다. 추적기와 자금 관리자와 저장소는
메모리의 가짜다(DB와 스레드가 없다). ``release_budget`` 이 불린 그 자리에서 열린 것으로
기록된 그 봇의 주문이 0인지 본다.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from ante.account.errors import AccountSuspendedError
from ante.bot import BotConfig, BotManager
from ante.bot.exceptions import BotError, BotStateConflict
from ante.bot.lifecycle import STEP_DEADLINE_SECONDS, Stage, is_deleting
from ante.eventbus import EventBus
from ante.eventbus.events import AccountSuspendedEvent, OrderCancelEvent
from ante.strategy import StrategyContext
from tests.unit._bot_supervisor_fakes import stop_all_waiting, wait_closing
from tests.unit.property.test_bot_supervised_machine import FakeDb, _Heard
from tests.unit.test_bot_manager_supervised import (
    Clock,
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Idle,
)

ACCT = "acc-test"
BOT = "bot-p"
OTHER = "bot-q"
BUDGET = 1_000.0
COMMAND_LIMIT = 8
ORDER_LIMIT = 5
COMMANDS = ("start", "stop", "delete", "delete", "delete")
OWNERS = ((BOT,), (BOT, BOT), (OTHER, BOT), (BOT, OTHER))
ANSWERS = ("cancelled", "refused", "late", "late")
OPEN = frozenset({"open", "partially_filled"})


@dataclasses.dataclass
class Order:
    """추적기의 한 행에서 취소의 길이 읽는 것."""

    order_id: str
    status: str
    bot_id: str = BOT
    account_id: str = ACCT
    strategy_id: str = "s-p"
    number_unknown: bool = False
    order_type: str = "limit"


class FakeTracker:
    """메모리의 추적기."""

    def __init__(self) -> None:
        self.rows: dict[str, Order] = {}
        self.submissions = SimpleNamespace(unseen=lambda _: False)

    async def get(self, order_id: str) -> Order | None:
        row = self.rows.get(order_id)
        return None if row is None else dataclasses.replace(row)

    async def get_open_orders(self, account_id: str) -> list[Order]:
        return [dataclasses.replace(r) for r in self.rows.values() if r.status in OPEN]

    def closable(self, records: list[Any]) -> set[str]:
        return set()

    async def close_held(self, account_id: str, bot_id: str, unseen: Any) -> None:
        """보류된 주문이 없다."""

    def add(self, status: str, bot_id: str) -> None:
        order_id = f"o{len(self.rows)}"
        self.rows[order_id] = Order(order_id, status, bot_id)

    def left(self) -> list[str]:
        """열린 그 봇의 주문(같은 계좌의 다른 봇의 것은 세지 않는다)."""
        rows = self.rows.values()
        return [r.order_id for r in rows if r.status in OPEN and r.bot_id == BOT]


class FakeTreasuries:
    """예산 하나를 가진 자금 관리자. 환수가 불린 자리의 열린 주문을 적는다."""

    def __init__(self, tracker: FakeTracker) -> None:
        self.tracker = tracker
        self.budget = BUDGET
        self.refunds: list[list[str]] = []

    def get(self, account_id: str) -> FakeTreasuries:
        return self

    def list_all(self) -> list[FakeTreasuries]:
        return [self]

    async def release_budget(self, bot_id: str) -> float:
        self.refunds.append(self.tracker.left())
        released, self.budget = self.budget, 0.0
        return released

    async def reclaim_bot_reservations(self, bot_id: str) -> float:
        return 0.0


class Reached:
    """환수를 시도한 자리에 열린 주문이 있던 횟수와, 그 취소가 끝나지 않은 횟수."""

    left = 0
    unfinished = 0


class OpenOrdersMachine(RuleBasedStateMachine):
    """삭제와 취소의 결말과 시계를 섞고 환수의 자리마다 열린 주문을 본다."""

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.clock = Clock()
        self.commands: list[asyncio.Task[Any]] = []
        self.answer = "late"
        self.waiting: list[asyncio.Future[str]] = []
        self.flying: dict[str, int] = {}
        self.most = 0
        self.closed = False

    def _run(self, coro: Coroutine[Any, Any, Any]) -> Any:
        return self.loop.run_until_complete(coro)

    async def _drain(self) -> None:
        for _ in range(4):
            for _ in range(25):
                await asyncio.sleep(0)
            if not self.supervisor._closed:
                await self.supervisor.join()

    async def _cancel(self, event: OrderCancelEvent) -> None:
        """증권사의 자리: 지금의 답을 주거나, 늦으면 결말이 올 때까지 붙든다."""
        order_id, answer = event.order_id, self.answer
        self.flying[order_id] = self.flying.get(order_id, 0) + 1
        self.most = max(self.most, self.flying[order_id])
        try:
            if answer == "late":
                future: asyncio.Future[str] = self.loop.create_future()
                self.waiting.append(future)
                answer = await future
            row = self.tracker.rows[order_id]
            if answer == "cancelled" and row.status in OPEN:
                row.status = "cancelled"
        finally:
            self.flying[order_id] -= 1

    @initialize(owners=st.sampled_from(OWNERS))
    def boot(self, owners: tuple[str, ...]) -> None:
        self.tracker = FakeTracker()
        for bot_id in owners:
            self.tracker.add("open", bot_id)
        self.treasuries = FakeTreasuries(self.tracker)
        self.bus = EventBus()
        self.bus.subscribe(OrderCancelEvent, self._cancel)

        async def start() -> None:
            manager = BotManager(
                eventbus=self.bus,
                db=FakeDb(),  # type: ignore[arg-type]
                treasury_manager=self.treasuries,  # type: ignore[arg-type]
                order_tracker=self.tracker,  # type: ignore[arg-type]
                sleep=self.clock.sleep,
            )
            self.manager = manager
            await manager.initialize()
            config = BotConfig(bot_id=BOT, strategy_id="s-p", account_id=ACCT)
            ctx = StrategyContext(
                bot_id=BOT,
                data_provider=FakeDataProvider(),
                portfolio=FakePortfolioView(),
                order_view=FakeOrderView(),
            )
            await manager.create_bot(config, Idle, ctx)
            self.supervisor = manager._supervisors[BOT]
            self._count_refunds(manager._executors[BOT])
            await self._drain()

        self._run(start())

    def _count_refunds(self, executor: Any) -> None:
        """환수를 시도한 자리에서 열린 주문을 센다(환수가 불렸는지와 무관하다)."""
        refund = executor._refund

        async def counted() -> None:
            left = self.tracker.left()
            Reached.left += bool(left)
            Reached.unfinished += any(self.flying.get(o, 0) for o in left)
            await refund()

        executor._refund = counted

    def teardown(self) -> None:
        try:
            if not hasattr(self, "supervisor"):
                return
            heard = _Heard()
            logger = logging.getLogger("ante.bot")
            logger.addHandler(heard)
            try:
                self._run(self._shut())
            finally:
                logger.removeHandler(heard)
            assert heard.hits == [], f"정리가 상한이나 기한에 닿았다: {heard.hits}"
            self.no_refund_while_an_order_is_open()
            self.one_cancel_per_order()
        finally:
            self.loop.close()

    async def _shut(self) -> None:
        self._refuse_all()
        if not self.closed:
            await self._drain()
            await stop_all_waiting(self.manager, self.clock)
        answers = asyncio.gather(*self.commands, return_exceptions=True)
        await wait_closing(answers, self.clock)
        for task in self.commands:
            error = task.exception()
            known = (BotError, AccountSuspendedError)
            assert error is None or isinstance(error, known), error

    def _refuse_all(self) -> None:
        """붙든 취소와 앞으로의 취소를 모두 거절로 끝낸다."""
        self.answer = "refused"
        for future in self.waiting:
            if not future.done():
                future.set_result("refused")

    @precondition(
        lambda self: (
            not self.closed
            and not is_deleting(self.supervisor.state)
            and len(self.tracker.rows) < ORDER_LIMIT
        )
    )
    @rule(status=st.sampled_from(sorted(OPEN)), bot_id=st.sampled_from((BOT, OTHER)))
    def order(self, status: str, bot_id: str) -> None:
        """그 봇이나 같은 계좌의 다른 봇의 열린 주문 하나를 추적기에 적는다."""
        self.tracker.add(status, bot_id)

    @rule(answer=st.sampled_from(ANSWERS))
    def broker(self, answer: str) -> None:
        """이 뒤의 취소에 증권사가 줄 답을 고른다."""
        self.answer = answer

    @precondition(lambda self: not self.closed and len(self.commands) < COMMAND_LIMIT)
    @rule(kind=st.sampled_from(COMMANDS))
    def command(self, kind: str) -> None:
        """관리자의 명령 하나를 띄운다(답을 기다리지 않는다)."""
        calls = {
            "start": self.manager.start_bot,
            "stop": self.manager.stop_bot,
            "delete": self.manager.delete_bot,
        }

        async def put() -> None:
            self.commands.append(asyncio.ensure_future(calls[kind](BOT)))
            await self._drain()

        self._run(put())

    @precondition(lambda self: not self.closed)
    @rule()
    def suspend(self) -> None:
        """계좌 정지: 봇의 정지와 계좌의 주문 정리를 띄운다."""

        async def put() -> None:
            await self.bus.publish(
                AccountSuspendedEvent(account_id=ACCT, reason="t", suspended_by="t")
            )
            await self._drain()

        self._run(put())

    @precondition(lambda self: self.clock.live(STEP_DEADLINE_SECONDS) > 0)
    @rule()
    def deadline(self) -> None:
        """지금 단계의 기한을 넘긴다."""

        async def go() -> None:
            self.clock.fire(STEP_DEADLINE_SECONDS)
            await self._drain()

        self._run(go())

    @precondition(lambda self: any(not f.done() for f in self.waiting))
    @rule(answer=st.sampled_from(("cancelled", "refused")))
    def settle(self, answer: str) -> None:
        """붙든 취소 하나의 결말이 온다."""

        async def go() -> None:
            next(f for f in self.waiting if not f.done()).set_result(answer)
            await self._drain()

        self._run(go())

    @precondition(lambda self: self.tracker.left() != [])
    @rule()
    def fill(self) -> None:
        """열린 주문 하나의 체결이 반영되어 닫힌다."""
        self.tracker.rows[self.tracker.left()[0]].status = "filled"

    @precondition(lambda self: not self.closed and self.commands != [])
    @rule()
    def shutdown(self) -> None:
        """서버를 닫는다. 붙든 취소는 닫는 사이에 거절로 끝난다."""

        async def go() -> None:
            closing = asyncio.ensure_future(self.manager.stop_all())
            await asyncio.sleep(0)
            self._refuse_all()
            await wait_closing(closing, self.clock)

        self.closed = True
        self._run(go())

    @invariant()
    def no_refund_while_an_order_is_open(self) -> None:
        if hasattr(self, "treasuries"):
            assert all(left == [] for left in self.treasuries.refunds)

    @invariant()
    def one_cancel_per_order(self) -> None:
        assert self.most <= 1


SETTINGS = settings(max_examples=200, stateful_step_count=30, deadline=None)


@pytest.mark.deadline_fact("step", "규칙 deadline이 단계의 기한을 깨운다")
def test_no_refund_while_an_order_is_open() -> None:
    Reached.left = Reached.unfinished = 0
    run_state_machine_as_test(OpenOrdersMachine, settings=SETTINGS)
    assert Reached.left > 0 and Reached.unfinished > 0


@pytest.mark.deadline_fact("step", "정해진 예가 단계의 기한을 깨운다")
@pytest.mark.parametrize("ending", ["cancelled", "refused"])
def test_a_refund_tried_before_the_cancel_ends_is_refused(ending: str) -> None:
    """정해진 예: 끝나지 않은 취소를 두고 환수를 시도하는 자리에 닿고, 거부된다."""
    Reached.left = Reached.unfinished = 0
    machine = OpenOrdersMachine()
    try:
        machine.boot(owners=(OTHER, BOT))
        machine.command("delete")
        machine.deadline()
        assert Reached.unfinished == 1
        assert machine.treasuries.refunds == []
        assert machine.supervisor.state.stage is Stage.DELETE_STALLED
        assert isinstance(machine.commands[0].exception(), BotStateConflict)
        machine.settle(ending)
        machine.broker("cancelled")
        machine.command("delete")
        assert machine.commands[1].exception() is None
        assert machine.supervisor.state.stage is Stage.DELETED
        assert machine.treasuries.refunds[0] == []
        assert machine.treasuries.budget == 0.0
    finally:
        machine.teardown()
