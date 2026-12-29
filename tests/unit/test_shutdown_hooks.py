"""서버의 종료를 시작한 뒤에는 줄의 후속 주문이 새로 나가지 않는다 (#3983).

증권사에 이미 제출한 것은 종료의 상한까지 답을 기다린다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from tests.unit._async_test_utils import until
from tests.unit._hook_line_rig import Player
from tests.unit._shutdown_grid import (
    APPROVED,
    CELLS,
    WITHOUT,
    Seen,
    run_cell,
)
from tests.unit._stop_limit_rig import Desk, Hands, desk, hands, within

__all__ = ["desk", "hands"]

CAP = pytest.mark.deadline_fact("cap", "증권사가 상한까지 답하지 않는 종료")
UNKNOWN = (("order_outcome_unknown",), False, False, ("failed",), 1)
"접수 여부를 모르는 주문의 끝: 실패 하나, 예약이 풀림, 추적 없음, 알림 하나."
UNSENT = (("",), False, False, ("failed",), 0)
"증권사에 내기 전에 끊긴 주문의 끝: 실패 하나, 예약이 풀림."


async def _cell(path: Path, *cell: Any) -> Seen:
    """칸 하나를 새 DB와 새 서비스로 돌린다."""
    path.mkdir()
    made = Hands(path / "ledger.db")
    with clock.use_clock(made.clock):
        try:
            return await run_cell(made, *cell)
        finally:
            for opened in made.opened:
                if opened.db._writer is not None:
                    await opened.shut()


@CAP
async def test_no_order_leaves_after_the_shutdown_began(tmp_path: Path) -> None:
    """새 주문은 0이고, 접수 여부를 모르는 것은 상한까지 답이 없던 제출뿐이다."""
    wrong = {}
    for number, cell in enumerate(CELLS):
        state, bots, answer, _ = cell
        seen = await _cell(tmp_path / str(number), *cell)
        silent = bots if (state, answer) == ("sending", "beyond") else 0
        if (seen.sent, seen.unknown) != (0, silent):
            wrong[cell] = seen
    assert len(CELLS) == 36
    assert wrong == {}


@CAP
@pytest.mark.parametrize("settle", ["quick", "slow"])
@pytest.mark.parametrize("bots", [2, 3])
async def test_limit_a_silent_broker_leaves_one_unknown_order_for_each_bot(
    tmp_path: Path, bots: int, settle: str
) -> None:
    """종료가 더하는 것은 없다: 종료하지 않고 제한을 넘겨도 수와 끝이 같다."""
    ended = await _cell(tmp_path / "ended", "sending", bots, "beyond", settle)
    alone = await _cell(tmp_path / "alone", "sending", bots, "beyond", WITHOUT)
    assert ended.unknown == alone.unknown == bots
    assert ended.ends == alone.ends == (UNKNOWN,) * bots


@pytest.mark.parametrize("settle", ["quick", "slow"])
@pytest.mark.parametrize("bots", [1, 2, 3])
async def test_an_order_not_yet_at_the_broker_ends_and_frees_its_reservation(
    tmp_path: Path, bots: int, settle: str
) -> None:
    """예약을 잡았고 증권사에 내기 전인 것은 끊긴다. 나가지 않고 실패로 끝난다."""
    seen = await _cell(tmp_path / "cell", APPROVED, bots, "at-once", settle)
    assert (seen.sent, seen.unknown) == (0, 0)
    assert seen.ends == (UNSENT,) * bots


async def test_ending_the_hooks_again_changes_nothing(desk: Desk) -> None:
    """종료의 시작과 출구가 거듭 불러도 도는 훅은 한 번 끊긴다."""
    manager, player = desk.manager, Player()
    assert manager is not None
    player.put_on(desk.bot)
    cuts: list[int] = []
    go = asyncio.Event()

    async def on_fill() -> None:
        while not go.is_set():
            try:
                await go.wait()
            except asyncio.CancelledError:
                cuts.append(1)

    player.on_fill = on_fill
    try:
        await within(desk.bus.publish(desk.a_fill()))
        await until(lambda: player.fills, "훅의 시작", seconds=5)
        first = manager.end_hooks()
        for _ in range(2):
            await asyncio.sleep(0.005)
            assert manager.end_hooks() == first
        await manager.close_hooks()
        assert (len(first), len(cuts)) == (1, 1)
    finally:
        go.set()
    await until(lambda: not desk.bot._fill_line._works, "훅의 끝", seconds=5)
    assert manager.end_hooks() == set()


async def test_limit_a_line_has_no_ceiling(desk: Desk) -> None:
    """끝나지 않는 훅의 뒤에 쌓여도 낸 쪽은 기다리지 않고, 줄은 온 만큼 는다."""
    player, go = Player(), asyncio.Event()
    player.put_on(desk.bot)

    async def on_fill() -> None:
        await go.wait()

    player.on_fill = on_fill
    try:
        for _ in range(1_001):
            await within(desk.bus.publish(desk.a_fill()))
        assert len(desk.bot._fill_line._waiting) == 1_000
    finally:
        desk.bot._fill_line.cut(())
        go.set()
