"""예산의 셈이 잔여를 남기지 않는 것의 상태 기반 속성 테스트 (#3944).

임의의 차례의 연산에서 걸음마다 아래를 본다. 원화의 정수와 달러의 소수, 가상과 실전을
예마다 고른다.

- 예약은 주문마다의 항목의 ``fsum`` 과 정확히 같다.
- 가용은 할당과 지출과 회수와 항목에서 센 값과 정확히 같다(0과 허용 오차 안이면 0).
- 예약과 할당과 회수가 옮긴 금액은 그 직전에 가진 금액 이하이고, 모자란 만큼은 허용
  오차 이하다. 거부는 그보다 크게 모자랄 때뿐이다.
- 분수로 따로 센 장부와의 차이는 연산마다 그 앞뒤의 누적의 눈금 하나와 0의 맞춤의 폭
  이하다. 장부는 제품의 누적을 읽지 않는다. 옮긴 금액은 거래 기록과 예약의 항목에서,
  체결의 비용은 제품과 같은 식의 값에서 얻는다.
- 가상의 미할당은 산식과 정확히 같다. 실전의 미할당은 분수의 장부와 같은 상한 안이다.
- 재시작의 앞뒤가 정확히 같다.
"""

from __future__ import annotations

import asyncio
import itertools
import math
import shutil
import tempfile
from collections.abc import Awaitable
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

from ante.account.models import TradingMode
from ante.core.database import Database
from ante.treasury.exceptions import TreasuryError
from tests.unit._treasury_amounts_rig import BOT, KRW, MODES, OTHER, USD, Rig, with_fee

BOTS = (BOT, OTHER)
OVER = (0.0, 0.0, 1e-11, 5e-7, 1.1e-6)
"가진 금액 전부를 부를 때 더 부르는 금액. 마지막은 허용 오차의 밖일 수 있다."
CENTS = {"KRW": 1, "USD": 10_000}
"금액의 가장 작은 단위의 역수."
OPENING = {"KRW": 10_000_000, "USD": 10_000}


def tolerance(*terms: float) -> float:
    """스펙의 허용 오차를 따로 적은 것."""
    return max(1e-6, *(8 * math.ulp(term) for term in terms))


class Ledger:
    """봇 하나의 누적을 분수로 센 장부와, 반올림이 남길 수 있는 폭."""

    def __init__(self) -> None:
        self.sums = {name: Fraction(0) for name in ("allocated", "spent", "returned")}
        self.room = Fraction(0)

    def add(self, name: str, amount: float) -> None:
        before = self.sums[name]
        after = self.sums[name] = before + Fraction(amount)
        self.room += Fraction(math.ulp(float(max(abs(before), abs(after)))))

    def available(self, items: list[float]) -> Fraction:
        sums = self.sums
        held = sum(map(Fraction, items), Fraction(0))
        return sums["allocated"] - sums["spent"] + sums["returned"] - held


