"""제출의 기다림마다 정지의 예약 회수가 끼어도 예약과 가용이 맞는다 (#3816).

검증된 매수 하나의 처리가 기다리는 자리를 모두 세고, 자리마다 새 서비스와 DB에서 그
자리에 회수를 띄운 뒤 끝까지 간다. 끝에는 열린 매수마다 예약이 있고, 원장의 등식과
메모리와 DB의 일치가 선다. 예약을 남기는 방법은 보지 않는다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.unit._budget_overlap_rig import (
    ALLOCATED,
    BOT,
    LIVE,
    VIRTUAL,
    Probe,
    Stack,
    within,
)

ORDER = "o1"
PRICE = 50_000.0
COST = PRICE * 1.00015
UNCOVERED = """
    SELECT o.order_id FROM order_tracker o
    WHERE o.side = 'buy' AND o.status IN ('open', 'partially_filled')
      AND NOT EXISTS (SELECT 1 FROM treasury_reservations r
                      WHERE r.order_id = o.order_id AND r.account_id = o.account_id)
"""
"예약이 없는 열린 매수."


def _uncovered(path: Path) -> list[str]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return [str(row[0]) for row in conn.execute(UNCOVERED)]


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
        self.found += [f"예약 없는 열린 매수 {o}" for o in _uncovered(stack.path)]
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
