"""대사의 뒤에 자기 체결이 드는 칸의 표와 그 실행기 (#3958).

``python -m tests.unit._received_rows_fills whole|no_keys`` 가 지금의 소스의 표를 낸다.
칸은 「대사 뒤의 장부:그 뒤 온전한 폴 뒤의 장부」이고 줄은 외부 거래의 크기의 차례다.
"""

from __future__ import annotations

import asyncio
import contextlib
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ante.core import clock
from tests.unit._received_rows_table import (
    DAY,
    FILLER,
    HELD,
    WHOLE,
    Bench,
    bench,
)
from tests.unit._stop_limit_rig import SYMBOL, Hands
from tests.unit._unfinished_rig import KEY_NOT_TEXT, NO_KEYS

FILLED = 4.0
"자기 주문의 다섯 주 가운데 증권사에서 체결된 수량."
OUTSIDE = (-6.0, -2.0, 0.0, 2.0, 6.0)
OWN = (
    "sell",
    "sell_past",
    "sell_cancelled",
    "sell_failed",
    "sell_old",
    "buy",
    "buy_past",
    "buy_cancelled",
    "buy_old",
)
"""자기 주문. ``old`` 는 사흘 전에 내고 취소한 주문이고, 더 오래된 다른 종목의 주문이
조회의 시작일을 붙들고 있다."""
PATHS = (
    "between",
    "cut",
    "seen",
    "failed",
    "broken",
    "never",
    "asking",
    "applying",
    "apply_failed",
)
"""대사가 끼는 때. 온전한 폴의 뒤(체결은 그 뒤), 체결이 받지 못한 쪽에 있는 끊긴 이력,
체결이 받은 쪽에 있는 끊긴 이력, 요청의 실패, 깨진 키, 폴이 없음, 이력을 묻는 중, 체결을
반영하기 바로 앞, 반영의 실패의 뒤다."""


@dataclass(frozen=True)
class Seen:
    """한 칸: 증권사의 수량, 대사 뒤, 온전한 폴 뒤, 다음 대사 뒤의 장부."""

    actual: float
    first: float
    filled: float
    last: float


async def _own(ready: Bench, made: Hands, own: str) -> str:
    side, _, ended = own.partition("_")
    if ended == "past":
        odno = await ready.order(side)
        made.clock.advance(DAY)
        await ready.order("buy", symbol=FILLER)
        return odno
    if ended == "old":
        await ready.order("buy", symbol=FILLER)
        await ready.poll(cut=NO_KEYS)
        made.clock.advance(DAY)
        odno = await ready.order(side, "cancelled")
        for _ in range(3):
            await ready.poll(cut=NO_KEYS)
            made.clock.advance(DAY)
        return odno
    await ready.order("buy", symbol=FILLER)
    return await ready.order(side, ended)


async def _through(
    ready: Bench,
    path: str,
    fill: Callable[[], None],
    meet: Callable[[], Awaitable[Any]],
) -> None:
    """체결과 폴과 대사를 그 차례로 태운다."""
    poller: Any = ready.desk.poller
    if path == "between":
        await ready.poll()
        fill()
        await meet()
        return
    fill()
    if path in ("asking", "applying", "apply_failed"):
        owner, name = (
            (poller._broker, "get_order_history")
            if path == "asking"
            else (poller._applier, "apply_cumulative")
        )
        original = getattr(owner, name)
        entered = False

        async def between(*args: Any, **given: Any) -> Any:
            """대사는 처음에 한 번 낀다. 뒤의 것은 못 읽은 날을 따로 묻는 조회다."""
            nonlocal entered
            again, entered = entered, True
            if path == "asking":
                answer = await original(*args, **given)
                if not again:
                    await meet()
                return answer
            if path == "apply_failed":
                raise RuntimeError("fake")
            if not again:
                await meet()
            return await original(*args, **given)

        setattr(owner, name, between)
        try:
            await ready.poll()
        finally:
            setattr(owner, name, original)
        if path == "apply_failed":
            await meet()
        return
    if path == "cut":
        ready.exchange.hidden = set(ready.exchange.orders)
    if path in ("cut", "seen"):
        await ready.poll(cut=NO_KEYS)
    if path == "failed":
        await ready.poll(failed=True)
    if path == "broken":
        ready.exchange.hidden = set(ready.exchange.orders)
        await ready.poll(cut=KEY_NOT_TEXT)
    ready.exchange.hidden = set()
    await meet()


async def _nothing(_: Bench, when: str) -> None:
    """보지 않는다."""


async def seen(
    made: Hands,
    own: str,
    path: str,
    outside: float,
    shape: str,
    last: str = WHOLE,
    look: Callable[[Bench, str], Awaitable[None]] = _nothing,
) -> Seen:
    """칸 하나. ``look`` 은 대사의 바로 뒤와 온전한 폴의 바로 뒤에 부른다."""
    ready = await bench(made, polled=path != "never" or own.endswith("old"))
    odno = await _own(ready, made, own)
    sign = -1.0 if own.startswith("sell") else 1.0
    actual = HELD + sign * FILLED + outside
    met: list[float] = []

    async def meet() -> None:
        ready.exchange.positions = {SYMBOL: actual}
        await ready.reconcile(shape)
        met.append((await ready.book())[0])
        await look(ready, "대사 뒤")

    await _through(ready, path, lambda: ready.exchange.fill(FILLED, odno=odno), meet)
    if not met:
        await meet()
    (first,) = met
    ready.exchange.hidden = set()
    await ready.poll()
    filled = (await ready.book())[0]
    await look(ready, "폴 뒤")
    await ready.reconcile(last)
    return Seen(actual, first, filled, (await ready.book())[0])


async def shut_all(made: Hands) -> None:
    for desk in made.opened:
        with contextlib.suppress(Exception):
            await desk.shut()


async def row(path: Path, own: str, when: str, shape: str) -> list[Seen]:
    """외부 거래의 크기마다의 칸."""
    out = []
    for number, outside in enumerate(OUTSIDE):
        made = Hands(path / f"{own}-{when}-{shape}-{number}.db")
        with clock.use_clock(made.clock):
            try:
                out.append(await seen(made, own, when, outside, shape))
            finally:
                await shut_all(made)
    return out


async def _main(shape: str) -> None:
    for own in OWN:
        for when in PATHS:
            with tempfile.TemporaryDirectory() as path:
                found = await row(Path(path), own, when, shape)
            text = " ".join(f"{s.first:g}:{s.filled:g}" for s in found)
            print(f'    ("{own}", "{when}"): "{text}",')


if __name__ == "__main__":
    import sys

    asyncio.run(_main(sys.argv[1]))
