"""모르는 매수의 예약을 풀 수 있는 차례마다 저장이나 조회가 실패하는 표 (#3945 V4).

차례는 자금이 예약을 푸는 길을 부르는 자리의 전부다. 고치기 전의 소스에서도 돌아서 새
이름을 쓰지 않는다.

``fixtures/release_turns_before.json`` 을 다시 뜨려면 고치기 전의 소스 위에서
``PYTHONPATH=src:. python -m tests.unit._release_turns <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import tempfile
from collections.abc import Awaitable, Callable, Collection, Iterator
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ante.account.errors import AccountSuspendedError
from ante.bot.exceptions import BotError
from ante.core import Database, clock
from ante.trade.order_tracker import OrderTracker
from tests.unit._reservation_table import (
    CUT,
    DEAD,
    UNTRACKED,
    _copied,
    buy,
    note,
    packed,
)
from tests.unit._stop_limit_rig import BOT, Hands, within
from tests.unit._unanswered_rig import DAY, World, world

SUBMIT, STOP, SHUTDOWN = "실패의 처리", "봇의 정지", "정상 종료"
SUSPEND, DELETE = "계좌의 정지", "봇의 삭제"
BOOT, SYNC = "기동의 회수", "잔고 동기화의 회수"
TURNS = (SUBMIT, STOP, SHUTDOWN, SUSPEND, DELETE, BOOT, SYNC)
NOTHING, SAVE = "없음", "예약과 예산의 저장"
TRACKED, FILLS = "추적 기록의 조회", "체결의 조회"
FAULTS = (NOTHING, SAVE, TRACKED, FILLS)
BEFORE, AFTER = "끝내기 앞", "끝낸 뒤"
STAYS, REBOOTS, DIES = "그대로", "다시 띄움", "죽음"
ENDINGS = ("답 없음", CUT, UNTRACKED, DEAD)
CELLS = [
    " / ".join(cell)
    for cell in product(ENDINGS, TURNS, (BEFORE, AFTER), FAULTS, (STAYS, REBOOTS, DIES))
    if (cell[1], cell[2]) != (SUBMIT, AFTER)
]
"제출의 끝, 차례, 그 때, 그 차례의 실패, 그 뒤의 서버."


@contextlib.contextmanager
def failing(fault: str, armed: Callable[[], Any] = lambda: True) -> Iterator[None]:
    """그 종류의 저장이나 조회가 ``armed`` 인 동안 모두 실패한다."""
    real = Database.execute

    def refusing(name: str) -> Any:
        asked = getattr(OrderTracker, name)

        async def refused(*given: Any) -> Any:
            if armed():
                raise OSError("disk I/O error")
            return await asked(*given)

        return refused

    async def execute(self: Any, sql: str, params: Any = ()) -> Any:
        written = not sql.lstrip().upper().startswith("SELECT")
        if written and any(t in sql for t in ("treasury_reservations", "bot_budgets")):
            if armed() and "CREATE" not in sql.upper():
                raise OSError("disk I/O error")
        return await real(self, sql, params)

    names = {TRACKED: ["get"], FILLS: ["awaiting_fills", "awaiting_settlement"]}
    with contextlib.ExitStack() as patches:
        if fault == SAVE:
            patches.enter_context(patch.object(Database, "execute", execute))
        for name in names.get(fault, []):
            patches.enter_context(patch.object(OrderTracker, name, refusing(name)))
        yield


async def _restarted(
    at: World, *, ending: str = NOTHING, booting: str = NOTHING
) -> None:
    """정상 종료와 기동. 저마다의 동안에만 실패한다."""
    with failing(ending):
        await at.desk.shut()
    with failing(booting):
        await at.reboot()


async def _stop(at: World) -> None:
    await at.desk.stop()


async def _delete(at: World) -> None:
    assert at.desk.manager is not None
    with contextlib.suppress(BotError):
        await within(at.desk.manager.remove_bot(BOT))


async def _suspend(at: World) -> None:
    await at.desk.suspend()


async def _sync(at: World) -> None:
    await at.desk.treasury._release_expired_reservations()


ACTS: dict[str, Callable[[World], Awaitable[None]]] = {
    STOP: _stop,
    SUSPEND: _suspend,
    DELETE: _delete,
    SYNC: _sync,
}


async def _take(at: World, turn: str, fault: str) -> None:
    if turn in ACTS:
        with failing(fault):
            await ACTS[turn](at)
    elif turn == SHUTDOWN:
        await _restarted(at, ending=fault)
    elif turn == BOOT:
        at.hands.path = _copied(at)
        await _restarted(at, booting=fault)
    await note(at, turn)


async def _then(at: World, turn: str, after: str) -> None:
    """차례의 뒤에 서버를 다시 띄우거나 죽인다. 지운 봇이면 봇 없이 띄운다."""
    if after == DIES:
        at.hands.path = _copied(at)
    if after != STAYS:
        await at.reboot(bot=turn != DELETE)
    await note(at, "그 뒤의 서버")


async def walked(at: World, cell: str) -> list[dict[str, Any]]:
    """그 칸을 걷고 때마다 적은 것을 준다. 끝에 봇을 다시 실행해 정지한다.

    정지된 계좌의 봇은 다시 실행되지 않는다."""
    ending, turn, when, fault, after = cell.split(" / ")
    at.reclaims = False
    sent = at.exchange.sent
    with failing(fault if turn == SUBMIT else NOTHING, lambda: sent):
        await buy(at, "limit", ending, "부분 체결")
    await note(at, "제출의 뒤")
    if when == BEFORE:
        await _take(at, turn, fault)
        await _then(at, turn, after)
    for day in range(3):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.poll()
        await note(at, f"{day}의 폴")
        if day == 0 and when == AFTER:
            await _take(at, turn, fault)
            await _then(at, turn, after)
        await _sync(at)
        await note(at, f"{day}의 회수")
    manager = at.desk.manager
    with contextlib.suppress(BotError, AccountSuspendedError):
        if manager is not None:
            await within(manager.start_bot(BOT))
            await at.desk.stop()
    await note(at, "마지막 정지")
    return at.seen


async def table(
    folder: Path, cells: list[str], *, unrevived: Collection[str] = ()
) -> dict[str, list[dict[str, Any]]]:
    """그 칸들의 표. 칸마다 시계를 처음부터 센다.

    ``unrevived`` 의 끝은 되살리지도 내역에서 붙이지도 않는 주문이다.
    """
    found = {}
    for i, cell in enumerate(cells):
        manual = Hands(folder / "clock").clock
        with clock.use_clock(manual):
            async with world(folder / f"{i}.db", manual) as at:
                if {*unrevived} & {*cell.split(" / ")}:
                    at.keep_unrevived()
                found[cell] = await walked(at, cell)
    return found


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        found = packed(asyncio.run(table(Path(folder), CELLS)))
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
