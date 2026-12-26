"""가상 체결과 예산의 등식의 상태 기반 속성 테스트 (#3781).

가상의 매수와 매도, 예약과 예약의 해제를 임의의 기다림의 자리에서 취소하고, 정지의
회수, 재전달, 재기동을 섞는다. 걸음마다 아래를 본다.

- 예산과 예약의 메모리와 DB가 같다
- e2e의 공통 판정(``tests.e2e.judges``)의 등식이 선다. 거래와 예산의 등식(R7)은
  미발행 행이 있는 동안은 판정하지 않으므로, 끝에 재전달한 뒤 한 번 더 본다. 예약과
  추적기의 등식(R4)은 주문 없이 세운 예약에는 서지 않아 빼고, 끝에만 본다

``test_treasury_conservation.py`` 는 Treasury만 올려 거래와의 등식을 보지 않는다. 둘은
짝이다.
"""

from __future__ import annotations

import asyncio
import itertools
import shutil
import tempfile
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
)

from tests.unit._budget_overlap_rig import BOT, SYMBOL, VIRTUAL, Probe, Stack

# 매수의 사슬이 기다리는 자리는 스물 남짓이다. 0은 끊지 않는다.
cuts = st.one_of(st.just(0), st.integers(1, 30))
prices = st.integers(1, 300).map(lambda n: n * 1_000.0)
quantities = st.integers(1, 5).map(float)


class VirtualFillMachine(RuleBasedStateMachine):
    """가상 계좌의 봇 하나에 주문과 예약과 정지와 재기동을 임의의 순서로 건다."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="ante-prop-virtual-"))
        self._runner = asyncio.Runner()
        self._seq = itertools.count()
        self._open(fund=True)

    def _open(self, *, fund: bool = False) -> None:
        stack = Stack(self._tmp / "ledger.db", VIRTUAL)
        self.stack = self._runner.run(stack.open(fund=fund))

    def _cut(self, coro: Coroutine[Any, Any, Any], at: int) -> None:
        self._runner.run(Probe(self.stack.watch, cut_at=at).run(coro))

    def teardown(self) -> None:
        try:
            self._runner.run(self._settle())
            assert self.stack.problems() == []
        finally:
            try:
                self._runner.run(self.stack.close())
            finally:
                self._runner.close()
                shutil.rmtree(self._tmp, ignore_errors=True)

    async def _settle(self) -> None:
        await self.stack.publisher.catch_up_once()
        await self.stack.treasury.reclaim_bot_reservations(BOT)

    @rule(price=prices, quantity=quantities, at=cuts)
    def buy(self, price: float, quantity: float, at: int) -> None:
        order = self.stack.validated(f"o{next(self._seq)}", "buy", price, quantity)
        self._cut(self.stack.bus.publish(order), at)

    @precondition(lambda self: self._holding() > 0)
    @rule(price=prices, quantity=quantities, at=cuts)
    def sell(self, price: float, quantity: float, at: int) -> None:
        quantity = min(quantity, self._holding())
        order = self.stack.validated(f"o{next(self._seq)}", "sell", price, quantity)
        self._cut(self.stack.bus.publish(order), at)

    def _holding(self) -> float:
        held = self.stack.positions.get_positions_sync(BOT)
        return sum(p.quantity for p in held if p.symbol == SYMBOL)

    @rule(amount=prices, at=cuts)
    def reserve(self, amount: float, at: int) -> None:
        order = f"r{next(self._seq)}"
        self._cut(self.stack.treasury.reserve_for_order(BOT, order, amount), at)

    @precondition(lambda self: bool(self.stack.treasury.get_reservations(BOT)))
    @rule(data=st.data(), at=cuts)
    def release(self, data: st.DataObject, at: int) -> None:
        order = data.draw(
            st.sampled_from(sorted(self.stack.treasury.get_reservations(BOT)))
        )
        self._cut(self.stack.treasury.release_reservation(BOT, order), at)

    @rule(redeliver=st.booleans())
    def stop(self, redeliver: bool) -> None:
        """봇의 정지의 회수. 서버가 떠 있으면 끊긴 체결이 재전달된다.

        정산의 발행을 기다리는 매수의 예약만 그대로 남는다 (#3829).
        """
        treasury = self.stack.treasury
        waiting = self._runner.run(self.stack.tracker.awaiting_settlement())
        held = treasury.get_reservations(BOT)
        self._runner.run(treasury.reclaim_bot_reservations(BOT))
        assert treasury.get_reservations(BOT) == {
            order: amount for order, amount in held.items() if order in waiting
        }
        if redeliver:
            self._runner.run(self.stack.publisher.catch_up_once())

    @rule()
    def restart(self) -> None:
        self._runner.run(self.stack.close())
        self._open()
        self._runner.run(self.stack.publisher.catch_up_once())

    @invariant()
    def adds_up(self) -> None:
        found = [
            problem
            for problem in self.stack.problems()
            if not problem.startswith(("R4 ", "미발행 "))
        ]
        assert found == []


TestVirtualFillMachine = VirtualFillMachine.TestCase
TestVirtualFillMachine.settings = settings(max_examples=120, stateful_step_count=30)
