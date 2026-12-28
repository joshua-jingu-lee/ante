"""실전의 미할당과 증권사의 현금의 상태 기반 속성 테스트 (#3971).

체결이 증권사의 현금과 봇의 예산에 따로 반영되는 임의의 차례에서, 분수로 따로 센 장부와
견준다. 원화와 달러, 적힌 수수료의 셋(0, 계좌의 요율, 실제와 같음), 미체결의 매수가
현금에서 미리 빠지는가를 예마다 고른다.

- 걸음마다 미할당과 봇의 가용과 예약의 합은 「합의 기준」과 같다. 기준은 판단할 수 있는
  동기화와 수동 잔고 설정이면 그 현금, 정산이면 그 몫을 더한 값, 정산을 기다리는 매수가
  있는 삭제면 그 금액을 뺀 값, 재시작이면 마지막으로 저장된 계좌 잔고이고, 나머지는
  그대로다.
- 판단할 수 있는 동기화의 바로 뒤에 미할당이 참값에서 벗어난 값은 그때 한쪽만 반영된
  체결의 몫의 합이다. 참값은 둘 다 반영된 체결만 센 현금에서 봇의 몫을 뺀 값이고, 적힌
  비용과 금액이 실제와 다른 만큼(쌓인 채 남는 몫)이 이미 들어 있다.
- 판단할 수 없는 동기화는 미할당을 바꾸지 않고, 동기화 한 번은 봇의 다섯 값을 바꾸지
  않는다.
"""

from __future__ import annotations

import asyncio
import itertools
import shutil
import tempfile
from collections.abc import Awaitable
from dataclasses import dataclass
from fractions import Fraction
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
)

from ante.core.database import Database
from ante.treasury.exceptions import TreasuryError
from tests.unit._live_cash_rig import Bank, CashRig, Fill
from tests.unit._treasury_amounts_rig import BOT, OTHER

BOTS = (BOT, OTHER)
OPENING = {"KRW": 10_000_000, "USD": 10_000}
CENTS = {"KRW": 1, "USD": 100}
RATES = {
    "KRW": {"buy": 0.00015, "sell": 0.00195},
    "USD": {"buy": 0.0025, "sell": 0.0025206},
}
ACTUAL = {
    "KRW": {"buy": 0.00014, "sell": 0.0018},
    "USD": {"buy": 0.0007, "sell": 0.0007206},
}
THEN = ("sync", "sync", "zero", "nothing", "restart", "delete", "delete and restart")
"체결의 바로 뒤에 일어나는 일."


@dataclass
class Order:
    bot: str
    quantity: int
    price: float
    filled: int = 0


@dataclass
class Seen:
    """체결 하나와 그것을 본 쪽. ``owned`` 가 거짓이면 그 몫을 가질 봇이 없다."""

    fill: Fill
    total: int
    recorded: bool = False
    bot: bool = False
    bank: bool = False
    owned: bool = True


