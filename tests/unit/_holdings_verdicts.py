"""보유가 끝까지 오지 않는 동안의 규칙의 판정의 격자와 그 실행기 (#3933).

``python -m tests.unit._holdings_verdicts`` 는 지금의 소스의 표를 낸다. 고치기 전의 표는
``unfinished_holdings_before`` 에 글자로 있다. 증권사의 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

import asyncio
import itertools
import tempfile
from datetime import UTC
from pathlib import Path
from typing import Any

from ante.core import clock
from ante.strategy import Signal
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands
from tests.unit._unfinished_rig import HOLDINGS, LOT, SHAPES, CutExchange, cut_hands

WHOLE = "whole"
NEW, OUTSIDE = "111110", "222220"
FRESH = ("333330", "333340", "333350", "333360", "333370")
PERIODS = (0, 1, 2, 3, 5)
"매수와 매도를 내는 때(동기화의 주기로 센다). 그 사이의 주기마다 동기화한다."

"""``size`` 는 모두 거부되고 ``size_wide`` 는 모두 나간다 — 두 쪽의 바뀜을 본다."""

RULES: dict[str, dict[str, Any]] = {
    "unrealized": {
        "type": "unrealized_loss_limit",
        "max_unrealized_loss_percent": 0.0015,
    },
    "exposure": {
        "type": "total_exposure_limit",
        "max_exposure_percent": 1.0,
        "max_exposure_amount": 15_000.0,
    },
    "size": {"type": "position_size", "max_position_percent": 0.001095},
    "size_wide": {"type": "position_size", "max_position_percent": 0.0115},
}
type Cell = tuple[bool, bool, bool, str, float]
CELLS: list[Cell] = list(
    itertools.product(
        (True, False),
        (False, True),
        (True, False),
        ("same", "sold", "bought"),
        (800.0, 1000.0, 1600.0),
    )
)
"직전의 온전한 동기화, 그 뒤에 산 종목인가, 받은 쪽인가, 외부 보유, 가진 종목의 시세."


def _limit(symbol: str, side: str = "buy", quantity: float = 1.0) -> Signal:
    return Signal(symbol, side, quantity, order_type="limit", price=1000.0)


async def _stamp(desk: Desk) -> None:
    """SQLite의 시계가 찍은 포지션의 시각을 가짜 시계의 때로 맞춘다."""
    now = clock.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    await desk.db.execute("UPDATE positions SET updated_at = ?", (now,))


async def _sync(desk: Desk) -> None:
    try:
        await desk.treasury._do_sync(desk.broker, desk.positions)
    except Exception:
        pass


async def _placed(desk: Desk, exchange: CutExchange, asked: Signal) -> bool:
    before = len(exchange.placed)
    await desk.give(asked)
    return len(exchange.placed) > before


async def verdicts(made: Hands, rule: str, shape: str, cell: Cell) -> tuple[str, bool]:
    """때마다의 매수(나가면 ``o``, 거부면 ``x``)와, 매도가 모두 나갔는지."""
    prior, bought_after, received, outside, price = cell
    exchange = cut_hands(made)
    desk = await made.boot()
    await desk.hold()
    exchange.holding = None
    exchange.positions = {SYMBOL: LOT}
    if outside != "bought":
        exchange.positions[OUTSIDE] = 100.0
    made.clock.advance(60)
    desk.treasury._sync_interval_seconds = 300
    if prior:
        await desk.treasury._do_sync(desk.broker, desk.positions)
    started = made.clock.monotonic()
    target = SYMBOL
    if bought_after:
        target = NEW
        made.clock.advance(10)
        await desk.give(_limit(NEW, quantity=LOT))
        exchange.fill(LOT)
        await desk.poll()
        exchange.positions[NEW] = LOT
        await _stamp(desk)
    else:
        await desk.db.execute("UPDATE positions SET updated_at = '2026-12-01 00:00:00'")
    exchange.positions[OUTSIDE] = 0.0 if outside == "sold" else 100.0
    exchange.prices = {symbol: price for symbol in (SYMBOL, NEW)}
    exchange.hidden = set() if received else {target, OUTSIDE}
    exchange.cut = {} if shape == WHOLE else {HOLDINGS: shape}
    desk.engine.load_rules_from_config([{**RULES[rule], "enabled": True}])

    seen, sold = "", True
    fresh = iter(FRESH)
    for period in range(PERIODS[-1] + 1):
        if period:
            made.clock.advance(started + 300 * period - made.clock.monotonic())
            await desk.poll()
            await _sync(desk)
        if period in PERIODS:
            wanted = target if rule == "size" else next(fresh)
            seen += "o" if await _placed(desk, exchange, _limit(wanted)) else "x"
            sold &= await _placed(desk, exchange, _limit(target, "sell"))
    return seen, sold


async def table(rule: str, shape: str, path: Path, hand: Any) -> tuple[str, bool]:
    """격자의 한 줄. ``CELLS`` 의 차례다."""
    row, sold = [], True
    for number, cell in enumerate(CELLS):
        made = Hands(path / f"{rule}-{shape}-{number}.db")
        made.clock = hand
        try:
            seen, sells = await verdicts(made, rule, shape, cell)
        finally:
            for desk in made.opened:
                await desk.shut()
        row.append(seen)
        sold &= sells
    return " ".join(row), sold


async def _main() -> None:
    for rule, shape in itertools.product(RULES, (WHOLE, *SHAPES)):
        with tempfile.TemporaryDirectory() as path:
            hand = Hands(Path(path) / "unused.db").clock
            with clock.use_clock(hand):
                row, sold = await table(rule, shape, Path(path), hand)
        print("ROW", rule, shape, sold, row)


if __name__ == "__main__":
    asyncio.run(_main())
