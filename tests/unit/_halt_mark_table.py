"""정지의 때와 제출의 끝마다 다시 취소하는 주문을 적는 표 (#3945 W3).

봇 관리자, 게이트웨이, 추적기, 제출 기록과 다시 취소하는 작업이 실제이고 증권사의
HTTP와 시계만 가짜다. 접수 여부를 모르던 주문을 뒤에 추적하는 길은 아직 없어, 추적에
그 주문의 행을 적는 것으로 흉내 낸다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지
않는다.

``fixtures/halt_mark_before.json`` 을 다시 뜨려면 고치기 전의 소스 위에서
``PYTHONPATH=src:. python -m tests.unit._halt_mark_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC
from itertools import product
from pathlib import Path
from typing import Any

from ante.broker.fill_scheduler import business_date_kst
from ante.core import clock
from ante.eventbus.events import OrderRequestEvent
from tests.unit._async_test_utils import until
from tests.unit._leftover_rig import listed, restored, retries, rounds
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LIMIT,
    LOT,
    NO,
    SYMBOL,
    Desk,
    Hands,
    signal,
    within,
)

UNSENT, SENDING, ANSWERED, ENDED = (
    "보내기 앞",
    "보내는 도중",
    "답의 뒤이고 추적의 앞",
    "제출의 처리의 뒤",
)
"정지의 때."
OK, UNKNOWN, UNTRACKED, CUT = "성공", "접수 여부 미상", "추적의 실패", "끊김"
"제출의 끝."
NEVER, EARLY, LATE = "추적되지 않음", "다시 띄우기 앞에 추적", "다시 띄운 뒤에 추적"
"접수 여부를 모르던 주문이 뒤에 추적되는 때."
STAY, REBOOT = "그대로", "다시 띄움"
RERUN, RERUN_REBOOT = "다시 실행", "다시 실행하고 다시 띄움"
UNSAVED = "저장하지 못한 다시 실행 뒤에 다시 띄움"
UNSAVED_UNKNOWN = "저장하지 못한 다시 실행의 모르는 주문이 다시 띄운 뒤에 추적"
PATHS = (STAY, REBOOT, RERUN, RERUN_REBOOT, UNSAVED, UNSAVED_UNKNOWN)
RERUNS = {RERUN, RERUN_REBOOT, UNSAVED, UNSAVED_UNKNOWN}
STAYS = {STAY, RERUN}
SUBJECT, NEW = "그 주문", "다시 실행한 뒤의 주문"
CELL_SECONDS = 60.0
OTHERS = ("남은 주문 1", "남은 주문 2")

type Cell = tuple[str, str, str, int, str]


def _reached(cell: Cell) -> bool:
    """있을 수 있는 칸인가."""
    when, end, late, _, path = cell
    if (when, end) == (ANSWERED, UNKNOWN):
        return False
    if late == NEVER:
        return True
    return left_unknown(when, end) and not (late == LATE and path in STAYS)


def left_unknown(when: str, end: str) -> bool:
    """그 제출이 추적 없이 접수 여부를 모르는 채 끝나는가."""
    cut = end == CUT and when in (SENDING, ENDED)
    return cut or end in (UNKNOWN, UNTRACKED)


CELLS: list[Cell] = [
    cell
    for cell in product(
        (UNSENT, SENDING, ANSWERED, ENDED),
        (OK, UNKNOWN, UNTRACKED, CUT),
        (NEVER, EARLY, LATE),
        (0, 1, 2),
        PATHS,
    )
    if _reached(cell)
]


@dataclass
class Parked:
    """제출 하나를 붙드는 자리."""

    at: str
    end: str
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    go: asyncio.Event = field(default_factory=asyncio.Event)

    async def wait(self, here: str) -> None:
        if here == self.at:
            self.entered.set()
            await self.go.wait()


class _Reply:
    """증권사가 받은 뒤에 붙들린 답."""

    def __init__(self, inner: Any, parked: Parked) -> None:
        self._inner, self._parked = inner, parked

    async def __aenter__(self) -> Any:
        made = await self._inner.__aenter__()
        await self._parked.wait(SENDING)
        if self._parked.end == UNKNOWN:
            raise TimeoutError
        return made

    async def __aexit__(self, *_: object) -> None:
        return None


@contextlib.contextmanager
def parking(desk: Desk, parked: Parked) -> Any:
    """그 제출의 준비와 답과 추적의 앞을 붙들거나 실패하게 한다."""
    gateway: Any = desk.gateway
    tracker: Any = desk.tracker
    exchange: Any = desk.exchange
    prepare, opens, post = gateway._prepare_submit, tracker.open, exchange.post

    async def prepared(*args: Any) -> Any:
        broker = await prepare(*args)
        await parked.wait(UNSENT)
        return broker

    async def opened(**given: Any) -> None:
        await parked.wait(ANSWERED)
        if parked.end == UNTRACKED:
            raise OSError("가짜 저장 실패")
        await opens(**given)

    def posted(url: str, headers: Any, json: Any, **more: Any) -> Any:
        inner = post(url, headers, json, **more)
        return _Reply(inner, parked) if "PDNO" in json else inner

    gateway._prepare_submit, tracker.open = prepared, opened
    exchange.post = posted
    try:
        yield
    finally:
        gateway._prepare_submit, tracker.open = prepare, opens
        exchange.post = post


async def adopt(desk: Desk, order_id: str, number: str) -> None:
    """접수 여부를 모르던 주문을 뒤늦게 추적에 적는다(흉내)."""
    now = clock.now(UTC)
    await desk.tracker.open(
        order_id=order_id,
        account_id=ACCOUNT,
        bot_id=BOT,
        strategy_id="s1",
        broker_order_id=number,
        symbol=SYMBOL,
        side="sell",
        order_type="limit",
        ordered_qty=LOT,
        submitted_date=business_date_kst(now),
        submitted_at=now.isoformat(),
        order_price=LIMIT,
    )
    assert await desk.status(order_id) == "open"


async def ask(desk: Desk) -> tuple[asyncio.Task[None], str]:
    """매도 하나를 외부 시그널로 내기 시작하고 그 주문의 ID를 준다."""
    asked: list[Any] = []
    desk.bus.subscribe(OrderRequestEvent, asked.append, priority=1000)
    try:
        sending = asyncio.ensure_future(desk.enter("external", signal("limit", "sell")))
        await until(lambda: asked or sending.done(), "주문의 요청")
    finally:
        desk.bus.unsubscribe(OrderRequestEvent, asked.append)
    return sending, str(asked[0].event_id)


async def submitted(desk: Desk, when: str, end: str) -> str:
    """제출 하나와, 그 도중이나 뒤의 정지."""
    held = SENDING if (when, end) == (ENDED, CUT) else when
    parked = Parked(held, end)
    with parking(desk, parked):
        sending, order_id = await ask(desk)
        try:
            if held != ENDED:
                await within(parked.entered.wait())
            if when != ENDED:
                await desk.stop()
            if end == CUT:
                sending.cancel()
        finally:
            parked.go.set()
        with contextlib.suppress(asyncio.CancelledError):
            await within(sending)
    if when == ENDED:
        await desk.stop()
    return order_id


async def _broken(*_: Any, **__: Any) -> None:
    raise OSError("가짜 저장 실패")


def last_number(desk: Desk) -> str:
    """증권사가 마지막으로 받은 주문의 번호. 없으면 빈 글이다."""
    return next(reversed(desk.exchange.orders), "")


async def forget_the_ids(desk: Desk) -> None:
    """저장된 정지를 ID가 적히지 않은 옛 꼴로 되돌린다."""
    [row] = await desk.db.fetch_all("SELECT updated_at FROM bot_desired")
    head, bar, last = row["updated_at"].partition("|")
    text = head.partition(",")[0] + bar + last
    await desk.db.execute("UPDATE bot_desired SET updated_at = ?", (text,))


async def walked(hands: Hands, cell: Cell, *, old: bool = False) -> list[str]:
    """그 칸에서 다시 취소한 주문의 이름. ``old`` 면 옛 꼴의 표지로 다시 띄운다."""
    when, end, late, others, path = cell
    desk = await hands.boot()
    names = {}
    if others:
        asked = await desk.give(*[signal("limit", "sell")] * others)
        names = dict(zip(asked, OTHERS, strict=False))
    exchange: Any = desk.exchange
    accept = exchange._cancel
    exchange._cancel = lambda _: NO
    hands.clock.advance(1.5)
    order_id = await submitted(desk, when, end)
    names[order_id] = SUBJECT
    number = last_number(desk)
    hands.clock.advance(1.5)
    new, new_number = "", ""
    if path in RERUNS:
        manager: Any = desk.manager
        if path in (UNSAVED, UNSAVED_UNKNOWN):
            manager._desired.save = _broken
        await within(manager.start_bot(BOT))
        ending = UNKNOWN if path == UNSAVED_UNKNOWN else OK
        with parking(desk, Parked(ENDED, ending)):
            sending, new = await ask(desk)
            await within(sending)
        names[new] = NEW
        new_number = last_number(desk)
    if late == EARLY:
        await adopt(desk, order_id, number)
    if path not in STAYS:
        desk = await restored(hands)
        if old:
            await forget_the_ids(desk)
        await listed(desk)
    if late == LATE:
        await adopt(desk, order_id, number)
    if path == UNSAVED_UNKNOWN:
        await adopt(desk, new, new_number)
    exchange._cancel = accept
    seen = retries(desk)
    await rounds(desk, hands, 2)
    return sorted({names[event.order_id] for event in seen})


async def table(
    folder: Path, cells: list[Cell], *, old: bool = False
) -> dict[str, list[str]]:
    """그 칸들의 표. 칸마다 시계와 DB가 새것이다."""
    found = {}
    for i, cell in enumerate(cells):
        hands = Hands(folder / f"{i}.db")
        with clock.use_clock(hands.clock):
            try:
                async with asyncio.timeout(CELL_SECONDS):
                    found[named(cell)] = await walked(hands, cell, old=old)
            finally:
                for desk in reversed(hands.opened):
                    if desk.db._writer is not None:
                        await desk.shut()
    return found


def named(cell: Cell) -> str:
    return " / ".join(map(str, cell))


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder), CELLS))
    packed: dict[str, list[str]] = {}
    for cell, labels in found.items():
        packed.setdefault(" + ".join(labels), []).append(cell)
    text = json.dumps(packed, ensure_ascii=False, indent=1)
    path.write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
