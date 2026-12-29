"""서버의 종료를 시작한 뒤에는 줄에 밀린 후속 주문이 나가지 않는다 (#3983).

게이트웨이가 어댑터에 넘긴 것은 종료의 상한까지 끝을 기다린다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ante.core import clock
from tests.unit._async_test_utils import until
from tests.unit._bot_supervisor_fakes import ParkedClock
from tests.unit._hook_line_rig import Player
from tests.unit._shutdown_grid import (
    ACCEPTED,
    APPROVED,
    CELLS,
    LATE_SYNC,
    SECOND,
    TOKEN,
    WITHOUT,
    Seen,
    run_cell,
)
from tests.unit._stop_limit_rig import Desk, Hands, an_update, desk, hands, within

__all__ = ["desk", "hands"]

UNKNOWN = (("order_outcome_unknown",), False, False, ("failed",), 1)
"접수 여부를 모르는 주문의 끝: 실패 하나, 예약이 풀림, 추적 없음, 알림 하나."
TRACKED = ((), True, True, (), 0)
"접수되어 추적되는 주문: 실패가 없고 예약이 남는다."
UNSENT = (("",), False, False, ("failed",), 0)
"증권사에 내기 전에 끊긴 주문의 끝: 실패 하나, 예약이 풀림."


async def _cell(
    path: Path, *cell: Any, cap: Callable[[ParkedClock], None] | None = None
) -> Seen:
    """칸 하나를 새 DB와 새 서비스로 돌린다."""
    path.mkdir()
    made = Hands(path / "ledger.db")
    with clock.use_clock(made.clock):
        try:
            return await run_cell(made, *cell, cap=cap)
        finally:
            for opened in made.opened:
                if opened.db._writer is not None:
                    await opened.shut()


@pytest.mark.deadline_fact("cap", "증권사가 상한까지 답하지 않는 종료")
async def test_no_order_leaves_after_the_shutdown_began(tmp_path: Path) -> None:
    """새 주문은 0이고, 접수 여부를 모르는 것은 상한까지 답이 없던 제출뿐이다."""
    wrong = {}
    for number, cell in enumerate(CELLS):
        state, bots, answer, _ = cell
        seen = await _cell(
            tmp_path / str(number), *cell, cap=lambda clock: clock.fire_cap()
        )
        silent = bots if (state, answer) == ("sending", "beyond") else 0
        if (seen.sent, seen.unknown) != (0, silent):
            wrong[cell] = seen
    assert len(CELLS) == 36
    assert wrong == {}


@pytest.mark.deadline_fact("cap", "증권사가 상한까지 답하지 않는 종료")
@pytest.mark.parametrize("settle", ["quick", "slow"])
@pytest.mark.parametrize("bots", [2, 3])
async def test_limit_a_silent_broker_leaves_one_unknown_order_for_each_bot(
    tmp_path: Path, bots: int, settle: str
) -> None:
    """주문의 제한 시간이 종료의 상한 이하일 때 종료가 더하는 것은 없다.

    종료하지 않고 제한을 넘겨도 수와 끝이 같다.
    """
    ended = await _cell(
        tmp_path / "ended",
        *("sending", bots, "beyond", settle),
        cap=lambda clock: clock.fire_cap(),
    )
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


@pytest.mark.deadline_fact("cap", "증권사가 상한까지 답하지 않는 종료")
@pytest.mark.parametrize("bots", [1, 2, 3])
async def test_limit_a_longer_order_timeout_lets_the_shutdown_add_unknown_orders(
    tmp_path: Path, bots: int
) -> None:
    """제한 시간이 상한보다 길면, 상한 뒤에 접수될 주문을 종료가 미상으로 끝낸다."""
    alone = await _cell(tmp_path / "alone", "sending", bots, "beyond", ACCEPTED)
    ended = await _cell(
        tmp_path / "ended",
        *("sending", bots, "beyond", "quick"),
        cap=lambda clock: clock.fire_cap(),
    )
    assert (alone.unknown, ended.unknown) == (0, bots)
    assert alone.ends == (TRACKED,) * bots
    assert ended.ends == (UNKNOWN,) * bots


@pytest.mark.parametrize("settle", ["quick", "slow"])
async def test_a_second_follow_up_waiting_for_its_answer_is_waited_for_too(
    tmp_path: Path, settle: str
) -> None:
    """한 훅의 둘째 주문이 제출 중이어도 끊기지 않고 둘 다 추적된다."""
    seen = await _cell(tmp_path / "cell", SECOND, 1, "within", settle)
    assert (seen.sent, seen.unknown) == (0, 0)
    assert seen.ends == (TRACKED,) * 2


@pytest.mark.parametrize("bots", [1, 2, 3])
async def test_no_order_leaves_while_the_sync_is_slow_to_stop(
    tmp_path: Path, bots: int
) -> None:
    """봇의 정지가 늦게 시작해도, 종료의 시작에 줄이 이미 닫혀 있다."""
    seen = await _cell(tmp_path / "cell", "hooking", bots, "at-once", LATE_SYNC)
    assert (seen.sent, seen.unknown) == (0, 0)


@pytest.mark.parametrize("bots", [1, 2, 3])
async def test_limit_an_order_waiting_in_the_adapter_leaves_and_is_tracked(
    tmp_path: Path, bots: int
) -> None:
    """어댑터 안에서 토큰을 기다리던 것은 종료의 시작 뒤에 나간다. 기록은 맞다."""
    seen = await _cell(tmp_path / "cell", TOKEN, bots, "within", "quick")
    assert (seen.sent, seen.unknown) == (bots, 0)
    assert seen.ends == (TRACKED,) * bots


@pytest.mark.deadline_fact("cap", "증권사가 상한까지 답하지 않는 종료")
@pytest.mark.parametrize("bots", [1, 2, 3])
async def test_limit_an_order_that_left_and_was_cut_is_unknown_and_told(
    tmp_path: Path, bots: int
) -> None:
    """나간 뒤 상한에 끊기면 기록이 없는 주문이 봇마다 하나까지 남고 알린다."""
    seen = await _cell(
        tmp_path / "cell",
        *(TOKEN, bots, "beyond", "quick"),
        cap=lambda clock: clock.fire_cap(),
    )
    assert (seen.sent, seen.unknown) == (bots, bots)
    assert seen.ends == (UNKNOWN,) * bots


async def test_an_update_after_the_shutdown_began_is_dropped(
    desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    """종료 중에 정리가 낸 갱신은 전략에 닿지 않고 로그를 남긴다."""
    manager, player = desk.manager, Player()
    assert manager is not None
    player.put_on(desk.bot)
    manager.end_hooks()
    await within(desk.bus.publish(an_update()))
    await asyncio.sleep(0.005)
    assert player.updates == []
    assert [r for r in caplog.records if "on_order_update 1건 버림" in r.getMessage()]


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
