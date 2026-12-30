"""제출과 정산의 기다림마다 정지의 예약 회수가 끼어도 예약과 가용이 맞는다 (#3816).

검증된 매수 하나의 처리가 기다리는 자리를 모두 세고, 자리마다 새 서비스와 DB에서 그
자리에 회수를 띄운 뒤 끝까지 간다. 끝에는 원장의 등식과 메모리와 DB의 일치가 선다.
열린 매수마다 예약이 있음은 그 등식의 R8이 본다. 예약을 남기는 방법은 보지 않는다.

정산의 구간도 같은 방법으로 본다 (#3829): 실전은 체결의 반영부터 드레인까지, 가상은 첫
발행이 끊긴 체결의 드레인이다. 회수를 띄운 뒤의 자리마다 가용은 예약된 값이거나 정산된
값이고 회수는 아무것도 풀지 않는다. 회수의 저장은 정산의 저장을 기다리므로 회수가 끝난
뒤의 값만으로는 그 사이를 보지 못한다.

한 주문의 체결 둘의 기록부터 드레인까지에는 취소와 회수를, 주문 둘의 회수에는 앞 주문의
늦은 체결을 자리마다 띄운다 (#3847). 기록된 체결의 비용은 기록될 때 남아 있던 예약까지는
어느 자리에서도 가용이 아니다. 남아 있던 예약은 기록이 커밋된 바로 그때에 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import BrokerError
from ante.eventbus.events import OrderCancelEvent
from tests.unit._budget_overlap_rig import (
    ACCOUNT,
    ALLOCATED,
    BOT,
    BUY_RATE,
    LIVE,
    RECORDING,
    SETTLING,
    VIRTUAL,
    Probe,
    Stack,
    within,
)
from tests.unit.test_treasury_stop_before_settlement import (
    released,
    unsettled,
)
from tests.unit.test_virtual_fill_overlap import assert_passes

ORDER = "o1"
PRICE = 50_000.0
COST = PRICE * (1 + BUY_RATE)


async def _refuse(**_: Any) -> str:
    raise BrokerError("거절")


class Pass:
    """``at`` 번째 기다림에서 회수를 띄우는 제출 하나(0이면 띄우지 않는다)."""

    def __init__(self, stack: Stack, end: str, at: int) -> None:
        self.stack, self.end, self.at = stack, end, at
        self.found: list[str] = []
        self.reclaims: list[asyncio.Task[None]] = []

    async def _reclaim(self) -> None:
        treasury = self.stack.treasury
        held = ORDER in treasury.get_reservations(BOT)
        await treasury.reclaim_bot_reservations(BOT)
        if held and self.end != "refused":
            self._available("회수 직후", ALLOCATED - COST)

    def _available(self, when: str, want: float) -> None:
        available = self.stack.treasury.get_available(BOT)
        if abs(available - want) > 1e-6:
            self.found.append(f"{when}의 가용 {available} != {want}")

    def _reached(self, count: int) -> None:
        if count == self.at:
            loop = asyncio.get_running_loop()
            self.reclaims.append(asyncio.Task(self._reclaim(), loop=loop))

    async def run(self) -> int:
        """끝까지 가서 어긋난 것을 모으고 기다린 자리의 수를 낸다."""
        stack = self.stack
        if self.end == "refused":
            stack.broker.place_order = _refuse  # type: ignore[method-assign]
        probe = Probe(stack.watch, at_site=self._reached)
        await probe.run(stack.bus.publish(stack.validated(ORDER, "buy", PRICE)))
        await within(asyncio.gather(*self.reclaims))
        assert len(self.reclaims) == int(self.at > 0)
        self._available("끝", ALLOCATED - (0.0 if self.end == "refused" else COST))
        held = list(stack.treasury.get_reservations(BOT))
        if held != ([ORDER] if self.end == "accepted" else []):
            self.found.append(f"끝의 예약 {held}")
        self.found += stack.problems()
        return len(probe.sites)


async def _pass(
    folder: Path, mode: str, end: str, at: int, kind: str = "limit"
) -> tuple[int, list[str]]:
    folder.mkdir()
    stack = await Stack(folder / "ledger.db", mode).open(fund=True)
    stack.kind = kind
    try:
        one = Pass(stack, end, at)
        sites = await one.run()
        return sites, [f"{at}: {problem}" for problem in one.found]
    finally:
        await stack.close()


@pytest.mark.parametrize(
    ("mode", "end", "kind"),
    [
        (LIVE, "accepted", "limit"),
        (LIVE, "refused", "limit"),
        (VIRTUAL, "filled", "limit"),
        (LIVE, "accepted", "stop_limit"),
        (LIVE, "refused", "stop_limit"),
    ],
)
async def test_a_reclaim_at_any_wait_of_the_submit_adds_up(
    tmp_path: Path, mode: str, end: str, kind: str
) -> None:
    sites, found = await _pass(tmp_path / "0", mode, end, 0, kind)
    assert sites > 5
    for at in range(1, sites + 1):
        found += (await _pass(tmp_path / str(at), mode, end, at, kind))[1]
    assert found == []


# ── 정산의 구간 ──


async def _fill_and_settle(stack: Stack) -> None:
    """실전은 체결을 반영한 뒤, 가상은 이미 기록된 체결을 드레인한다."""
    if stack.mode == LIVE:
        await stack.fill_open()
    assert await stack.publisher.catch_up_once() == 1


async def _settle_pass(folder: Path, mode: str, at: int) -> tuple[Probe, list[str]]:
    """``at`` 번째 기다림에서 회수를 띄우는 정산 하나(0이면 띄우지 않는다)."""
    folder.mkdir()
    stack = await Stack(folder / "ledger.db", mode).open(fund=True)
    seen: set[float] = set()
    reclaims: list[asyncio.Task[None]] = []
    settled = ALLOCATED - COST

    def look() -> None:
        seen.add(round(stack.treasury.get_available(BOT), 4))

    async def reclaim() -> None:
        await stack.treasury.reclaim_bot_reservations(BOT)
        look()

    def reached(count: int) -> None:
        look()
        if count == at:
            loop = asyncio.get_running_loop()
            reclaims.append(asyncio.Task(reclaim(), loop=loop))

    try:
        if mode == LIVE:
            await stack.order("buy", PRICE)
        else:
            await unsettled(stack)
        probe = Probe(stack.watch, at_site=reached)
        await probe.run(_fill_and_settle(stack))
        await within(asyncio.gather(*reclaims))
        assert len(reclaims) == int(at > 0)
        found = [
            f"그 사이의 가용 {available}"
            for available in sorted(seen - {ALLOCATED - COST, settled})
        ]
        found += [f"회수가 푼 것 {row}" for row in released(stack)]
        if (available := round(stack.treasury.get_available(BOT), 4)) != settled:
            found.append(f"끝의 가용 {available} != {settled}")
        if held := stack.treasury.get_reservations(BOT):
            found.append(f"끝의 예약 {held}")
        found += stack.problems()
        return probe, [f"{at}: {problem}" for problem in found]
    finally:
        await stack.close()


@pytest.mark.parametrize(
    ("mode", "saves"),
    [(LIVE, (RECORDING, SETTLING)), (VIRTUAL, (SETTLING,))],
    ids=["live", "virtual"],
)
async def test_a_reclaim_at_any_wait_of_the_settlement_adds_up(
    tmp_path: Path, mode: str, saves: tuple[frozenset[str], ...]
) -> None:
    probe, found = await _settle_pass(tmp_path / "0", mode, 0)
    assert_passes(probe.sites, saves)
    for at in range(1, len(probe.sites) + 1):
        found += (await _settle_pass(tmp_path / str(at), mode, at))[1]
    assert found == []


# ── 체결 둘의 구간과 주문 둘의 회수 ──

LOT = 10.0
FILLS = (4.0, LOT)
COSTS = (FILLS[0] * COST, (LOT - FILLS[0]) * COST)
RESERVED = round(LOT * COST, 4)


class Between:
    """``at`` 번째 기다림에서 ``launch`` 를 띄우고 자리마다 가용의 위쪽 한계를 본다."""

    def __init__(self, stack: Stack, at: int) -> None:
        self.stack, self.at = stack, at
        self.found: list[str] = []
        self.launched: list[asyncio.Task[Any]] = []
        self.launch: Callable[[], Coroutine[Any, Any, Any]] | None = None
        self.covered = 0.0
        self.recorded = 0.0
        self.probe = Probe(stack.watch, at_site=self._reached)
        self._mirror = stack.tracker.mirror_fill_to_cache
        stack.tracker.mirror_fill_to_cache = self._committed  # type: ignore[method-assign]

    def _committed(self, order_id: str, cumulative: float, status: str) -> None:
        """체결의 기록이 커밋된 바로 뒤, 다른 태스크가 끼지 못하는 자리."""
        budget = self.stack.treasury.get_budget(BOT)
        assert budget is not None
        self.recorded = cumulative * COST
        left = self.stack.treasury.get_reservations(BOT).get(order_id, 0.0)
        waiting = self.recorded - budget.spent
        self.covered = max(self.covered, budget.spent + min(left, waiting))
        self._mirror(order_id, cumulative, status)

    def look(self) -> None:
        available = self.stack.treasury.get_available(BOT)
        if available > ALLOCATED - self.covered + 1e-6:
            self.found.append(f"가용 {available} > {ALLOCATED - self.covered}")

    def _reached(self, count: int) -> None:
        self.look()
        if count == self.at:
            assert self.launch is not None
            loop = asyncio.get_running_loop()
            self.launched.append(asyncio.Task(self.launch(), loop=loop))

    async def run(self, main: Coroutine[Any, Any, Any]) -> int:
        """끝까지 가서 드레인하고, 남은 것과 등식을 본 뒤 자리의 수를 낸다."""
        await self.probe.run(main)
        await within(asyncio.gather(*self.launched))
        assert len(self.launched) == int(self.at > 0)
        self.look()
        await self.stack.publisher.catch_up_once()
        treasury = self.stack.treasury
        available, left = treasury.get_available(BOT), ALLOCATED - self.recorded
        if abs(available - left) > 1e-6:
            self.found.append(f"끝의 가용 {available} != {left}")
        if treasury.get_reservations(BOT) or treasury._released:
            self.found.append("끝에 예약이나 표지가 남았다")
        self.found += self.stack.problems()
        return len(self.probe.sites)


async def _fills_pass(
    folder: Path, by: str, at: int, kind: str = "limit"
) -> tuple[int, list[str]]:
    """체결 둘의 기록부터 드레인까지에 취소나 회수를 띄운다."""
    folder.mkdir()
    stack = await Stack(folder / "ledger.db", LIVE).open(fund=True)
    stack.kind = kind
    try:
        placed = await stack.order("buy", PRICE, LOT)
        [order_id] = stack.treasury.get_reservations(BOT)
        one = Between(stack, at)

        async def fill_twice_and_settle() -> None:
            for cumulative in FILLS:
                await stack.fill(placed, cumulative, PRICE)
            await stack.publisher.catch_up_once()

        async def cancel() -> None:
            await stack.bus.publish(
                OrderCancelEvent(
                    bot_id=BOT,
                    account_id=ACCOUNT,
                    strategy_id="s1",
                    order_id=order_id,
                    reason="test",
                )
            )
            one.look()

        async def reclaim() -> None:
            await stack.treasury.reclaim_bot_reservations(BOT)
            one.look()

        one.launch = cancel if by == "cancel" else reclaim
        sites = await one.run(fill_twice_and_settle())
        assert one.recorded == pytest.approx(sum(COSTS))
        if by == "reclaim":
            assert one.covered == pytest.approx(sum(COSTS))
            one.found += [f"회수가 푼 것 {row}" for row in released(stack)]
        return sites, [f"{at}: {problem}" for problem in one.found]
    finally:
        await stack.close()


@pytest.mark.parametrize(
    ("by", "kind"),
    [("cancel", "limit"), ("reclaim", "limit"), ("cancel", "stop_limit")],
)
async def test_two_fills_of_one_order_add_up_at_any_wait(
    tmp_path: Path, by: str, kind: str
) -> None:
    sites, found = await _fills_pass(tmp_path / "0", by, 0, kind)
    assert sites > 20
    for at in range(1, sites + 1):
        found += (await _fills_pass(tmp_path / str(at), by, at, kind))[1]
    assert found == []


async def _reclaim_pass(folder: Path, at: int) -> tuple[int, bool, list[str]]:
    """끝난 주문 둘의 회수의 자리마다 앞 주문의 늦은 체결을 기록한다."""
    folder.mkdir()
    stack = await Stack(folder / "ledger.db", LIVE).open(fund=True)
    try:
        placed = await stack.order("buy", PRICE, LOT)
        [first] = stack.treasury.get_reservations(BOT)
        await stack.order("buy", PRICE)
        for order_id in stack.treasury.get_reservations(BOT):
            await stack.tracker.mark_terminal(order_id, "expired")
        one = Between(stack, at)
        one.launch = lambda: stack.fill(placed, FILLS[0], PRICE)
        sites = await one.run(stack.treasury.reclaim_bot_reservations(BOT))
        rows = released(stack)
        kept = one.covered > 0
        freed = COST if kept else RESERVED + COST
        if at and [round(amount, 4) for amount, _ in rows] != [round(freed, 4)]:
            one.found.append(f"{first} 의 회수의 기록 {rows}")
        return sites, kept, [f"{at}: {problem}" for problem in one.found]
    finally:
        await stack.close()


async def test_a_late_fill_at_any_wait_of_the_reclaim_adds_up(tmp_path: Path) -> None:
    sites, _, found = await _reclaim_pass(tmp_path / "0", 0)
    assert sites > 10
    kept = []
    for at in range(1, sites + 1):
        _, held, problems = await _reclaim_pass(tmp_path / str(at), at)
        kept.append(held)
        found += problems
    assert found == []
    assert set(kept) == {True, False}
