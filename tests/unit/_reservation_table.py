"""제출의 끝마다 매수의 예약이 언제 풀리는지를 며칠 따라가는 표 (#3945 V3, V4).

틀은 ``_unanswered_rig.py`` 다. 폴의 뒤마다 자금의 만료의 회수를 돌린다. 고치기 전의
소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/reservation_table_before.json`` 을 다시 뜨려면 고치기 전의 소스 위에서
``PYTHONPATH=src:. python -m tests.unit._reservation_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable, Collection, Iterator
from itertools import product
from pathlib import Path
from typing import Any

from ante.bot.exceptions import BotError
from ante.core import clock
from ante.eventbus.events import OrderRequestEvent
from tests.unit._async_test_utils import until
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    KST,
    LIMIT,
    LOT,
    NO,
    STOP,
    SYMBOL,
    Hands,
    signal,
    stop_limit,
    within,
)
from tests.unit._unanswered_rig import DAY, WORLDS, World, world
from tests.unit.test_kis_order_outcome_unknown import _status

ORDERED = "제출의 앞"
KINDS = ("limit", "market", "stop_limit")
LOST: dict[str, Any] = {
    "답 없음": TimeoutError,
    "끊김": ConnectionResetError,
    "해석 못 함": _status(200, "<html>"),
}
"접수 여부를 모르게 하는 답."
CUT, UNTRACKED = "제출이 도중에 취소됨", "추적의 실패"
DEAD = "제출 도중에 서버가 죽음"
UNSAVED = "답 없음과 해제의 저장 실패"
OK, REFUSED = "성공", "분명한 거부"
UNKNOWN = {*LOST, CUT, UNTRACKED, DEAD, UNSAVED}
"끝을 모르는 제출의 끝."
NOWHERE = "접수되지 않음"
ENDINGS: dict[str, tuple[str, ...]] = {
    OK: tuple(w for w in WORLDS if w != NOWHERE),
    REFUSED: (NOWHERE,),
    **dict.fromkeys(LOST, tuple(WORLDS)),
    CUT: tuple(WORLDS),
    UNTRACKED: tuple(w for w in WORLDS if w != NOWHERE),
    DEAD: tuple(WORLDS),
    UNSAVED: tuple(WORLDS),
}
"제출의 끝마다 있을 수 있는 증권사의 사실."


async def note(at: World, when: str) -> None:
    """그때의 그 주문의 예약과 봇의 돈과 미할당과 기록."""
    treasury, db = at.desk.treasury, at.desk.db
    budget = treasury.get_budget(BOT)
    rows = await db.fetch_all("SELECT absent_at FROM order_submissions")
    saved = await db.fetch_all("SELECT remaining FROM treasury_reservations")
    held = [round(v, 6) for v in treasury.get_reservations(BOT).values()]
    assert [round(row["remaining"], 6) for row in saved] == held, when
    at.seen.append(
        {
            "when": when,
            "reserved": sum(held),
            "budget": budget and [round(budget.available, 6), round(budget.spent, 6)],
            "idle": round(treasury.unallocated, 6),
            "record": ["모름" if r["absent_at"] is None else "끝남" for r in rows],
        }
    )


async def turn(at: World, when: str) -> None:
    """폴 하나와, 그 뒤의 잔고 동기화가 돌리는 회수."""
    await at.poll()
    await note(at, f"{when}의 폴")
    await at.desk.treasury._release_expired_reservations()
    await note(at, f"{when}의 회수")


async def days(at: World, *names: str) -> None:
    """날이 바뀐 폴들."""
    for name in names or ("다음 날", "그다음 날"):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await turn(at, name)
        at.hands.clock.advance(60.0)
        await turn(at, f"{name}의 둘째")


async def _whole(at: World) -> None:
    await turn(at, "같은 날")
    await days(at)


async def _cut_list(at: World) -> None:
    at.exchange.cut = {at.sent_on}
    await turn(at, "같은 날")
    await days(at, "다음 날")
    at.exchange.cut = set()
    await turn(at, "나은 뒤")
    await days(at, "그다음 날")


async def _stopped(at: World) -> None:
    """정지하고, 다시 실행한 뒤에 또 정지한다."""
    assert at.desk.manager is not None
    await at.desk.stop()
    await note(at, "정지")
    await within(at.desk.manager.start_bot(BOT))
    await at.desk.stop()
    await note(at, "다시 실행한 뒤의 정지")
    await days(at)


async def _removed(at: World) -> None:
    """추적되는 주문이 이미 체결됐으면 삭제는 환수하지 않고 멈춘다."""
    assert at.desk.manager is not None
    with contextlib.suppress(BotError):
        await within(at.desk.manager.remove_bot(BOT))
    await note(at, "삭제")
    await turn(at, "삭제 뒤")
    await days(at)


async def _suspended(at: World) -> None:
    await at.desk.suspend()
    await note(at, "계좌의 정지")
    await days(at)


async def _rebooted(at: World) -> None:
    await at.reboot()
    await note(at, "다시 띄움")
    await _whole(at)


async def _stopped_after_the_end(at: World) -> None:
    await turn(at, "같은 날")
    await days(at, "다음 날")
    await at.desk.stop()
    await note(at, "끝낸 뒤의 정지")
    await days(at, "그다음 날")


async def _rebooted_after_the_end(at: World) -> None:
    """끝낸 폴과 회수의 사이에 서버가 멈춘다."""
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await at.poll()
    await at.reboot()
    await note(at, "끝낸 뒤 다시 띄움")
    await days(at, "그다음 날")


PATHS: dict[str, Callable[[World], Awaitable[None]]] = {
    "온전한 목록": _whole,
    "끊긴 목록": _cut_list,
    "봇의 정지": _stopped,
    "끝낸 뒤의 정지": _stopped_after_the_end,
    "봇의 삭제": _removed,
    "계좌의 정지": _suspended,
    "다시 띄움": _rebooted,
    "끝낸 뒤 다시 띄움": _rebooted_after_the_end,
}
CELLS = [
    " / ".join((kind, ending, fact, path))
    for kind, (ending, facts), path in product(KINDS, ENDINGS.items(), PATHS)
    for fact in facts
]


def _copied(at: World) -> Path:
    """지금의 DB 파일을 베낀 것. 서버가 그 자리에서 죽은 것과 같다."""
    path = at.hands.path
    dead = path.with_name(f"dead-{path.name}")
    for tail in ("", "-wal", "-shm"):
        if (source := path.with_name(path.name + tail)).exists():
            shutil.copy(source, dead.with_name(dead.name + tail))
    return dead


async def _cancelled(at: World, kind: str, taken: bool, *, dead: bool) -> None:
    """증권사의 답을 기다리는 제출을 끊는다. ``dead`` 면 그 자리의 DB로 다시 띄운다."""
    request = OrderRequestEvent(
        bot_id=BOT,
        account_id=ACCOUNT,
        strategy_id="s1",
        symbol=SYMBOL,
        side="buy",
        quantity=LOT,
        order_type=kind,
        price=None if kind == "market" else LIMIT,
        stop_price=STOP if kind == "stop_limit" else None,
        reason="test",
        exchange="KRX",
    )
    exchange = at.exchange
    exchange.gate.clear()
    going = asyncio.ensure_future(at.desk.bus.publish(request))
    try:
        await until(lambda: exchange.waiting or going.done(), "증권사의 답을 기다림")
        assert not going.done()
        if taken:
            exchange._place(exchange.sent[-1][1])
        path = _copied(at) if dead else at.hands.path
        going.cancel()
        await asyncio.wait({going}, timeout=10.0)
        assert going.cancelled()
    finally:
        exchange.gate.set()
    if dead:
        at.hands.path = path
        await at.reboot()


@contextlib.contextmanager
def _unsaved(at: World) -> Iterator[None]:
    """예약의 행을 지우는 문장이 실패한다. 실패의 통보를 처리하는 동안이다."""
    db: Any = at.desk.db
    real = db.execute

    async def failing(sql: str, params: Any = ()) -> Any:
        if "DELETE FROM treasury_reservations" in sql:
            raise OSError("disk I/O error")
        return await real(sql, params)

    db.execute = failing
    try:
        yield
    finally:
        db.execute = real


async def buy(at: World, kind: str, ending: str, fact: str) -> None:
    """매수 하나를 내고 그렇게 끝낸다."""
    at.sent_on = clock.now(KST).strftime("%Y%m%d")
    exchange, filled, tracker = at.exchange, WORLDS[fact], at.desk.tracker
    taken = filled is not None
    if ending in (CUT, DEAD):
        await _cancelled(at, kind, taken, dead=ending == DEAD)
    else:
        answer = (
            NO if ending == REFUSED else {**LOST, UNSAVED: TimeoutError}.get(ending)
        )

        def lost() -> Any:
            if taken:
                exchange._place(exchange.sent[-1][1])
            return answer()

        if answer is not None:
            exchange.refusals = [lost]
        real = tracker.open
        if ending == UNTRACKED:

            async def failing(**_: Any) -> None:
                raise OSError("disk I/O error")

            tracker.open = failing  # type: ignore[method-assign, assignment]
        order = stop_limit() if kind == "stop_limit" else signal(kind)
        broken = _unsaved(at) if ending == UNSAVED else contextlib.nullcontext()
        try:
            with broken:
                await at.desk.give(order)
        finally:
            tracker.open = real  # type: ignore[method-assign]
            exchange.refusals.clear()
    assert len(exchange.orders) == taken
    if filled:
        exchange.fill(filled, 995.0)


async def walked(at: World, cell: str) -> list[dict[str, Any]]:
    """그 칸을 끝까지 걷고 때마다 적은 것을 준다."""
    kind, ending, fact, path = cell.split(" / ")
    at.reclaims = False
    await note(at, ORDERED)
    await buy(at, kind, ending, fact)
    await note(at, "제출의 뒤")
    await PATHS[path](at)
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


def packed(found: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """같은 때를 한 번만 적은 꼴."""
    lines: dict[str, int] = {}
    cells = {}
    for cell, seen in found.items():
        texts = [json.dumps([*at.values()], ensure_ascii=False) for at in seen]
        cells[cell] = [lines.setdefault(text, len(lines)) for text in texts]
    return {"lines": [json.loads(text) for text in lines], "cells": cells}


def unpacked(given: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """``packed`` 를 되돌린 표."""
    names = ("when", "reserved", "budget", "idle", "record")
    return {
        cell: [dict(zip(names, given["lines"][i], strict=True)) for i in numbers]
        for cell, numbers in given["cells"].items()
    }


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        found = packed(asyncio.run(table(Path(folder), CELLS)))
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
