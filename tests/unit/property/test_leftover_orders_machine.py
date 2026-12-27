"""멈춘 봇의 남은 주문의 다시 취소를 따로 적은 단순한 모형과 견주는 속성 (#3957).

실제 봇 관리자, 게이트웨이, 추적기, 자금, 국내 어댑터와 SQLite DB에 내기, 멈춤, 시작,
계좌의 정지와 활성화, 삭제, 재기동, 체결, 멈춘 뒤의 후속 주문, 날의 바뀜, 저장의 실패,
다른 정리와의 겹침, 회차를 임의의 열로 넣는다. 다시 낸 취소마다 그 주문이 모형의
대상인지 보고, 끝에 증권사가 받는 채로 두 회차가 지나면 모형의 대상이 0인지 본다.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections import Counter
from collections.abc import Coroutine
from datetime import timedelta
from pathlib import Path
from typing import Any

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

from ante.account.models import AccountStatus
from ante.bot.exceptions import BotError
from ante.broker.fill_scheduler import business_date_kst
from ante.core import clock
from ante.eventbus.events import (
    AccountActivatedEvent,
    AccountSuspendedEvent,
    OrderCancelEvent,
)
from tests.unit._async_test_utils import until
from tests.unit._leftover_rig import launch, relisted, rounds
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    KST,
    LOT,
    NO,
    Desk,
    Hands,
    signal,
    stop_limit,
    within,
)

SEEN: Counter[str] = Counter()
"견준 것이 비지 않았는지 볼 수: 예, 다시 낸 취소, 겹침, 규칙."
ANSWERS = st.sampled_from(["ok", "refused", "silent"])
FAILING = st.sampled_from(["refused", "refused", "silent", "silent", "ok"])
"처음의 정리의 답: 남는 주문이 있어야 다시 취소할 것이 생긴다."
RARELY = st.integers(0, 5).map(lambda n: n == 0)


class Model:
    """대상의 단순한 모형. 때는 일이 일어난 차례의 수다."""

    def __init__(self) -> None:
        self.now = 0
        self.orders: dict[str, tuple[int, str]] = {}
        self.running = True
        self.stalled = False
        self.gone = False
        self.suspended = False
        self.stopped_at: int | None = None
        self.restored = False
        self.saved: int | None = None
        "저장된 정지의 때. 실행이 저장돼 있으면 없다."

    def tick(self) -> int:
        self.now += 1
        return self.now

    def owed(self, today: str) -> set[str]:
        if self.gone or self.running:
            return set()
        alive = {o: at for o, (at, day) in self.orders.items() if day == today}
        if self.stalled or self.suspended:
            return set(alive)
        stop = self.stopped_at
        if stop is None:
            return set()
        if self.restored and any(at > stop for at, _ in self.orders.values()):
            return set()
        return {o for o, at in alive.items() if at < stop}


class LeftoverMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.dir = tempfile.TemporaryDirectory()
        self.hands = Hands(Path(self.dir.name) / "ledger.db")
        self.old = clock.set_clock(self.hands.clock)
        self.model = Model()
        self.wrong: list[str] = []
        self.halted_at = float("-inf")
        "마지막 정지, 계좌 정지, 삭제의 때."

    def run(self, work: Coroutine[Any, Any, Any]) -> Any:
        return self.loop.run_until_complete(work)

    @property
    def desk(self) -> Desk:
        return self.hands.opened[-1]

    def today(self) -> str:
        return business_date_kst(clock.now(None).astimezone())

    def advance(self) -> None:
        SEEN["rule"] += 1
        self.hands.clock.advance(1)
        self.model.tick()

    def watch(self) -> None:
        def see(event: Any) -> None:
            SEEN["retry"] += bool(event.retry)
            if event.retry and event.order_id not in self.model.owed(self.today()):
                self.wrong.append(event.order_id)
            if event.retry and clock.monotonic() - self.halted_at < 60:
                self.wrong.append(f"이른 취소: {event.order_id}")

        self.desk.bus.subscribe(OrderCancelEvent, see, priority=1000)

    def answers(self, answer: str) -> None:
        given = {"ok": None, "refused": NO, "silent": TimeoutError}[answer]
        self.desk.exchange.cancels = [] if given is None else [given] * 200

    async def sync(self) -> None:
        """추적기의 열린 주문을 모형에 적는다."""
        opened = {r.order_id: r for r in await self.desk.open_orders()}
        for order_id, r in opened.items():
            self.model.orders.setdefault(order_id, (self.model.now, r.submitted_date))

    @initialize()
    def boot(self) -> None:
        SEEN["example"] += 1
        self.run(self.hands.boot())
        self.watch()

    @precondition(lambda self: self.model.running and not self.model.gone)
    @rule(kind=st.sampled_from(["limit", "stop_limit"]))
    def place(self, kind: str) -> None:
        self.advance()
        order = signal("limit") if kind == "limit" else stop_limit("sell")
        self.run(self.desk.give(signal("limit"), order))
        self.run(self.sync())

    @precondition(lambda self: not self.model.gone and not self.model.suspended)
    @precondition(lambda self: not self.model.running and not self.model.stalled)
    @precondition(lambda self: self.desk.bot.strategy is not None)
    @rule()
    def follow_up(self) -> None:
        self.advance()
        self.run(self.desk.enter("fill", stop_limit("sell")))
        self.run(self.sync())

    @precondition(lambda self: self.model.running and not self.model.gone)
    @rule(answer=FAILING, saved=RARELY.map(lambda rare: not rare))
    def stop(self, answer: str, saved: bool) -> None:
        self.advance()
        self.answers(answer)
        self.saving(saved)
        self.halted_at = clock.monotonic()
        self.run(self.desk.stop())
        self.saving(True)
        model = self.model
        model.running, model.restored = False, False
        model.stopped_at = model.now
        if saved:
            model.saved = model.now
        self.answers("ok")
        self.advance()

    @precondition(lambda self: self.model.running and not self.model.gone)
    @rule(answer=st.sampled_from(["refused", "silent"]), halt=st.booleans())
    def strand(self, answer: str, halt: bool) -> None:
        """주문을 내고 그 취소가 실패하는 정지나 계좌 정지를 한다."""
        self.place("limit")
        if halt and not self.model.suspended:
            self.suspend(answer)
        else:
            self.stop(answer, True)

    def saving(self, works: bool) -> None:
        """바라는 상태의 저장이 되거나 실패하게 한다."""
        store = self.desk.manager._desired  # type: ignore[union-attr]
        store.__dict__.pop("save", None)

        async def broken(*_: Any, **__: Any) -> None:
            raise OSError("가짜 저장 실패")

        if not works:
            store.save = broken  # type: ignore[method-assign]

    @precondition(lambda self: not self.model.gone and not self.model.running)
    @precondition(lambda self: not self.model.suspended and not self.model.stalled)
    @rule(saved=st.booleans())
    def start(self, saved: bool) -> None:
        self.advance()
        self.saving(saved)
        self.run(within(self.desk.manager.start_bot(BOT)))  # type: ignore[union-attr]
        self.saving(True)
        self.model.running, self.model.stopped_at = True, None
        if saved:
            self.model.saved = None

    async def _suspend(self, sweep: bool = True) -> None:
        desk = self.desk
        desk.account.status = AccountStatus.SUSPENDED
        event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
        await within(desk.bus.publish(event))
        if sweep:
            await desk.swept()

    def suspended(self) -> None:
        model = self.model
        if model.running:
            model.stopped_at = model.saved = model.now
            model.running, model.restored = False, False
        model.suspended = True

    @precondition(lambda self: not self.model.suspended and not self.model.gone)
    @rule(answer=FAILING)
    def suspend(self, answer: str) -> None:
        self.advance()
        self.answers(answer)
        self.halted_at = clock.monotonic()
        self.run(self._suspend())
        self.suspended()
        self.answers("ok")
        self.advance()

    @precondition(lambda self: self.model.suspended and not self.model.gone)
    @rule()
    def activate(self) -> None:
        self.advance()
        self.desk.account.status = AccountStatus.ACTIVE
        self.run(self.desk.bus.publish(AccountActivatedEvent(account_id=ACCOUNT)))
        manager = self.desk.manager
        assert manager is not None
        self.run(within(manager._supervisors[BOT].join()))
        self.model.suspended = False

    @precondition(lambda self: not self.model.gone and bool(self.model.orders))
    @rule(answer=FAILING, now=RARELY)
    def delete(self, answer: str, now: bool) -> None:
        if not now:
            return
        self.advance()
        self.answers(answer)
        manager = self.desk.manager
        assert manager is not None
        self.halted_at = clock.monotonic()
        try:
            self.run(within(manager.delete_bot(BOT)))
        except BotError:
            self.model.stalled = True
        else:
            self.model.gone = True
        self.model.running = False
        self.answers("ok")

    @precondition(lambda self: not self.model.gone and not self.model.stalled)
    @rule()
    def restart(self) -> None:
        self.advance()
        model = self.model
        if model.suspended:
            return
        self.run(relisted(self.hands))
        self.watch()
        model.running = False
        model.stopped_at, model.restored = model.saved, True

    @precondition(lambda self: self.model.orders)
    @rule(data=st.data())
    def fill(self, data: st.DataObject) -> None:
        exchange = self.desk.exchange
        opened = [
            n
            for n, o in exchange.orders.items()
            if o.open and o.row["sll_buy_dvsn_cd"] == "02"
        ]
        if opened:
            exchange.fill(LOT, odno=data.draw(st.sampled_from(opened)))
            self.hands.clock.advance(61)
            self.run(self.desk.poll())

    @rule(expired=st.booleans(), now=RARELY)
    def next_day(self, expired: bool, now: bool) -> None:
        if not now:
            return
        self.desk.exchange.close()
        self.hands.clock.advance(24 * 3600)
        self.model.tick()
        if expired:
            work = self.desk.tracker.expire_stale(ACCOUNT, self.today())
            self.run(work)

    @rule(answer=ANSWERS, times=st.sampled_from([1, 2, 2, 3]))
    def sweep(self, answer: str, times: int) -> None:
        self.answers(answer)
        self.run(rounds(self.desk, self.hands, times))
        self.model.tick()
        self.answers("ok")

    @rule(times=st.integers(1, 3))
    def hurry(self, times: int) -> None:
        """느린 회차의 뒤처럼 회차가 1초 만에 잇달아 온다."""
        for _ in range(times):
            self.hands.clock.advance(1)
            self.run(self._launched())
        self.model.tick()

    async def _launched(self) -> None:
        for task in await launch(self.desk):
            await within(task)

    @rule(seconds=st.sampled_from([-3600, -1, 3600]))
    def move_the_clock(self, seconds: int) -> None:
        """벽시계만 옮긴다(날은 바뀌지 않는 만큼)."""
        at = self.hands.clock._at + timedelta(seconds=seconds)
        if at.astimezone(KST).date() == self.hands.clock._at.astimezone(KST).date():
            self.hands.clock._at = at

    @precondition(lambda self: not self.model.gone and not self.model.suspended)
    @precondition(lambda self: bool(self.model.owed(self.today())))
    @rule(first=ANSWERS)
    def suspend_during_a_retry(self, first: str) -> None:
        """다시 낸 취소가 나가 있으면 계좌의 정리와 겹치게 한다."""
        self.advance()
        self.run(self._overlap(first))
        self.suspended()
        self.answers("ok")
        self.advance()

    async def _overlap(self, first: str) -> None:
        desk = self.desk
        await rounds(desk, self.hands, 1)
        self.hands.clock.advance(60)
        desk.exchange.gate.clear()
        try:
            tasks = await launch(desk)
            await until(
                lambda: desk.exchange.waiting or all(t.done() for t in tasks), "겹침"
            )
            if not desk.exchange.waiting:
                desk.exchange.gate.set()
            else:
                SEEN["overlap"] += 1
                self.answers(first)
                self.desk.exchange.cancels = self.desk.exchange.cancels[:1]
            self.halted_at = clock.monotonic()
            await self._suspend(sweep=False)
            manager = desk.manager
            assert manager is not None
            await until(lambda: not manager._settling, "계좌의 정리의 시작")
            for _ in range(20):
                await asyncio.sleep(0)
        finally:
            desk.exchange.gate.set()
        await desk.swept()
        for task in tasks:
            await within(task)

    @invariant()
    def nothing_unowed_was_cancelled(self) -> None:
        assert self.wrong == []

    async def _left(self) -> set[str]:
        opened = {r.order_id for r in await self.desk.open_orders()}
        return opened & self.model.owed(self.today())

    def teardown(self) -> None:
        try:
            if self.hands.opened:
                self.answers("ok")
                self.run(rounds(self.desk, self.hands, 2))
                gone = {n for n, o in self.desk.exchange.orders.items() if not o.open}
                left = self.run(self._dead_excluded(gone))
                assert self.wrong == []
                assert left == set()
                assert self.desk.problems() == []
        finally:
            try:
                for desk in reversed(self.hands.opened):
                    if desk.db._writer is not None:
                        self.run(desk.shut())
            finally:
                clock.set_clock(self.old)
                self.loop.close()
                self.dir.cleanup()

    async def _dead_excluded(self, gone: set[str]) -> set[str]:
        """증권사에서 이미 사라진 주문은 취소되지 않으므로 뺀다(대가 1)."""
        left = await self._left()
        records = [await self.desk.tracker.get(o) for o in left]
        return {r.order_id for r in records if r and r.broker_order_id not in gone}


def test_only_owed_orders_are_cancelled_again_and_all_of_them() -> None:
    SEEN.clear()
    run_state_machine_as_test(
        LeftoverMachine, settings=settings(max_examples=100, stateful_step_count=25)
    )
    assert SEEN["example"] >= 100
    assert SEEN["retry"] >= 50, SEEN
    assert SEEN["overlap"] >= 5, SEEN