class ResidueMachine(RuleBasedStateMachine):
    """한 계좌의 두 봇에 자금의 연산을 임의의 차례로 건다."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = Path(tempfile.mkdtemp(prefix="ante-prop-residue-"))
        self._runner = asyncio.Runner()
        self._db = Database(str(self._tmp / "residue.db"))
        self._run(self._db.connect())
        self._names = itertools.count()
        self.ledgers: dict[str, Ledger] = {}
        self.tracked: dict[str, tuple[str, int, int, float]] = {}
        self.steps = self.last = 0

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
        mode=st.sampled_from(MODES),
        currency=st.sampled_from((KRW, USD)),
        size=st.sampled_from((1, 1_000, 100_000)),
    )
    def opening(
        self, mode: TradingMode, currency: tuple[str, float], size: int
    ) -> None:
        self.code, self.rate = currency
        self.rig = Rig(self._db, mode, self.code)
        self._run(self.rig.open(float(OPENING[self.code] * size)))
        self.live = mode is TradingMode.LIVE
        self._rebase()
        for bot in BOTS:
            self._change(bot, "allocate", float(OPENING[self.code] * size * 3 // 10))

    def _rebase(self) -> None:
        """실전의 미할당의 장부를 지금의 값에서 다시 시작한다."""
        self.idle = Fraction(self.rig.treasury.unallocated)
        self.idle_room = Fraction(0)

    # ── 도우미 ──

    def _part(self, have: float, tenths: int) -> float:
        """가진 금액의 몇 할을 통화의 가장 작은 단위로 자른 금액."""
        cents = CENTS[self.code]
        return math.floor(have * tenths / 10 * cents) / cents

    def _items(self, bot: str) -> list[float]:
        return list(self.rig.treasury.get_reservations(bot).values())

    def _terms(self, bot: str) -> list[float]:
        allocated, _, _, spent, returned = self.rig.five(bot)
        return [allocated, spent, returned]

    def _have(self, bot: str) -> float:
        return float(self.rig.treasury.get_available(bot))

    def _moved(self, want: float, have: float, moved: float, *terms: float) -> None:
        """옮긴 금액은 요청한 금액이거나, 허용 오차 안에서 모자란 가진 금액이다."""
        assert 0 < moved <= have, f"{moved} > 가진 금액 {have}"
        assert moved == want or moved == have
        assert want - moved <= tolerance(want, have, *terms)

    def _refused(self, want: float, have: float) -> None:
        assert have <= 0 or want - have > 1e-6, f"거부됨: {want} (가진 금액 {have})"

    def _change(self, bot: str, name: str, want: float) -> None:
        """할당이나 회수. 옮긴 금액은 거래 기록에서 읽는다."""
        treasury = self.rig.treasury
        idle = treasury.unallocated
        giving = name == "allocate"
        have = idle if giving else self._have(bot)
        known = treasury.get_budget(bot) is not None
        terms = [treasury.account_balance] if giving else self._terms(bot)
        try:
            self._run(getattr(treasury, name)(bot, want))
        except TreasuryError:
            self._refused(want, have)
            return
        kind, moved = self._run(self.rig.logged())[-1]
        assert kind == name
        assert known or giving
        self._moved(want, have, moved, *terms)
        self._book(bot, moved if giving else -moved, idle)

    def _book(self, bot: str, moved: float, idle: float) -> None:
        self.ledgers.setdefault(bot, Ledger()).add("allocated", moved)
        self.idle -= Fraction(moved)
        top = max(abs(idle), abs(self.rig.treasury.unallocated))
        self.idle_room += Fraction(math.ulp(top))

    # ── 예산 ──

    @rule(
        bot=st.sampled_from(BOTS),
        tenths=st.integers(1, 10),
        over=st.sampled_from(OVER),
    )
    def allocate(self, bot: str, tenths: int, over: float) -> None:
        """미할당의 일부, 또는 전부와 끝자리."""
        idle = self.rig.treasury.unallocated
        want = idle + over if tenths == 10 else self._part(idle, tenths)
        if want > 0:
            self._change(bot, "allocate", want)

    @precondition(lambda self: self.ledgers)
    @rule(data=st.data(), tenths=st.integers(1, 11), over=st.sampled_from(OVER))
    def deallocate(self, data: st.DataObject, tenths: int, over: float) -> None:
        """가용의 일부, 또는 전부와 끝자리."""
        bot = self._bot(data)
        have = self._have(bot)
        want = have + over if tenths == 10 else self._part(have, tenths)
        if want > 0:
            self._change(bot, "deallocate", want)

    @precondition(lambda self: self.ledgers)
    @rule(data=st.data(), tenths=st.integers(0, 12))
    def target(self, data: st.DataObject, tenths: int) -> None:
        bot = self._bot(data)
        treasury = self.rig.treasury
        now = self.rig.five(bot)[0]
        want = max(0.0, self._part(now, tenths))
        idle, before = treasury.unallocated, len(self._run(self.rig.logged()))
        try:
            self._run(treasury.update_budget(bot, want))
        except TreasuryError:
            self._refused(abs(want - now), idle if want > now else self._have(bot))
            return
        logged = self._run(self.rig.logged())
        if len(logged) == before:
            assert abs(want - now) <= tolerance(want, now)
            return
        kind, moved = logged[-1]
        self._book(bot, moved if kind == "allocate" else -moved, idle)

    def _bot(self, data: st.DataObject) -> str:
        return str(data.draw(st.sampled_from(sorted(self.ledgers)), "bot"))

    # ── 주문 ──

    @precondition(lambda self: self.ledgers)
    @rule(
        data=st.data(),
        tenths=st.integers(1, 10),
        quantity=st.integers(1, 4),
        tracked=st.sampled_from((True, True, False)),
        over=st.sampled_from(OVER),
    )
    def reserve(
        self,
        data: st.DataObject,
        tenths: int,
        quantity: int,
        tracked: bool,
        over: float,
    ) -> None:
        """지정가의 꼴의 예약. 열 몫이면 가용 전부와 끝자리다."""
        bot = self._bot(data)
        have = self._have(bot)
        price = self._part(have / quantity, tenths)
        want = have + over if tenths == 10 else with_fee(quantity * price, self.rate)
        if want <= 0 or price <= 0:
            return
        name = f"ord-{next(self._names)}"
        terms = self._terms(bot)
        treasury = self.rig.treasury
        if not self._run(treasury.reserve_for_order(bot, name, want)):
            self._refused(want, have)
            assert name not in treasury.get_reservations(bot)
            return
        self._moved(want, have, treasury.get_reservations(bot)[name], *terms)
        if tracked:
            self._run(self.rig.track(name, float(quantity), bot))
            self.tracked[name] = (bot, quantity, 0, price)

    def _cost(self, quantity: int, price: float) -> tuple[float, float]:
        commission = quantity * price * self.rate
        return commission, quantity * price + commission

    @precondition(lambda self: self.tracked)
    @rule(data=st.data(), tenths=st.integers(8, 11))
    def fill(self, data: st.DataObject, tenths: int) -> None:
        """추적하는 주문의 부분이나 전량 체결."""
        name = data.draw(st.sampled_from(sorted(self.tracked)), "order")
        _, quantity, filled, _ = self.tracked[name]
        taken = data.draw(st.integers(1, quantity - filled), "quantity")
        self._fill(name, taken, tenths)

    @precondition(lambda self: self.tracked)
    @rule(tenths=st.integers(8, 11), pieces=st.booleans())
    def fill_rest(self, tenths: int, pieces: bool) -> None:
        """가장 오래된 추적 주문의 나머지를 한 주씩, 또는 한 번에 체결한다."""
        name = next(iter(self.tracked))
        while name in self.tracked:
            _, quantity, filled, _ = self.tracked[name]
            self._fill(name, 1 if pieces else quantity - filled, tenths)

    def _fill(self, name: str, taken: int, tenths: int) -> None:
        bot, quantity, filled, price = self.tracked[name]
        at = self._part(price, tenths) or price
        commission, cost = self._cost(taken, at)
        filled += taken
        self._run(
            self.rig.fill(
                name,
                float(taken),
                at,
                commission=commission,
                total=float(filled),
                bot=bot,
            )
        )
        self.ledgers[bot].add("spent", cost)
        if filled == quantity:
            del self.tracked[name]
            assert name not in self.rig.treasury.get_reservations(bot)
        else:
            self.tracked[name] = (bot, quantity, filled, price)

    @precondition(lambda self: self._loose())
    @rule(data=st.data(), tenths=st.integers(8, 11))
    def fill_whole(self, data: st.DataObject, tenths: int) -> None:
        """추적 기록이 없는 주문의 전량 체결. 열 몫이면 예약만큼의 비용이다."""
        bot, name = data.draw(st.sampled_from(self._loose()), "order")
        held = self.rig.treasury.get_reservations(bot)[name]
        price = held if tenths == 10 else self._part(held, tenths)
        if price <= 0:
            return
        self._run(self.rig.fill(name, 1.0, price, bot=bot))
        self.ledgers[bot].add("spent", price)

    def _loose(self) -> list[tuple[str, str]]:
        return [
            (bot, name)
            for bot in sorted(self.ledgers)
            for name in self.rig.treasury.get_reservations(bot)
            if name not in self.tracked
        ]

    @precondition(lambda self: self.ledgers)
    @rule(data=st.data(), price=st.integers(1, 999_999), quantity=st.integers(1, 3))
    def sell(self, data: st.DataObject, price: int, quantity: int) -> None:
        bot = self._bot(data)
        at = price / CENTS[self.code]
        commission = quantity * at * self.rate
        name = f"sale-{next(self._names)}"
        self._run(
            self.rig.fill(
                name, float(quantity), at, side="sell", commission=commission, bot=bot
            )
        )
        self.ledgers[bot].add("returned", quantity * at - commission)

    @precondition(lambda self: self.tracked or self._loose())
    @rule(data=st.data(), expired=st.booleans())
    def release(self, data: st.DataObject, expired: bool) -> None:
        """취소, 또는 만료의 표기 뒤의 회수."""
        orders = [*self._loose(), *((o[0], n) for n, o in self.tracked.items())]
        bot, name = data.draw(st.sampled_from(sorted(orders)), "order")
        if name in self.tracked:
            del self.tracked[name]
            status = "expired" if expired else "cancelled"
            self._run(self.rig.tracker.mark_terminal(name, status))
            if expired:
                self._run(self.rig.treasury._release_expired_reservations())
        self._run(self.rig.cancel(name, bot))
        assert name not in self.rig.treasury.get_reservations(bot)

    @precondition(lambda self: self.ledgers)
    @rule(data=st.data())
    def stop(self, data: st.DataObject) -> None:
        """정지의 회수. 추적하는 주문의 예약은 남는다."""
        bot = self._bot(data)
        self._run(self.rig.treasury.reclaim_bot_reservations(bot))
        assert set(self.rig.treasury.get_reservations(bot)) <= set(self.tracked)

    @precondition(lambda self: self.ledgers and self.steps - self.last >= 8)
    @rule(data=st.data())
    def drain(self, data: st.DataObject) -> None:
        """그 봇의 예약을 모두 풀면 가용 전부를 거둘 수 있다."""
        self.last = self.steps
        bot = self._bot(data)
        for name in [n for n, order in self.tracked.items() if order[0] == bot]:
            del self.tracked[name]
            self._run(self.rig.tracker.mark_terminal(name, "cancelled"))
            self._run(self.rig.cancel(name, bot))
        self._run(self.rig.treasury.reclaim_bot_reservations(bot))
        allocated, have, reserved, spent, returned = self.rig.five(bot)
        assert reserved == 0
        self._available_is_counted(bot)
        if have <= 0:
            return
        self._change(bot, "deallocate", have)
        top = max(abs(allocated), abs(spent), abs(returned))
        assert abs(self._have(bot)) <= math.ulp(top)

    @precondition(lambda self: self.steps - self.last >= 5)
    @rule()
    def restart(self) -> None:
        self.last = self.steps
        treasury = self.rig.treasury
        before = {
            b.bot_id: (self.rig.five(b.bot_id), treasury.get_reservations(b.bot_id))
            for b in treasury.list_budgets()
        }
        idle = treasury.unallocated
        self._run(self.rig.boot())
        treasury = self.rig.treasury
        after = {
            b.bot_id: (self.rig.five(b.bot_id), treasury.get_reservations(b.bot_id))
            for b in treasury.list_budgets()
        }
        assert after == before
        assert self.live or treasury.unallocated == idle
        self._rebase()

    # ── 불변식 ──

    def _available_is_counted(self, bot: str) -> None:
        allocated, have, reserved, spent, returned = self.rig.five(bot)
        items = self._items(bot)
        raw = math.fsum([allocated, -spent, returned, *(-item for item in items)])
        fitted = abs(raw) <= tolerance(raw, reserved, allocated, spent, returned)
        assert have == (0 if fitted else raw), f"{bot}: 가용 {have} != 셈한 값 {raw}"

    @invariant()
    def the_funds_are_counted(self) -> None:
        self.steps += 1
        for bot, ledger in self.ledgers.items():
            items = self._items(bot)
            assert self.rig.five(bot)[2] == math.fsum(items), f"{bot}: 예약"
            self._available_is_counted(bot)
            have = self._have(bot)
            gap = abs(Fraction(have) - ledger.available(items))
            fit = tolerance(*self._terms(bot)) if have == 0 else 0.0
            assert gap <= ledger.room + Fraction(fit), f"{bot}: 장부와 {float(gap)}"

    @invariant()
    def the_unallocated_is_counted(self) -> None:
        if not self.ledgers:
            return
        treasury = self.rig.treasury
        if self.live:
            gap = abs(Fraction(treasury.unallocated) - self.idle)
            assert gap <= self.idle_room, f"미할당의 장부와 {float(gap)}"
            return
        allocated = math.fsum(b.allocated for b in treasury.list_budgets())
        assert treasury.unallocated == treasury.account_balance - allocated


TestResidueMachine = ResidueMachine.TestCase
TestResidueMachine.settings = settings()
