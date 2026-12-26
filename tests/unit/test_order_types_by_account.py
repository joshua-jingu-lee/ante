"""계좌가 받는 주문 유형과 받지 않는 유형의 거부 (#3853)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from ante.account.models import Account, TradingMode
from ante.core.database import Database
from ante.eventbus.events import OrderApprovedEvent
from tests.unit._order_type_chain import ACCT, BOT, PRICE, SYMBOL, Chain
from tests.unit._readiness_gate_helpers import make_account

LIVE = TradingMode.LIVE
VIRTUAL = TradingMode.VIRTUAL

type Build = Callable[[Account], Awaitable[Chain]]


def account(broker_type: str, mode: TradingMode, **config: Any) -> Account:
    return make_account(
        ACCT, broker_type=broker_type, trading_mode=mode, broker_config=config
    )


@pytest.fixture
async def build(tmp_path: Any) -> AsyncIterator[Build]:
    opened: list[tuple[Database, Chain]] = []

    async def _build(acct: Account) -> Chain:
        db = Database(str(tmp_path / f"chain{len(opened)}.db"))
        await db.connect()
        chain = Chain(db, acct)
        opened.append((db, chain))
        await chain.start()
        return chain

    try:
        yield _build
    finally:
        for db, chain in opened:
            try:
                await chain.stops.stop()
                chain.gateway.stop()
            finally:
                await db.close()


def approved(order_type: str, side: str = "sell") -> OrderApprovedEvent:
    return OrderApprovedEvent(
        order_id="ord-1",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id="st1",
        symbol=SYMBOL,
        side=side,
        quantity=1.0,
        order_type=order_type,
        price=PRICE,
        stop_price=PRICE,
        reserved_amount=0.0,
    )


@pytest.mark.parametrize("registered", [False, True])
async def test_the_virtual_executor_leaves_a_live_stop_limit_alone(
    build: Build, registered: bool
) -> None:
    """실전의 stop_limit은 실행기가 실패로 끝내지 않고 게이트웨이가 한 번 등록한다."""
    chain = await build(account("kis-domestic", LIVE, is_paper=False))
    if registered:
        chain.executor.register_bot(BOT)

    await chain.bus.publish(approved("stop_limit"))

    assert chain.counts() == {"등록": 1, "등록 통보": 1}


TYPES: tuple[Any, ...] = ("market", "limit", "stop", "stop_limit", "LIMIT", None, [])

FILLED = {"검증": 1, "체결": 1}
PLACED = {"검증": 1, "제출": 1}
REGISTERED = {"검증": 1, "등록": 1, "등록 통보": 1}
REFUSED = {"거부": 1, "알림": 1}

ACCOUNTS: dict[str, tuple[Account, list[dict[str, int]]]] = {
    "virtual-kis": (
        account("kis-domestic", VIRTUAL, is_paper=False),
        [FILLED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "virtual-test": (
        account("test", VIRTUAL),
        [FILLED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "virtual-mock": (
        account("mock", VIRTUAL),
        [FILLED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "kis-real": (
        account("kis-domestic", LIVE, is_paper=False),
        [PLACED, PLACED, REFUSED, REGISTERED, REFUSED, REFUSED, REFUSED],
    ),
    "kis-paper": (
        account("kis-domestic", LIVE, is_paper=True),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "kis-no-is-paper": (
        account("kis-domestic", LIVE),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "live-mock": (
        account("mock", LIVE),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "live-test": (
        account("test", LIVE),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "live-undefined": (
        account("nobody", LIVE),
        [REFUSED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
}

CELLS = [
    pytest.param(acct, kind, side, outcome, id=f"{name}-{kind}-{side}")
    for name, (acct, outcomes) in ACCOUNTS.items()
    for kind, outcome in zip(TYPES, outcomes, strict=True)
    for side in ("buy", "sell")
]


@pytest.mark.parametrize(("acct", "kind", "side", "outcome"), CELLS)
async def test_every_type_on_every_account(
    build: Build, acct: Account, kind: Any, side: str, outcome: dict[str, int]
) -> None:
    """받는 유형은 제 길의 끝까지 가고, 받지 않는 유형은 거부 하나와 알림 하나뿐이다.

    거부된 칸에는 예약, 등록, 체결, 제출이 없다. 매수의 예약은 체결과 제출의 칸뿐이다.
    """
    chain = await build(acct)

    await chain.ask(kind, side)

    reserves = side == "buy" and outcome in (FILLED, PLACED)
    assert chain.counts() == {**outcome, **({"예약": 1} if reserves else {})}
