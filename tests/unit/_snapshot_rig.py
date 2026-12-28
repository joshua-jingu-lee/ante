"""실전의 일별 스냅샷과 다음 날의 일일 손실 한도의 격자 (#3955).

고치기 전의 표는 ``python -m tests.unit._snapshot_rig`` 를 고치기 전의 소스에서 돌려
``fixtures/asset_snapshots_before.json`` 으로 떴다. 제품을 고칠 때 따라 고치지 않는다.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import sys
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from ante.core import clock
from ante.eventbus.events import DailyReportEvent
from ante.rule.global_rules import DailyLossLimitRule
from tests.unit._exposure_rig import (
    INTERVAL,
    LIMIT_BUY,
    MODIFY,
    NO_BALANCE,
    NO_HOLDINGS,
    OUTSIDE,
    OUTSIDE_TOO,
    OWN_TOO,
    UNFINISHED,
    WHOLE,
    Verdict,
    judge,
    lines,
    opened,
    sync,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, SYMBOL, Desk

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "asset_snapshots_before.json"
OTHER_BOT = "bot-b"
ASSETS = (
    "total_asset",
    "ante_eval_amount",
    "ante_purchase_amount",
    "unallocated",
    "account_balance",
    "total_allocated",
    "bot_count",
)
PROFITS = {
    "daily_pnl": 5.0,
    "daily_return": 0.25,
    "net_trade_amount": 7.0,
    "unrealized_pnl": 9.0,
}

SEQUENCES = (
    (WHOLE,),
    (NO_HOLDINGS,),
    (NO_BALANCE,),
    (NO_HOLDINGS, NO_BALANCE),
    (UNFINISHED,),
    (UNFINISHED, NO_HOLDINGS),
    (NO_HOLDINGS, UNFINISHED),
)
OUTSIDES = {
    "none": ((0, 0), (0, 0)),
    "same": ((4, 2), (4, 2)),
    "sold": ((4, 2), (0, 0)),
    "sold_big": ((40, 0), (0, 0)),
    "bought": ((0, 0), (4, 2)),
}
"두 외부 종목의 수량의 앞과 뒤."
OWNED = {"held": ((10, 3), (10, 3)), "more": ((10, 0), (14, 3)), "none": ((0, 0),) * 2}
HELD = (SYMBOL, OWN_TOO, OUTSIDE, OUTSIDE_TOO)
HIDDEN = tuple(
    frozenset(s for s, kept in zip(HELD, mask, strict=True) if kept)
    for mask in itertools.product((False, True), repeat=4)
)


class State(NamedTuple):
    """스냅샷이 찍힐 때까지 온 길. ``paired`` 가 거짓이면 짝이 사라진 뒤다."""

    sequence: tuple[str, ...]
    hidden: frozenset[str]
    outside: str
    owned: str
    price: float
    unallocated: float
    paired: bool


STATES = tuple(
    State(sequence, hidden, *rest, paired)
    for paired in (True, False)
    for sequence in SEQUENCES
    for hidden in (
        HIDDEN[:1]
        if UNFINISHED not in sequence
        else HIDDEN
        if paired
        else (HIDDEN[0], HIDDEN[3], HIDDEN[-1])
    )
    for rest in itertools.product(OUTSIDES, OWNED, (700.0, 1600.0), (0.0, 3_000.0))
)
EARLIER = (None, 6_000.0, 60_000.0)
"앞의 날의 행의 총 자산."
LOSS = 700.0
DAY, YESTERDAY = "2026-12-29", "2026-12-28"


async def hold(desk: Desk, bot: str, symbol: str, quantity: float) -> None:
    """우리 포지션의 행 하나를 그 수량으로 둔다. 평단은 1000이다."""
    await desk.db.execute(
        "INSERT INTO positions (bot_id, symbol, quantity, avg_entry_price, account_id)"
        " VALUES (?, ?, ?, 1000.0, ?)"
        " ON CONFLICT(account_id, bot_id, symbol) DO UPDATE SET"
        " quantity = excluded.quantity, avg_entry_price = 1000.0",
        (bot, symbol, quantity, ACCOUNT),
    )


async def _show(desk: Desk, state: State, *, after: bool) -> None:
    exchange: Any = desk.exchange
    own = OWNED[state.owned][after]
    outside = OUTSIDES[state.outside][after]
    exchange.positions = {
        s: float(q) for s, q in zip(HELD, (*own, *outside), strict=True)
    }
    exchange.prices = {s: state.price for s in HELD} if after else {}
    exchange.total = None
    for symbol, quantity in zip((SYMBOL, OWN_TOO), own, strict=True):
        await hold(desk, BOT, symbol, quantity)


def forget_pair(treasury: Any) -> None:
    """서버를 다시 띄운 것처럼 메모리의 짝만 지운다(저장된 값은 남는다)."""
    treasury._whole_sync = None


async def reach(desk: Desk, state: State) -> None:
    """온전한 동기화에서 시작해 그 길을 지난다. 끝은 마지막 동기화의 바로 뒤다."""
    treasury: Any = desk.treasury
    exchange: Any = desk.exchange
    await _show(desk, state, after=False)
    exchange.hidden = set()
    await sync(desk, WHOLE)
    await _show(desk, state, after=True)
    exchange.hidden = set(state.hidden)
    for outcome in state.sequence:
        desk.hand.advance(INTERVAL)  # type: ignore[attr-defined]
        await sync(desk, outcome)
    treasury._unallocated = state.unallocated
    if not state.paired:
        forget_pair(treasury)


def report() -> DailyReportEvent:
    return DailyReportEvent(account_id=ACCOUNT, report_date=DAY, **PROFITS)


async def saved(desk: Desk) -> dict[str, Any] | None:
    """두 저장을 차례로 부르고 그날의 행을 준다. 두 저장은 같은 자산의 값을 적는다."""
    treasury: Any = desk.treasury
    await treasury.save_daily_snapshot(DAY)
    first = await treasury.get_daily_snapshot(DAY)
    given = await treasury.take_snapshot(report())
    row = await treasury.get_daily_snapshot(DAY)
    assert (first is None) == (given is None) == (row is None)
    if row is None or first is None or given is None:
        return None
    assert [first[k] for k in ASSETS] == [row[k] for k in ASSETS]
    kept = {k: row[k] for k in (*ASSETS, *PROFITS)}
    assert {k: given[k] for k in kept} == kept
    assert row["total_asset"] == row["ante_eval_amount"] + row["unallocated"]
    return kept


async def wipe(desk: Desk) -> None:
    await desk.db.execute("DELETE FROM treasury_daily_snapshots")


async def write(desk: Desk, day: str, **row: float) -> None:
    """스냅샷의 행 하나를 그대로 적는다."""
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    await desk.db.execute(
        "INSERT INTO treasury_daily_snapshots"
        f" (account_id, snapshot_date, {names}) VALUES (?, ?, {marks})",  # noqa: S608
        (ACCOUNT, day, *row.values()),
    )


@asynccontextmanager
async def next_day(desk: Desk, loss: float = LOSS, day: int = 30) -> Any:
    """그달 ``day`` 일. 실현 손실이 ``loss`` 이고 일일 손실 한도만 켜져 있다."""
    trades: Any = desk.trades
    engine: Any = desk.engine

    class _Tomorrow:
        """벽시계만 그날인 시계."""

        def __init__(self, hand: Any) -> None:
            self._hand = hand

        def now(self, tz: Any) -> Any:
            return datetime(2026, 12, day, 11, 0, tzinfo=KST).astimezone(tz)

        def monotonic(self) -> float:
            return float(self._hand.monotonic())

    async def lost(**_: Any) -> float:
        return -loss

    engine.clear_rules()
    engine.add_account_rule(
        DailyLossLimitRule(
            "daily", {"type": "daily_loss_limit", "max_daily_loss_percent": 0.05}
        )
    )
    trades.get_realized_pnl = lost
    try:
        with clock.use_clock(_Tomorrow(desk.hand)):  # type: ignore[attr-defined]
            yield
    finally:
        del trades.get_realized_pnl


type Saving = Callable[[Desk], Awaitable[dict[str, Any] | None]]


class Outcome(NamedTuple):
    """그날의 행과, 앞의 날의 행마다의 다음 날의 매수."""

    row: dict[str, Any] | None
    verdicts: tuple[Verdict, ...]

    @property
    def letters(self) -> str:
        return "".join(v.letter for v in self.verdicts)


async def saved_before(desk: Desk) -> dict[str, Any] | None:
    """고치기 전의 저장: 자금의 요약을 그대로 적는다."""
    summary: Any = desk.treasury.get_summary()
    row = {k: summary[k] for k in ASSETS[1:]}
    row = {"total_asset": row["ante_eval_amount"] + row["unallocated"], **row}
    await write(desk, DAY, **row, **PROFITS)
    return {**row, **PROFITS}


async def outcome(desk: Desk, saving: Saving = saved) -> Outcome:
    """지금의 자금으로 그날의 행을 적고 다음 날의 매수를 판정한다."""
    await wipe(desk)
    row = await saving(desk)
    return Outcome(row, await _tomorrow(desk, row, LIMIT_BUY))


async def modifies(desk: Desk, row: dict[str, Any] | None) -> tuple[Verdict, ...]:
    """그날의 행이 그것일 때, 앞의 날의 행마다의 다음 날의 매수의 정정."""
    await wipe(desk)
    if row is not None:
        await write(desk, DAY, **row)
    return await _tomorrow(desk, row, MODIFY)


async def _tomorrow(
    desk: Desk, row: dict[str, Any] | None, order: str
) -> tuple[Verdict, ...]:
    verdicts = []
    async with next_day(desk):
        for earlier in EARLIER if row is None else EARLIER[:1]:
            if earlier is not None:
                await write(desk, YESTERDAY, total_asset=earlier)
            verdicts.append(await judge(desk, order))
            await desk.db.execute(
                "DELETE FROM treasury_daily_snapshots WHERE snapshot_date = ?",
                (YESTERDAY,),
            )
    if row is not None:
        verdicts *= len(EARLIER)
    return tuple(verdicts)


def digest(outcomes: list[Outcome]) -> str:
    made = hashlib.sha256()
    for one in outcomes:
        made.update(repr(one).encode())
    return made.hexdigest()[:16]


async def _main() -> None:
    with tempfile.TemporaryDirectory() as path:
        async with opened(Path(path) / "ledger.db") as desk:
            found = []
            for state in STATES:
                await reach(desk, state)
                found.append(await outcome(desk))
    table = {
        "verdicts": lines(o.letters for o in found),
        "totals": lines(
            "-" if o.row is None else f"{o.row['total_asset']:g}" for o in found
        ),
        "digest": digest(found),
    }
    sys.stdout.write(json.dumps(table, indent=1) + "\n")


if __name__ == "__main__":
    asyncio.run(_main())
