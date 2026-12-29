"""체결을 다 반영했다고 말할 수 없는 종목의 대사의 표와 그 실행기 (#3958).

``python -m tests.unit._unseen_reconcile_table`` 이 지금의 소스의 표를 낸다. 다시 띄운
뒤의 카치업이 온전하거나 끊기거나 실패한 자리와, 주문번호 없는 체결이 온 자리다. 칸은
「첫 대사 뒤:둘째 대사 뒤:체결이 든 뒤:다음 대사 뒤」의 장부이고 줄은 ``OUTSIDE`` 의
차례다.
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
from tests.unit._unfinished_rig import NO_KEYS

FILLED = 4.0
OUTSIDE = (0.0, 2.0, -2.0)
LIVES = ("open", "past", "cancelled", "old")
BOOTED = list(
    itertools.product(
        ("held", "unseen"),
        ("buy", "sell"),
        LIVES,
        ("whole", "cut", "failed"),
        (WHOLE, NO_KEYS),
    )
)
"""끄기 전에 통보가 보류됐는지 아무것도 못 봤는지, 방향, 주문(열림, 지난 날의 것,
오늘 취소, 사흘 전 취소), 카치업, 보유의 꼴."""
NAMELESS = list(
    itertools.product(
        ("nameless",), ("buy", "sell"), LIVES[:3], ("nameless",), (WHOLE, NO_KEYS)
    )
)
SPELLED = {"short": "5930", "blank": "  ", "spaced": f" {SYMBOL} "}
"번호 없는 체결의 종목의 표기. 앞의 0이 없음, 공백뿐, 앞뒤의 공백."
MISSPELLED = list(
    itertools.product(
        ("nameless",), ("buy", "sell"), LIVES[:3], SPELLED, (WHOLE, NO_KEYS)
    )
)
type Cell = tuple[str, str, str, str, str]


@dataclass(frozen=True)
class Walk:
    """증권사의 수량과 네 때의 장부."""

    actual: float
    first: float
    second: float
    filled: float
    last: float

    def twice(self, book: float) -> bool:
        """그 대사가 고친 뒤 같은 체결이 한 번 더 들었는지."""
        return book == self.actual != self.filled

    @property
    def stuck(self) -> bool:
        return self.last == 0.0 != self.actual


async def _placed(made: Hands, ready: Bench, side: str, life: str) -> str:
    """주문을 두고 그 뒤의 날까지 온다. 가장 이른 다른 주문이 시작일을 붙든다."""
    await ready.order("buy", symbol=FILLER)
    odno = await ready.order(side)
    if life in ("cancelled", "old"):
        await ready.desk.tracker.mark_terminal(odno, "cancelled")
    for _ in range({"past": 1, "old": 3}.get(life, 0)):
        await ready.poll(cut=NO_KEYS)
        made.clock.advance(DAY)
    return odno


async def walk(made: Hands, cell: Cell, outside: float) -> Walk:
    kind, side, life, catch_up, shape = cell
    ready = await bench(made)
    odno = await _placed(made, ready, side, life)
    exchange = ready.exchange
    row: dict[str, Any] = exchange.orders[odno].row
    exchange.fill(FILLED, odno=odno)
    if kind == "held":
        row["ord_qty"] = "9"
        await ready.poll()
    if kind == "nameless":
        row["odno"], row["pdno"] = "", SPELLED.get(catch_up, SYMBOL)
        await ready.poll()
    else:
        await ready.desk.shut()
        ready = Bench(await made.boot(start=False), exchange)
        exchange.hidden = set(exchange.orders) if catch_up == "cut" else set()
        await ready.poll(
            cut=NO_KEYS if catch_up == "cut" else "", failed=catch_up == "failed"
        )
        exchange.hidden = set()
    actual = HELD + (FILLED if side == "buy" else -FILLED) + outside
    exchange.positions = {SYMBOL: actual}
    books = []
    for skip in (catch_up in ("cut", "failed"), False):
        await ready.reconcile(shape, skip_external_buy=skip)
        books.append((await ready.book())[0])
    row.update(ord_qty="5", odno=odno, pdno=SYMBOL)
    made.clock.advance(61)
    await ready.poll()
    await ready.poll()
    books.append((await ready.book())[0])
    await ready.reconcile(shape)
    books.append((await ready.book())[0])
    return Walk(actual, *books)


async def line(path: Path, cell: Cell) -> list[Walk]:
    out = []
    for number, outside in enumerate(OUTSIDE):
        made = Hands(path / f"{'-'.join(cell)}-{number}.db")
        with clock.use_clock(made.clock):
            try:
                out.append(await walk(made, cell, outside))
            finally:
                for desk in made.opened:
                    if desk.db._writer is not None:
                        await desk.shut()
    return out


def counted(found: list[Walk]) -> tuple[int, int, int]:
    """첫 대사와 둘째 대사가 적어 두 번 센 칸과, 장부가 0으로 남은 칸."""
    return (
        sum(w.twice(w.first) for w in found),
        sum(w.twice(w.second) for w in found),
        sum(w.stuck for w in found),
    )


async def _main() -> None:
    for name, cells in (
        ("BOOTED", BOOTED),
        ("NAMELESS", NAMELESS),
        ("MISSPELLED", MISSPELLED),
    ):
        print(name)
        every = []
        for cell in cells:
            with tempfile.TemporaryDirectory() as path:
                found = await line(Path(path), cell)
            every += found
            text = " ".join(
                f"{w.first:g}:{w.second:g}:{w.filled:g}:{w.last:g}" for w in found
            )
            print(f"    {cell!r}: {text!r},".replace("'", '"'))
        print(f"# {counted(every)}")


if __name__ == "__main__":
    asyncio.run(_main())
