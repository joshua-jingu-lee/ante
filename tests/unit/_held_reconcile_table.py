"""통보가 보류된 체결이 있는 종목의 대사의 표와 그 실행기 (#3958, #3903).

``python -m tests.unit._held_reconcile_table`` 이 지금의 소스의 표를 낸다. 자기 주문
다섯 주 가운데 네 주가 체결됐고 그 행의 주문 수량이 어긋나 보류된 자리다. 칸은
「대사 뒤:보류가 풀린 뒤:다음 대사 뒤」의 장부이고
줄은 외부 거래의 크기(``OUTSIDE``)의 차례다.
"""

from __future__ import annotations

import asyncio
import itertools
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.unit._received_rows_table import DAY, FILLER, HELD, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands
from tests.unit._unfinished_rig import ACCOUNT, NO_KEYS

SIDES, LIVES = ("buy", "sell"), ("open", "past", "cancelled")
FILLED = 4.0
OUTSIDE = (0.0, 2.0, -2.0)
CELLS = list(itertools.product(SIDES, LIVES, ("whole", "cut"), (WHOLE, NO_KEYS)))
"방향, 주문(열림, 지난 날의 것, 취소됨), 마지막 이력, 보유의 꼴."


@dataclass(frozen=True)
class Kept:
    """증권사의 수량과 세 때의 장부."""

    actual: float
    first: float
    freed: float
    last: float

    @property
    def twice(self) -> bool:
        """고친 뒤 같은 체결이 한 번 더 들었는지."""
        return self.first == self.actual != self.freed

    @property
    def stuck(self) -> bool:
        """장부가 0이 되어 다음 대사도 고치지 않는지."""
        return self.last == 0.0 != self.actual


async def held(made: Hands, side: str, life: str, history: str) -> tuple[Bench, Any]:
    """체결의 통보가 보류된 계좌와 그 행."""
    ready = await bench(made)
    await ready.order("buy", symbol=FILLER)
    odno = await ready.order(side)
    if life == "cancelled":
        await ready.desk.tracker.mark_terminal(odno, "cancelled")
    if life == "past":
        made.clock.advance(DAY)
        await ready.order("buy", symbol=FILLER)
    ready.exchange.fill(FILLED, odno=odno)
    row = ready.exchange.orders[odno].row
    row["ord_qty"] = "9"
    await ready.poll(cut="" if history == "whole" else NO_KEYS)
    tracker: Any = ready.desk.tracker
    if hasattr(tracker, "held_fills"):
        assert len(tracker.held_fills(ACCOUNT)) == 1
    return ready, row


async def kept(made: Hands, cell: tuple[str, str, str, str], outside: float) -> Kept:
    side, life, history, shape = cell
    ready, row = await held(made, side, life, history)
    actual = HELD + (FILLED if side == "buy" else -FILLED) + outside
    ready.exchange.positions = {SYMBOL: actual}
    books = []
    await ready.reconcile(shape)
    books.append((await ready.book())[0])
    row["ord_qty"] = "5"
    await ready.poll()
    await ready.poll()
    books.append((await ready.book())[0])
    await ready.reconcile(shape)
    books.append((await ready.book())[0])
    return Kept(actual, *books)


async def line(path: Path, cell: tuple[str, str, str, str]) -> list[Kept]:
    out = []
    for number, outside in enumerate(OUTSIDE):
        made = Hands(path / f"{'-'.join(cell)}-{number}.db")
        with clock.use_clock(made.clock):
            try:
                out.append(await kept(made, cell, outside))
            finally:
                for desk in made.opened:
                    await desk.shut()
    return out


async def _main() -> None:
    twice, stuck = 0, 0
    for cell in CELLS:
        with tempfile.TemporaryDirectory() as path:
            found = await line(Path(path), cell)
        twice += sum(k.twice for k in found)
        stuck += sum(k.stuck for k in found)
        text = " ".join(f"{k.first:g}:{k.freed:g}:{k.last:g}" for k in found)
        print(f"    {cell!r}: {text!r},".replace("'", '"'))
    print(f"# twice={twice} stuck={stuck}")


if __name__ == "__main__":
    asyncio.run(_main())
