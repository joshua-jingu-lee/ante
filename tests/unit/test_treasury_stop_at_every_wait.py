"""제출과 정산의 기다림마다 정지의 예약 회수가 끼어도 예약과 가용이 맞는다 (#3816).

검증된 매수 하나의 처리가 기다리는 자리를 모두 세고, 자리마다 새 서비스와 DB에서 그
자리에 회수를 띄운 뒤 끝까지 간다. 끝에는 원장의 등식과 메모리와 DB의 일치가 선다.
열린 매수마다 예약이 있음은 그 등식의 R8이 본다. 예약을 남기는 방법은 보지 않는다.

정산의 구간도 같은 방법으로 본다 (#3829): 실전은 체결의 반영부터 드레인까지, 가상은 첫
발행이 끊긴 체결의 드레인이다. 회수를 띄운 뒤의 자리마다 가용은 예약된 값이거나 정산된
값이고 회수는 아무것도 풀지 않는다. 회수의 저장은 정산의 저장을 기다리므로 회수가 끝난
뒤의 값만으로는 그 사이를 보지 못한다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.unit._budget_overlap_rig import (
    ALLOCATED,
    BOT,
    LIVE,
    RECORDING,
    SETTLING,
    VIRTUAL,
    Probe,
    Stack,
    within,
)
from tests.unit.test_treasury_stop_before_settlement import (
    SPENT,
    released,
    unsettled,
)
from tests.unit.test_virtual_fill_overlap import assert_passes

ORDER = "o1"
PRICE = 50_000.0
COST = PRICE * 1.00015


async def _refuse(**_: Any) -> str:
    raise RuntimeError("거절")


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


async def _pass(folder: Path, mode: str, end: str, at: int) -> tuple[int, list[str]]:
    folder.mkdir()
    stack = await Stack(folder / "ledger.db", mode).open(fund=True)
    try:
        one = Pass(stack, end, at)
        sites = await one.run()
        return sites, [f"{at}: {problem}" for problem in one.found]
    finally:
        await stack.close()


@pytest.mark.parametrize(
    ("mode", "end"),
    [(LIVE, "accepted"), (LIVE, "refused"), (VIRTUAL, "filled")],
)
async def test_a_reclaim_at_any_wait_of_the_submit_adds_up(
    tmp_path: Path, mode: str, end: str
) -> None:
    sites, found = await _pass(tmp_path / "0", mode, end, 0)
    assert sites > 5
    for at in range(1, sites + 1):
        found += (await _pass(tmp_path / str(at), mode, end, at))[1]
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
    settled = ALLOCATED - SPENT[mode]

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
        if (available := stack.treasury.get_available(BOT)) != settled:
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
