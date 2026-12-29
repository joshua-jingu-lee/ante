"""겹친 행이 있는 보유로 도는 잔고의 동기화의 표와 그 실행기 (#3958).

자금과 장부의 캐시가 실제이고 증권사와 저장과 시계만 가짜다. ``raw`` 면 이 PR의 앞
(``4206fe31``)의 셈이다: 받은 행을 그대로 더하고 장부의 종목만 외부에서 뺀다. 그 소스를
실제로 돌린 648칸의 값과 같은 것을 확인했다.
"""

from __future__ import annotations

import asyncio
import itertools
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from ante.account.models import TradingMode
from ante.broker.exceptions import IncompleteListError
from ante.core import clock
from ante.trade.position import PositionHistory
from ante.treasury import treasury as module
from ante.treasury.treasury import Treasury
from tests.conftest import ManualClock

ACCOUNT = "acc"
OWN, OUT, FREED = "005930", "000660", "111110"
"봇의 종목, 외부의 종목, 처음에는 외부로 보였다가 보류가 풀려 장부에 드는 종목."
INTERVAL = 300
CELLS = list(
    itertools.product(
        ("split", "stale", "repeat"),
        (OWN, OUT, FREED),
        (5.0, 2.0, 9.0),
        (1000.0, 1500.0, 700.0),
        (1, 3),
        (False, True),
        (False, True),
    )
)
"""겹친 꼴(두 행의 합이 실제, 낡은 행과 새 행, 같은 행의 되풀이), 겹친 종목, 외부의
수량(처음 5), 시세(처음 1000), 이어진 회, 보류가 풀렸는지, 끊긴 목록인지."""
type Cell = tuple[str, str, float, float, int, bool, bool]
type Row = tuple[str, float, float, float]


@dataclass(frozen=True)
class Seen:
    """겹친 회의 뒤에 보이는 값과, 온전한 목록으로 셈한 총 노출."""

    exposure: float
    total: float
    blocked: str
    actual: float
    outside: float
    own: float
    snapshot: float
    unallocated: float


class _Broker:
    purchasable_probe_symbol = OWN

    def __init__(self) -> None:
        self.held: dict[str, float] = {OWN: 10.0, OUT: 5.0, FREED: 4.0}
        self.price = 1000.0
        self.rows: list[Row] = self.whole()
        self.cut = False

    def whole(self) -> list[Row]:
        return [
            (s, q, 1000.0, 1000.0 if s == OUT else self.price)
            for s, q in self.held.items()
        ]

    async def get_account_balance(self) -> dict[str, float]:
        worth = sum(q * price for _, q, _, price in self.whole())
        return {
            "cash_d2": 1_000_000.0,
            "total_assets": 1_000_000.0 + worth,
            "eval_amount": worth,
            "purchase_amount": sum(self.held.values()) * 1000.0,
        }

    async def get_buyable(self, symbol: str) -> dict[str, float]:
        return {}

    async def get_positions(self) -> list[dict[str, Any]]:
        rows = [
            {
                "symbol": symbol,
                "quantity": quantity,
                "avg_price": average,
                "eval_amount": quantity * price,
                "current_price": price,
            }
            for symbol, quantity, average, price in self.rows
        ]
        if self.cut:
            raise IncompleteListError("cut", query="q", received=rows)
        return rows


class _Bus:
    async def publish(self, event: object) -> None:
        """받고 버린다."""


def _ledger() -> PositionHistory:
    made: Any = PositionHistory(None)  # type: ignore[arg-type]

    async def stored(*, account_id: str) -> list[Any]:
        return [p for held in made._position_cache.values() for p in held.values()]

    made.get_all_positions = stored
    made._update_cache("b1", OWN, 10.0, 1000.0, account_id=ACCOUNT)
    return made  # type: ignore[no-any-return]


def overlapped(kind: str, rows: list[Row], symbol: str) -> list[Row]:
    """그 종목만 겹친 보유의 행."""
    out = []
    for row in rows:
        name, quantity, average, price = row
        if name != symbol:
            out.append(row)
        elif kind == "split":
            out += [(name, quantity - 1, average, price), (name, 1.0, 2000.0, price)]
        elif kind == "stale":
            out += [(name, quantity + 1, average, price), row]
        else:
            out += [row, row]
    return out


async def _seen(cell: Cell, hand: ManualClock) -> Seen:
    kind, symbol, outside, price, rounds, freed, cut = cell
    broker, ledger = _Broker(), _ledger()
    made: Any = Treasury(
        None,  # type: ignore[arg-type]
        _Bus(),  # type: ignore[arg-type]
        account_id=ACCOUNT,
        trading_mode=TradingMode.LIVE,
    )

    async def saved() -> None:
        """저장하지 않는다."""

    made._save_state = saved
    made._sync_interval_seconds = INTERVAL
    await made._do_sync(broker, ledger)
    broker.held[OUT], broker.price, broker.cut = outside, price, cut
    broker.rows = overlapped(kind, broker.whole(), symbol)
    for _ in range(rounds):
        hand.advance(INTERVAL)
        with suppress(Exception):
            await made._do_sync(broker, ledger)
    if freed:
        ledger._update_cache("b1", FREED, 4.0, 1000.0, account_id=ACCOUNT)
    hand.advance(1)
    found, summary = made.get_exposure_inputs(), made.get_summary()
    snapshot = made._snapshot_assets("2026-12-30") or {"ante_eval_amount": -1.0}
    return Seen(
        found.total_exposure,
        found.total_asset,
        found.unavailable,
        price * (14.0 if freed else 10.0),
        summary["external_eval_amount"],
        summary["ante_eval_amount"],
        snapshot["ante_eval_amount"],
        summary["unallocated"],
    )


def _external_before(self: Any) -> float:
    """main(``4206fe31``)의 외부 평가액의 셈을 옮긴 것."""
    if self._outside is None:
        return float(self._external_eval_amount)
    ledger, rows = self._outside
    held = ledger.held_symbols_sync(self._account_id)
    return float(
        self._external_eval_amount
        - sum(value for symbol, value in rows if symbol in held and value > 0)
    )


def seen(cell: Cell, *, raw: bool = False) -> Seen:
    hand = ManualClock(datetime(2026, 12, 30, 1, tzinfo=UTC))
    with clock.use_clock(hand):
        if not raw:
            return asyncio.run(_seen(cell, hand))
        with (
            patch.object(module, "without_repeats", lambda rows: rows),
            patch.object(Treasury, "_external_eval_now", _external_before),
        ):
            return asyncio.run(_seen(cell, hand))
