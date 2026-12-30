"""총 노출의 입력과 일별 스냅샷의 격자를 태우는 틀 (#3955).

자금, 규칙 엔진, 국내 어댑터, 포지션과 DB가 실제이고 증권사의 HTTP와 시계만 가짜다.
고치기 전의 표는 ``python -m tests.unit._exposure_rig`` 를 고치기 전의 소스에서 돌려
``fixtures/exposure_inputs_before.json`` 으로 떴다. 제품을 고칠 때 따라 고치지 않는다.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ante.core import clock
from ante.eventbus.events import (
    BalanceSyncedEvent,
    Event,
    NotificationEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
)
from ante.rule.global_rules import TotalExposureLimitRule
from tests.unit._kis_wire import adapter, refused
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Desk, Hands, _Answer, ok
from tests.unit._unfinished_rig import HOLDINGS, NO_KEYS, CutExchange

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "exposure_inputs_before.json"
STRATEGY = "s1"
OUTSIDE, OUTSIDE_TOO, OWN_TOO = "222220", "222230", "111110"
INTERVAL = 300

# ── 동기화 한 번의 결과 ──

WHOLE = "whole"
NO_BALANCE, TOTALS_UNSAVED, NO_BUYABLE = "no_balance", "totals_unsaved", "no_buyable"
NO_HOLDINGS, NO_INTERNAL = "no_holdings", "no_internal"
UNSAVED, UNPUBLISHED, UNFINISHED = "unsaved", "unpublished", "unfinished"
OUTCOMES = (
    WHOLE,
    NO_BALANCE,
    TOTALS_UNSAVED,
    NO_BUYABLE,
    NO_HOLDINGS,
    NO_INTERNAL,
    UNSAVED,
    UNPUBLISHED,
    UNFINISHED,
)
PAIRED = frozenset({WHOLE, UNSAVED, UNPUBLISHED, UNFINISHED})
"외부 평가액을 적은 데까지 간 결과."


class FaultyError(Exception):
    """우리 쪽의 저장이나 조회나 발행의 가짜 실패."""


class Ledger(CutExchange):
    """총 자산을 따로 줄 수 있고, 고른 조회 하나를 거부하는 증권사."""

    def __init__(self) -> None:
        super().__init__()
        self.total: float | None = None
        self.refuse = ""
        self.balances = 0
        self.held_rows: list[tuple[str, float]] | None = None

    def _rows(self, name: str) -> list[dict[str, Any]]:
        if name != HOLDINGS or self.held_rows is None:
            return super()._rows(name)
        kept, rows = self.positions, []
        for symbol, quantity in self.held_rows:
            self.positions = {symbol: quantity}
            rows += super()._rows(name)
        self.positions = kept
        return rows

    def _totals(self) -> dict[str, str]:
        value = sum(q * self.prices.get(s, 1000.0) for s, q in self.positions.items())
        bought = sum(q * 1000.0 for q in self.positions.values())
        total = 10_000_000 + value if self.total is None else self.total
        return {
            "dnca_tot_amt": "10000000",
            "tot_evlu_amt": f"{total:g}",
            "evlu_amt_smtl_amt": f"{value:g}",
            "pchs_amt_smtl_amt": f"{bought:g}",
        }

    def get(self, url: str, headers: Any, params: Any = None) -> Any:
        step = {"inquire-psbl-order": NO_BUYABLE}.get(url.rsplit("/", 1)[-1], "")
        if url.endswith("inquire-balance"):
            self.balances += 1
            first = self.balances == 1 or self.refuse == NO_BALANCE
            step = NO_BALANCE if first else NO_HOLDINGS
        if step and step == self.refuse:
            return _Answer(self, refused("APBK0919"))
        if url.endswith("inquire-psbl-order"):
            return _Answer(self, ok(ord_psbl_cash="1", nrcvb_buy_amt="1"))
        return super().get(url, headers, params)


@contextmanager
def faults(
    desk: Desk,
    outcome: str,
    midway: Callable[[], Awaitable[None]] | None = None,
) -> Iterator[None]:
    """블록 안의 동기화가 그 결과로 끝난다. ``midway`` 는 보유를 묻기 직전에 돈다."""
    treasury: Any = desk.treasury
    exchange: Any = desk.exchange
    broker: Any = desk.broker
    exchange.balances, exchange.refuse = 0, outcome
    exchange.cut = {HOLDINGS: NO_KEYS} if outcome == UNFINISHED else {}
    saves = 0
    failing = {TOTALS_UNSAVED: 1, UNSAVED: 2}.get(outcome, 0)
    save, positions = treasury._save_state, broker.get_positions
    publish, internal = treasury._eventbus.publish, desk.positions.get_all_positions

    async def saving() -> None:
        nonlocal saves
        saves += 1
        if saves == failing:
            raise FaultyError(outcome)
        await save()

    async def asking() -> Any:
        if midway is not None:
            await midway()
        return await positions()

    async def publishing(event: Event) -> None:
        if outcome == UNPUBLISHED and isinstance(event, BalanceSyncedEvent):
            raise FaultyError(outcome)
        await publish(event)

    async def reading(**given: Any) -> Any:
        if outcome == NO_INTERNAL:
            raise FaultyError(outcome)
        return await internal(**given)

    treasury._save_state, broker.get_positions = saving, asking
    treasury._eventbus.publish = publishing
    desk.positions.get_all_positions = reading  # type: ignore[method-assign]
    try:
        yield
    finally:
        del treasury._save_state, broker.get_positions
        del treasury._eventbus.publish, desk.positions.get_all_positions
        exchange.refuse, exchange.cut = "", {}


async def sync(
    desk: Desk,
    outcome: str,
    midway: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """실전의 동기화 한 번을 그 결과로 끝낸다."""
    failed = False
    with faults(desk, outcome, midway):
        try:
            await desk.treasury._do_sync(desk.broker, desk.positions)
        except Exception:
            failed = True
    assert failed is (outcome != WHOLE), outcome


# ── 계좌의 모습 ──


class World(NamedTuple):
    """마지막 온전한 동기화 뒤에 바뀐 모습."""

    outside: str = "same"
    price: float = 1000.0
    quantity: float = 10.0
    total: float = 10_000_000.0


OUTSIDES = {"none": (0, 0), "same": (4, 4), "sold": (4, 0), "bought": (0, 4)}
"외부 보유의 수량의 앞과 뒤."
WORLDS = tuple(
    World(*axes)
    for axes in itertools.product(
        OUTSIDES,
        (800.0, 1000.0, 1600.0),
        (10.0, 14.0, 5.0),
        (0.0, 5_000_000.0, 20_000_000.0),
    )
)
SOME = tuple(
    World(outside, price, quantity, total)
    for (outside, total), (price, quantity) in zip(
        itertools.product(OUTSIDES, (0.0, 5_000_000.0, 20_000_000.0)),
        itertools.cycle(
            [
                (1600.0, 10.0),
                (1000.0, 14.0),
                (800.0, 10.0),
                (1600.0, 5.0),
                (1000.0, 10.0),
            ]
        ),
        strict=False,
    )
)
FEW = tuple(
    World(outside, 1600.0, quantity, total)
    for outside, quantity, total in (
        ("same", 5.0, 20_000_000.0),
        ("sold", 10.0, 20_000_000.0),
        ("bought", 5.0, 5_000_000.0),
        ("bought", 10.0, 0.0),
    )
)

type Cell = tuple[tuple[str, ...], World]
SEQUENCES: tuple[Cell, ...] = tuple(
    (tuple(sequence), world)
    for length, worlds in ((1, WORLDS), (2, SOME), (3, FEW))
    for sequence in itertools.product(OUTCOMES, repeat=length)
    for world in worlds
)

MIDWAY = -1
TIMES = (MIDWAY, 0, INTERVAL, 2 * INTERVAL, 2 * INTERVAL + 1, 5 * INTERVAL)
"마지막 동기화의 도는 중과, 그 시작에서 지난 초."

LIMIT_BUY, MARKET_BUY, SELL, MODIFY = "limit", "market", "sell", "modify"
ORDERS = (LIMIT_BUY, MARKET_BUY, SELL, MODIFY)
BY_ACCOUNT, BY_STRATEGY, OFF = "account", "strategy", "off"
SCOPES = (BY_ACCOUNT, BY_STRATEGY, OFF)

LIMITS = {"max_exposure_percent": 0.0015, "max_exposure_amount": 15_000.0}


def use_rule(engine: Any, scope: str, **limits: float) -> None:
    """총 노출의 룰 하나만 그 자리에 둔다."""
    engine.clear_rules()
    rule = TotalExposureLimitRule(
        "exposure",
        {
            "type": "total_exposure_limit",
            "enabled": scope != OFF,
            **(limits or LIMITS),
        },
    )
    if scope == BY_STRATEGY:
        engine.add_strategy_rule(STRATEGY, rule)
    else:
        engine.add_account_rule(rule)


@dataclass(frozen=True)
class Verdict:
    """주문 하나의 판정: 통과인가, 거부의 사유, 나간 알림."""

    passed: bool
    reason: str = ""
    notices: tuple[str, ...] = ()

    @property
    def letter(self) -> str:
        return "o" if self.passed else "x"


async def judge(desk: Desk, order: str = LIMIT_BUY, quantity: float = 1.0) -> Verdict:
    """실제 규칙 엔진의 처리기에 주문 하나를 넣고 나온 것을 모은다."""
    engine: Any = desk.engine
    seen: list[Event] = []

    class _Bus:
        async def publish(self, event: Event) -> None:
            seen.append(event)

    given: dict[str, Any] = {
        "account_id": ACCOUNT,
        "bot_id": BOT,
        "strategy_id": STRATEGY,
        "symbol": SYMBOL,
        "side": "sell" if order == SELL else "buy",
        "quantity": quantity,
        "price": None if order == MARKET_BUY else 1000.0,
    }
    bus, engine._eventbus = engine._eventbus, _Bus()
    try:
        if order == MODIFY:
            await engine._on_order_modify(OrderModifyEvent(order_id="1", **given))
        else:
            kind = "market" if order == MARKET_BUY else "limit"
            await engine._on_order_request(OrderRequestEvent(order_type=kind, **given))
    finally:
        engine._eventbus = bus
    refusals = [
        e.reason
        for e in seen
        if isinstance(e, OrderRejectedEvent | OrderModifyRejectedEvent)
    ]
    notices = tuple(
        f"{e.level}|{e.title}|{e.message}"
        for e in seen
        if isinstance(e, NotificationEvent)
    )
    assert len(refusals) <= 1
    return Verdict(not refusals, "".join(refusals), notices)


_NOISY = ("ante.treasury.treasury", "ante.rule.engine", "ante.broker.kis")
"칸마다 경고를 남기는 로거. 격자가 도는 동안 오류만 남긴다."


@asynccontextmanager
async def opened(
    path: Path, hand: Any = None, *, fees: bool = False
) -> AsyncIterator[Desk]:
    """실전투자 계좌와 봇 하나. 끝에 봇과 DB를 닫는다.

    견주는 표들이 수수료를 적기 전의 코드로 뜬 것이라 ``fees`` 를 끈다(#3962).
    여기서 재는 것은 잔고의 기한이라, 체결 내역은 ``hold`` 의 폴로 읽은 것이 이어진다.
    """
    hands = Hands(path)
    hands.fees = fees
    if hand is not None:
        hands.clock = hand
    exchange = Ledger()
    hands.exchange = exchange
    hands.broker = adapter(exchange)  # type: ignore[arg-type]
    levels = {logging.getLogger(name): 0 for name in _NOISY}
    for logger in levels:
        levels[logger] = logger.level
        logger.setLevel(logging.ERROR)
    with clock.use_clock(hands.clock):
        try:
            desk = await hands.boot()
            desk.poller._read_interval = 10**9
            await desk.hold()
            exchange.holding = None
            desk.hand = hands.clock  # type: ignore[attr-defined]
            desk.hands = hands  # type: ignore[attr-defined]
            desk.treasury._sync_interval_seconds = INTERVAL
            yield desk
        finally:
            for logger, level in levels.items():
                logger.setLevel(level)
            for made in hands.opened:
                if made.db._writer is not None:
                    await made.shut()


async def show(
    desk: Desk, outside: float, price: float, quantity: float, total: float
) -> None:
    """증권사와 우리 포지션을 그 모습으로 바꾼다. 동기화는 하지 않는다."""
    exchange: Any = desk.exchange
    exchange.positions = {SYMBOL: quantity, OUTSIDE: float(outside)}
    exchange.prices = {SYMBOL: price}
    exchange.total = total
    await desk.db.execute(
        "UPDATE positions SET quantity = ? WHERE symbol = ?", (quantity, SYMBOL)
    )


type Judge = Callable[[], Awaitable[None]]


async def through(desk: Desk, cell: Cell, at: Callable[[int], Awaitable[None]]) -> None:
    """온전한 동기화 뒤에 모습을 바꾸고 결과의 열을 지나며, 때마다 ``at`` 을 부른다."""
    sequence, world = cell
    hand: Any = desk.hand  # type: ignore[attr-defined]
    before, after = OUTSIDES[world.outside]
    await show(desk, before, 1000.0, 10.0, 10_000_000.0)
    await sync(desk, WHOLE)
    await show(desk, after, world.price, world.quantity, world.total)
    for number, outcome in enumerate(sequence, 1):
        hand.advance(INTERVAL)
        last = number == len(sequence)
        await sync(desk, outcome, (lambda: at(MIDWAY)) if last else None)
    passed = 0
    for time in TIMES[1:]:
        hand.advance(time - passed)
        passed = time
        await at(time)


class Row(NamedTuple):
    """칸 하나의 글자들과 사유와 알림."""

    letters: str
    verdicts: dict[Any, Verdict]


def digest(rows: Iterable[Row]) -> str:
    """사유와 알림까지의 지문."""
    made = hashlib.sha256()
    for row in rows:
        for key, verdict in row.verdicts.items():
            made.update(repr((key, verdict)).encode())
    return made.hexdigest()[:16]


async def sequence_row(desk: Desk, cell: Cell, judging: Any = judge) -> Row:
    """그 칸의 때마다의 지정가 매수. 도는 중에 닿지 않으면 ``-`` 다."""
    verdicts: dict[Any, Verdict] = {}

    async def at(time: int) -> None:
        verdicts[time] = await judging(desk)

    await through(desk, cell, at)
    letters = "".join(verdicts[t].letter if t in verdicts else "-" for t in TIMES)
    return Row(letters, verdicts)


ORDER_CELLS: tuple[Cell, ...] = tuple(
    (sequence, world)
    for sequence in ((WHOLE,), (NO_HOLDINGS,), (UNFINISHED,), (WHOLE, NO_BALANCE))
    for world in SOME
)


async def order_row(desk: Desk, cell: Cell, judging: Any = judge) -> Row:
    """그 칸의 때와 룰의 자리와 주문의 곱."""
    verdicts: dict[Any, Verdict] = {}

    async def at(time: int) -> None:
        for scope, order in itertools.product(SCOPES, ORDERS):
            use_rule(desk.engine, scope)
            verdicts[time, scope, order] = await judging(desk, order)

    await through(desk, cell, at)
    keys = itertools.product(TIMES, SCOPES, ORDERS)
    letters = "".join(verdicts[k].letter if k in verdicts else "-" for k in keys)
    return Row(letters, verdicts)


def lines(cells: Iterable[str]) -> list[str]:
    """글자들을 한 줄에 열둘씩 적는다."""
    row = iter(cells)
    return list(iter(lambda: " ".join(itertools.islice(row, 12)), ""))


def written(table: Path, name: str) -> list[str]:
    """고치기 전의 표의 그 칸들. ``STATES`` 나 ``SEQUENCES`` 의 차례다."""
    return " ".join(json.loads(table.read_text(encoding="utf-8"))[name]).split()


def fingerprint(table: Path, name: str) -> str:
    """고치기 전의 표의 지문(사유와 알림까지)."""
    return str(json.loads(table.read_text(encoding="utf-8"))[name])


async def judge_before(
    desk: Desk, order: str = LIMIT_BUY, quantity: float = 1.0
) -> Verdict:
    """고치기 전의 판정: 총 노출과 총 자산을 자금의 요약에서 그대로 읽는다."""
    treasury: Any = desk.treasury
    summary = treasury.get_summary()
    treasury.get_exposure_inputs = lambda: (
        summary["ante_eval_amount"],
        summary["total_evaluation"],
        "",
    )
    try:
        return await judge(desk, order, quantity)
    finally:
        del treasury.get_exposure_inputs


async def _tables(path: Path) -> dict[str, Any]:
    async with opened(path / "ledger.db") as desk:
        use_rule(desk.engine, BY_ACCOUNT)
        sequences = [await sequence_row(desk, cell) for cell in SEQUENCES]
        orders = [await order_row(desk, cell) for cell in ORDER_CELLS]
    return {
        "sequences": lines(r.letters for r in sequences),
        "sequences_digest": digest(sequences),
        "orders": lines(r.letters for r in orders),
        "orders_digest": digest(orders),
    }


async def _main() -> None:
    with tempfile.TemporaryDirectory() as path:
        table = await _tables(Path(path))
    sys.stdout.write(json.dumps(table, indent=1) + "\n")


if __name__ == "__main__":
    asyncio.run(_main())
