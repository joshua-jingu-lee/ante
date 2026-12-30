"""증권사를 거친 체결의 수수료의 속성 테스트 (#3962, V8).

나누는 법, 되풀이와 뒤바뀐 관측, 취소, 재기동의 임의의 열에서 수수료는 체결분마다 한 번,
그 체결분에 적힌 금액에 그 방향의 요율을 곱한 만큼 빠진다.
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ante.core.amounts import slack
from tests.unit._broker_fee_rig import BUY, CASH, FUNDS, KINDS, SELL, Kind, Shop, ledger

OWN = [k for k in KINDS if k.name in ("kis-domestic/live", "kis-overseas/virtual")]
RATE = st.sampled_from(["0", "0.00001", "0.00015", "0.00195", "0.0025206", "0.3"])
LOTS = st.lists(
    st.tuples(st.integers(1, 40), st.integers(1, 10_000)), min_size=1, max_size=6
)
FILL, SILENT, AGAIN = "체결", "발행 전의 체결", "다시"
OLDER, CANCEL, REBOOT = "앞의 것", "취소", "재기동"
STEPS = st.lists(
    st.sampled_from([FILL, FILL, SILENT, AGAIN, OLDER, CANCEL, REBOOT]), max_size=20
)
type Lot = tuple[int, int]


async def _run(
    path: Path,
    kind: Kind,
    side: str,
    rates: tuple[str, str],
    lots: Sequence[Lot],
    steps: Sequence[str],
) -> None:
    unit = Fraction(1, 100) if kind.dollars else Fraction(1)
    prices = [price * unit for _, price in lots]
    total = float(sum(quantity for quantity, _ in lots))
    async with ledger(path) as db:
        shop = await Shop(db, kind, "any", rates).open()
        limit = float(max(prices) if side == BUY else min(prices))
        await shop.place(side, quantity=total, price=limit)
        seen: list[tuple[float, float]] = []
        cumulative, amount, cancelled = 0, Fraction(0), False
        for step in [*steps, *[FILL] * len(lots), REBOOT, AGAIN]:
            if step in (FILL, SILENT) and len(seen) < len(lots):
                quantity, _ = lots[len(seen)]
                amount += quantity * prices[len(seen)]
                cumulative += quantity
                seen.append((float(cumulative), float(amount / cumulative)))
                applied = await shop.fill(*seen[-1], published=step == FILL)
                assert applied == quantity
            elif step in (AGAIN, OLDER) and seen:
                assert await shop.fill(*seen[-1 if step == AGAIN else 0]) == 0.0
            elif step == CANCEL and not cancelled and len(seen) < len(lots):
                await shop.publish()
                await shop.cancel()
                cancelled = True
            elif step == REBOOT:
                await shop.boot()
        rate = float(rates[side == SELL])
        trades = [t for t in await shop.trades() if t["status"] == "filled"]
        fees = [trade["commission"] for trade in trades]
        booked = [trade["quantity"] * trade["price"] for trade in trades]
        funds, width = shop.five(), len(lots) * slack(CASH)
        assert fees == [value * rate for value in booked]
        assert sorted(event.commission for event in shop.events) == sorted(fees)
        assert abs(sum(fees) - float(amount) * rate) <= width
        assert (funds["reserved"], shop.treasury.get_reservations(shop.bot)) == (0, {})
        moved = -funds["spent"] if side == BUY else funds["returned"]
        sign = -1 if side == BUY else 1
        assert abs(moved - (sign * sum(booked) - sum(fees))) <= width
        assert abs(funds["available"] - (FUNDS + moved)) <= width


@pytest.mark.parametrize("kind", OWN, ids=lambda k: k.name)
@settings(max_examples=100)
@given(
    side=st.sampled_from([BUY, SELL]),
    rates=st.tuples(RATE, RATE),
    lots=LOTS,
    steps=STEPS,
)
def test_every_fill_pays_its_own_fee_once(
    kind: Kind, side: str, rates: tuple[str, str], lots: list[Lot], steps: list[str]
) -> None:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "any.db"
        asyncio.run(_run(path, kind, side, rates, lots, steps))