class CashMachine(RuleBasedStateMachine):
    """실전의 계좌 하나와 봇 둘."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="ante-prop-cash-"))
        self._runner = asyncio.Runner()
        self._db = Database(str(self._tmp / "cash.db"))
        self._run(self._db.connect())
        self._names = itertools.count()
        self.orders: dict[str, Order] = {}
        self.fills: list[Seen] = []
        self.steps = 0

    def _run(self, awaited: Awaitable[Any]) -> Any:
        async def wrap() -> Any:
            return await awaited

        return self._runner.run(wrap())

    def teardown(self) -> None:
        try:
            self._run(self._db.close())
        finally:
            self._runner.close()
            shutil.rmtree(self._tmp, ignore_errors=True)

    @initialize(
        currency=st.sampled_from(("KRW", "USD")),
        fee=st.sampled_from(("zero", "rate", "actual")),
        early=st.booleans(),
    )
    def opening(self, currency: str, fee: str, early: bool) -> None:
        self.currency, self.fee = currency, fee
        self.bank = Bank(float(OPENING[currency]), early=early)
        self.rig = CashRig(self._db, self.bank, currency)
        self._run(self.rig.ready(**{bot: OPENING[currency] * 0.3 for bot in BOTS}))
        self.put = self.bank.cash
        "입금과 출금만 센 현금."
        self.basis = self.saved = self.bank.cash

    # ── 도우미 ──

    @property
    def room(self) -> Fraction:
        """반올림이 남길 수 있는 폭. 걸음마다 0의 맞춤의 폭(#3944)의 둘이다."""
        return Fraction(2, 1_000_000) * (self.steps + 1)

    def _near(self, actual: Fraction | float, expected: Fraction | float) -> bool:
        return abs(Fraction(actual) - Fraction(expected)) <= self.room

    def _five(self) -> dict[str, Any]:
        return {b.bot_id: self.rig.five(b.bot_id) for b in self._budgets()}

    def _budgets(self) -> list[Any]:
        return list(self.rig.treasury.list_budgets())

    def _allowed(self, awaited: Awaitable[Any]) -> None:
        try:
            self._run(awaited)
        except TreasuryError:
            pass

    def _cents(self, amount: float) -> float:
        cents = CENTS[self.currency]
        return int(amount * cents) / cents

    # ── 예산 ──

    @rule(
        how=st.sampled_from(("allocate", "allocate", "deallocate", "target")),
        bot=st.sampled_from(BOTS),
        tenths=st.integers(1, 10),
    )
    def budget(self, how: str, bot: str, tenths: int) -> None:
        """배정, 회수, 또는 목표 금액으로의 변경."""
        treasury = self.rig.treasury
        have = (
            treasury.unallocated if how == "allocate" else treasury.get_available(bot)
        )
        amount = self._cents(have * tenths / 10)
        if amount <= 0:
            return
        if how == "target":
            target = self.rig.five(bot)[0] - amount * (1 if tenths % 2 else -1)
            self._allowed(treasury.update_budget(bot, max(target, 0.0)))
            return
        self._allowed(getattr(treasury, how)(bot, amount))

    @rule(bot=st.sampled_from(BOTS), restart=st.booleans())
    def delete(self, bot: str, restart: bool) -> None:
        self._delete(bot)
        if restart:
            self._restart()

    def _delete(self, bot: str) -> None:
        """봇의 삭제. 그 봇의 남은 체결은 가질 봇이 없다."""
        if self.rig.treasury.get_budget(bot) is None:
            return
        mine = [s for s in self.fills if s.fill.bot == bot and s.owned]
        waiting = [s for s in mine if s.recorded and not s.bot and s.fill.side == "buy"]
        self._run(self.rig.treasury.release_budget(bot))
        self.basis += sum((s.fill.settled for s in waiting), Fraction(0))
        for name in [n for n, order in self.orders.items() if order.bot == bot]:
            del self.orders[name]
            self.bank.open.pop(name, None)
        for seen in mine:
            seen.owned = False
            if not seen.bot:
                self._settle(seen)

    # ── 주문과 체결 ──

    @rule(
        side=st.sampled_from(("buy", "sell")),
        bot=st.sampled_from(BOTS),
        size=st.tuples(st.integers(1, 9), st.integers(1, 4), st.integers(1, 4)),
        prices=st.tuples(st.integers(0, 2), st.sampled_from((0, 0, 1))),
        seen_by=st.sampled_from(("nobody", "record", "bank", "bot", "both", "both")),
        then=st.sampled_from(THEN),
    )
    def trade(
        self,
        side: str,
        bot: str,
        size: tuple[int, int, int],
        prices: tuple[int, int],
        seen_by: str,
        then: str,
    ) -> None:
        """주문과 체결 하나, 그것을 본 쪽, 바로 뒤에 일어나는 일.

        수량보다 적게 체결된 매수는 열린 채 남아 ``execute`` 와 ``cancel`` 이 잇는다.
        """
        treasury = self.rig.treasury
        if treasury.get_budget(bot) is None:
            self._allowed(treasury.allocate(bot, OPENING[self.currency] / 10))
        if treasury.get_budget(bot) is None:
            return
        tenths, quantity, filled = size
        have = max(treasury.get_available(bot), 100.0)
        price = max(self._cents(have * tenths / 10 / quantity), 1.0)
        filled = min(filled, quantity)
        if side == "buy":
            name = f"ord-{next(self._names)}"
            rate = RATES[self.currency]["buy"]
            if not self._run(self.rig.order(name, quantity, price, rate, bot)):
                return
            self.orders[name] = Order(bot, quantity, price)
            self._execute_order(name, filled, *prices)
        else:
            name = f"sale-{next(self._names)}"
            self._execute(name, "sell", filled, price, prices[1], bot, filled)
        seen = self.fills[-1]
        if seen_by in ("bank", "both"):
            self._bank(seen)
        if seen_by == "record":
            self._record(seen)
        if seen_by in ("bot", "both"):
            self._catch_up(seen)
        if then in ("delete", "delete and restart"):
            self._delete(bot)
            self.the_sum_is_the_basis()
        if then in ("restart", "delete and restart"):
            self._restart()
            self.the_sum_is_the_basis()
        if then != "nothing":
            self._sync(0.0 if then == "zero" else None)

    @precondition(lambda self: self.orders)
    @rule(
        data=st.data(),
        prices=st.tuples(st.integers(0, 2), st.sampled_from((0, 0, 1))),
    )
    def execute(self, data: st.DataObject, prices: tuple[int, int]) -> None:
        """열린 매수의 다음 체결. 아직 어느 쪽도 반영하지 않았다."""
        name = data.draw(st.sampled_from(sorted(self.orders)), "order")
        order = self.orders[name]
        left = order.quantity - order.filled
        self._execute_order(name, data.draw(st.integers(1, left), "quantity"), *prices)

    def _execute_order(self, name: str, quantity: int, better: int, apart: int) -> None:
        order = self.orders[name]
        price = self._cents(order.price * (1 - better / 100)) or order.price
        order.filled += quantity
        self._execute(name, "buy", quantity, price, apart, order.bot, order.filled)
        if order.filled == order.quantity:
            del self.orders[name]

    def _catch_up(self, seen: Seen) -> None:
        """봇의 쪽은 앞의 체결부터 차례로 반영한다."""
        for one in self.fills[: self.fills.index(seen) + 1]:
            if not one.bot:
                self._settle(one)

    def _execute(
        self,
        name: str,
        side: str,
        quantity: int,
        price: float,
        apart: int,
        bot: str,
        total: int,
    ) -> None:
        """``apart`` 는 적힌 가격이 실제보다 큰 폭이다."""
        booked = price + apart / CENTS[self.currency]
        actual = quantity * price * ACTUAL[self.currency][side]
        recorded = {
            "zero": 0.0,
            "rate": quantity * booked * RATES[self.currency][side],
            "actual": actual,
        }[self.fee]
        fill = Fill(name, side, quantity, price, actual, booked, recorded, bot)
        self.fills.append(Seen(fill, total))

    @precondition(lambda self: any(not s.bank for s in self.fills))
    @rule(data=st.data())
    def bank_sees(self, data: st.DataObject) -> None:
        """증권사의 현금이 기다리던 체결 하나를 반영한다. 차례는 매이지 않는다."""
        waiting = [s for s in self.fills if not s.bank]
        self._bank(waiting[data.draw(st.integers(0, len(waiting) - 1), "fill")])

    def _bank(self, seen: Seen) -> None:
        seen.bank = True
        fill = seen.fill
        left = Fraction(0)
        if fill.order in self.bank.open:
            left = max(left, self.bank.open[fill.order] - self._limit(seen))
        self.rig.bank_sees(fill, left)

    def _limit(self, seen: Seen) -> Fraction:
        order = self.orders.get(seen.fill.order)
        if order is None:
            return self.bank.open[seen.fill.order]
        return seen.fill.quantity * Fraction(order.price)

    @precondition(lambda self: any(not s.bot for s in self.fills))
    @rule(count=st.integers(1, 3), settled=st.sampled_from((True, True, False)))
    def bot_sees(self, count: int, settled: bool) -> None:
        """봇의 쪽이 앞에서부터 반영한다. ``settled`` 가 거짓이면 기록까지만 간다."""
        for seen in [s for s in self.fills if not s.bot][:count]:
            self._record(seen)
            if settled:
                self._settle(seen)

    def _record(self, seen: Seen) -> None:
        if not seen.recorded:
            self._run(self.rig.record(seen.fill, seen.total))
            seen.recorded = True

    def _settle(self, seen: Seen) -> None:
        self._record(seen)
        self._run(self.rig.settle(seen.fill, seen.total))
        seen.bot = True
        if seen.owned:
            self.basis += seen.fill.settled

    @precondition(lambda self: self.orders)
    @rule(data=st.data())
    def cancel(self, data: st.DataObject) -> None:
        name = data.draw(st.sampled_from(sorted(self.orders)), "order")
        order = self.orders.pop(name)
        self.bank.open.pop(name, None)
        self._run(self.rig.tracker.mark_terminal(name, "cancelled"))
        self._run(self.rig.cancel(name, order.bot))

    # ── 증권사의 현금 ──

    @rule(tenths=st.integers(-12, 5))
    def deposit(self, tenths: int) -> None:
        """입금이나 출금. 현금이 0이나 음수가 될 수 있다."""
        self._put(Fraction(OPENING[self.currency] * tenths, 10))

    @rule()
    def withdraw_all(self) -> None:
        """답할 현금이 정확히 0이 되게 한다."""
        self._put(-self.bank.reported)

    def _put(self, amount: Fraction) -> None:
        self.bank.cash += amount
        self.put += amount

    @rule(tenths=st.integers(0, 20))
    def set_balance(self, tenths: int) -> None:
        balance = OPENING[self.currency] * tenths / 10
        self._run(self.rig.treasury.set_account_balance(balance))
        self.basis = self.saved = Fraction(balance)

    @rule(answer=st.sampled_from((None, None, None, 0.0, "", float("nan"), "error")))
    def sync(self, answer: object) -> None:
        self._sync(answer)

    @precondition(lambda self: any(not s.bot for s in self.fills))
    @rule()
    def sync_midway(self) -> None:
        """현금을 읽은 뒤 답이 오기 전에 봇이 체결 하나를 반영한다."""
        seen = next(s for s in self.fills if not s.bot)

        async def meanwhile() -> None:
            if not seen.recorded:
                await self.rig.record(seen.fill, seen.total)
            await self.rig.settle(seen.fill, seen.total)
            seen.recorded = seen.bot = True
            self.basis += seen.fill.settled
            self.inside = self._five()

        self.bank.meanwhile = meanwhile
        self._sync(None)

    def _sync(self, answer: object) -> None:
        treasury = self.rig.treasury
        self.inside = self._five()
        idle = treasury.unallocated
        self.bank.answer = OSError("fake") if answer == "error" else answer
        cash = self.bank.answered
        try:
            self._run(self.rig.sync())
        except OSError:
            assert answer == "error"
        else:
            assert answer != "error"
        self.bank.answer = None
        assert self._five() == self.inside, "동기화가 봇의 돈을 바꿨다"
        if answer is not None or cash == 0:
            assert treasury.unallocated == idle, "판단할 수 없는데 미할당이 바뀌었다"
            if answer != "error":
                self.saved = self.basis
            return
        assert isinstance(cash, float)
        self.basis = self.saved = Fraction(cash)
        self._off_by_the_shares()

    def _off_by_the_shares(self) -> None:
        """미할당과 참값의 차이는 한쪽만 반영된 체결의 몫의 합이다."""
        early = sum(self.bank.open.values(), Fraction(0)) if self.bank.early else 0
        alive = [s for s in self.fills if s.owned]
        gone = [s for s in self.fills if not s.owned]
        both = [s.fill for s in alive if s.bank and s.bot]
        cash = self.put - early
        cash += sum((f.paid for f in both), Fraction(0))
        cash += sum((s.fill.paid for s in gone if s.bank), Fraction(0))
        held = sum((Fraction(b.allocated) for b in self._budgets()), Fraction(0))
        held += sum((f.settled for f in both), Fraction(0))
        off = Fraction(self.rig.treasury.unallocated) - (cash - held)
        bank = [s.fill.paid for s in alive if s.bank and not s.bot]
        bot = [s.fill.settled for s in alive if s.bot and not s.bank]
        assert self._near(off, sum(bank, Fraction(0)) - sum(bot, Fraction(0)))
        assert abs(off) <= sum(map(abs, (*bank, *bot)), Fraction(0)) + self.room

    @rule()
    def restart(self) -> None:
        self._restart()

    def _restart(self) -> None:
        """같은 DB로 다시 띄운다. 합은 마지막으로 저장된 계좌 잔고다."""
        before = self._five()
        self._run(self.rig.boot())
        assert self._five() == before
        self.basis = self.saved

    # ── 불변식 ──

    @invariant()
    def the_sum_is_the_basis(self) -> None:
        if not hasattr(self, "basis"):
            return
        self.steps += 1
        total = Fraction(self.rig.treasury.unallocated) + self.rig.held
        assert self._near(total, self.basis), f"{float(total)} != {float(self.basis)}"


TestCashMachine = CashMachine.TestCase
TestCashMachine.settings = settings(max_examples=400, stateful_step_count=20)
