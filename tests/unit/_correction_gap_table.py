"""대사의 판정과 보정의 사이에 폴이 보류를 거는 칸의 표와 그 실행기 (#3958).

``python -m tests.unit._correction_gap_table`` 이 지금의 소스의 표를 낸다. 칸은 「대사
뒤:보류가 풀린 뒤:온전한 대사 뒤」의 장부이고 줄은 ``OUTSIDE`` 의 차례다.
"""

from __future__ import annotations

import asyncio
import itertools
import tempfile
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.eventbus.events import NotificationEvent, PositionMismatchEvent
from tests.unit._held_reconcile_table import FILLED, OUTSIDE, Kept
from tests.unit._received_rows_table import DAY, FILLER, HELD, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands
from tests.unit._unfinished_rig import NO_KEYS

GAPS = ("mismatch", "critical", "current")
"폴이 끼는 때: 불일치의 이벤트, 알림의 발송, 보정이 장부의 지금 값을 읽은 뒤."
CELLS = list(
    itertools.product(
        GAPS,
        ("buy", "sell"),
        ("open", "cancelled", "past"),
        (False, True),
        (WHOLE, NO_KEYS),
    )
)
"끼는 때, 방향, 주문, 다시 띄운 뒤(이력의 요청이 실패했다)인지, 보유의 꼴."
type Cell = tuple[str, str, str, bool, str]


def _between(ready: Bench, gap: str, row: dict[str, Any]) -> list[bool]:
    """그때 한 번, 어긋난 통보가 온 온전한 폴을 돌린다. 준 목록이 차면 돌리지 않는다."""
    done: list[bool] = []

    async def poll() -> None:
        if done:
            return
        done.append(True)
        row["ord_qty"] = "9"
        await ready.poll()

    async def heard(event: Any) -> None:
        if getattr(event, "title", "포지션 불일치") == "포지션 불일치":
            await poll()

    bus = ready.desk.bus
    if gap == "mismatch":
        bus.subscribe(PositionMismatchEvent, heard)
    elif gap == "critical":
        bus.subscribe(NotificationEvent, heard)
    else:
        ledger: Any = ready.desk.positions
        current = ledger.get_current

        async def read(*args: Any, **given: Any) -> Any:
            found = await current(*args, **given)
            await poll()
            return found

        ledger.get_current = read
    return done


async def kept(made: Hands, cell: Cell, outside: float) -> Kept:
    gap, side, life, booted, shape = cell
    ready = await bench(made)
    await ready.order("buy", symbol=FILLER)
    odno = await ready.order(side)
    if life == "cancelled":
        await ready.desk.tracker.mark_terminal(odno, "cancelled")
    if life == "past":
        made.clock.advance(DAY)
    exchange = ready.exchange
    if booted:
        await ready.desk.shut()
        ready = Bench(await made.boot(start=False), exchange)
        await ready.poll(failed=True)
        made.clock.advance(61)
    else:
        await ready.poll()
    exchange.fill(FILLED, odno=odno)
    row = exchange.orders[odno].row
    actual = HELD + (FILLED if side == "buy" else -FILLED) + outside
    exchange.positions = {SYMBOL: actual}
    done = _between(ready, gap, row)
    books = []
    await ready.reconcile(shape)
    done.append(True)
    books.append((await ready.book())[0])
    row["ord_qty"] = "5"
    await ready.poll()
    await ready.poll()
    books.append((await ready.book())[0])
    await ready.reconcile(WHOLE)
    books.append((await ready.book())[0])
    return Kept(actual, *books)


async def line(path: Path, cell: Cell) -> list[Kept]:
    out = []
    for number, outside in enumerate(OUTSIDE):
        made = Hands(path / f"{'-'.join(map(str, cell))}-{number}.db")
        with clock.use_clock(made.clock):
            try:
                out.append(await kept(made, cell, outside))
            finally:
                for desk in made.opened:
                    if desk.db._writer is not None:
                        await desk.shut()
    return out


async def _main() -> None:
    for cell in CELLS:
        with tempfile.TemporaryDirectory() as path:
            found = await line(Path(path), cell)
        text = " ".join(f"{k.first:g}:{k.freed:g}:{k.last:g}" for k in found)
        print(f"    {cell!r}: {text!r},".replace("'", '"'))


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(_main(), 150))
