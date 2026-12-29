"""한 종목이 두 표기로 있는 장부의 대사의 표와 그 실행기 (#3958).

``python -m tests.unit._two_spellings_table`` 이 지금의 소스의 표를 낸다. 칸은 「첫 대사
뒤:둘째 대사 뒤:온전한 폴 뒤:온전한 대사 뒤」의 두 줄의 합이고 줄은 ``OUTSIDE`` 의
차례다.
"""

from __future__ import annotations

import asyncio
import itertools
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ante.core import clock
from tests.unit._received_rows_table import FILLER, WHOLE, Bench, bench
from tests.unit._stop_limit_rig import SYMBOL, Hands
from tests.unit._unfinished_rig import NO_KEYS

BOOKS: dict[str, dict[str, float]] = {
    "canonical": {"5930": 6.0, SYMBOL: 4.0},
    "short": {"5930": 6.0, "05930": 4.0},
    "three": {"5930": 5.0, "05930": 3.0, SYMBOL: 2.0},
}
FILLED = 3.0
OUTSIDE = (0.0, 3.0, -3.0)
CELLS = list(
    itertools.product(
        BOOKS, ("none", "buy", "sell"), (WHOLE, NO_KEYS), ("running", "two")
    )
)
"장부, 짧은 표기로 낸 열린 주문(그 셋이 체결됐고 아직 못 봤다), 보유의 꼴, 봇."
type Cell = tuple[str, str, str, str]


@dataclass(frozen=True)
class Sums:
    """증권사의 수량과 네 때의 장부의 합."""

    actual: float
    books: tuple[float, ...]

    def off(self) -> tuple[float, ...]:
        """때마다 실제에서 먼 정도."""
        return tuple(abs(book - self.actual) for book in self.books)


async def _sum(ready: Bench, book: dict[str, float]) -> float:
    return sum([(await ready.book(symbol))[0] for symbol in {*book, SYMBOL}])


async def sums(made: Hands, cell: Cell, outside: float) -> Sums:
    name, side, shape, bots = cell
    ready = await bench(made)
    await ready.put(0.0)
    book = BOOKS[name]
    for symbol, quantity in book.items():
        await ready.put(quantity, symbol)
    await ready.order("buy", symbol=FILLER)
    actual = 10.0 + outside
    if side != "none":
        odno = await ready.order(side, symbol="5930")
        ready.exchange.orders[odno].row["pdno"] = SYMBOL
    await ready.poll()
    if side != "none":
        ready.exchange.fill(FILLED, odno=odno)
        actual += FILLED if side == "buy" else -FILLED
    ready.exchange.positions = {SYMBOL: actual}
    ready.bots = bots
    seen = []
    for _ in range(2):
        await ready.reconcile(shape)
        seen.append(await _sum(ready, book))
    await ready.poll()
    seen.append(await _sum(ready, book))
    await ready.reconcile(WHOLE)
    seen.append(await _sum(ready, book))
    return Sums(actual, tuple(seen))


async def line(path: Path, cell: Cell) -> list[Sums]:
    out = []
    for number, outside in enumerate(OUTSIDE):
        made = Hands(path / f"{'-'.join(cell)}-{number}.db")
        with clock.use_clock(made.clock):
            try:
                out.append(await sums(made, cell, outside))
            finally:
                for desk in made.opened:
                    await desk.shut()
    return out


async def _main() -> None:
    for cell in CELLS:
        with tempfile.TemporaryDirectory() as path:
            found = await line(Path(path), cell)
        text = " ".join(":".join(f"{b:g}" for b in s.books) for s in found)
        print(f"    {cell!r}: {text!r},".replace("'", '"'))


if __name__ == "__main__":
    asyncio.run(_main())
