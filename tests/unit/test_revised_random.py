"""정정과 체결과 폴과 재기동의 무작위 차례에서 체결이 빠지거나 겹치지 않는다 (#3946).

차례는 씨앗으로 정해진다. ``ANTE_REVISED_CELLS`` 로 칸의 수를, ``ANTE_REVISED_SEED`` 로
첫 씨앗을 바꾼다. 칸마다 체결가가 달라 평균 체결가와, 적힌 금액의 합과 봇의 예산도
증권사의 금액과 견준다(#3989).
"""

from __future__ import annotations

import os
import random
from contextlib import suppress
from pathlib import Path

from ante.broker.exceptions import CircuitOpenError
from ante.core import clock
from ante.eventbus.events import OrderFilledEvent
from tests.unit._budget_overlap_rig import BUY_RATE, SELL_RATE
from tests.unit._revised_rig import PRICE, Applied, Revised, lost, revised
from tests.unit._stop_limit_rig import NO, SYMBOL, Hands, within
from tests.unit.test_kis_order_outcome_unknown import _status

CELLS = int(os.environ.get("ANTE_REVISED_CELLS", "60"))
SEED = int(os.environ.get("ANTE_REVISED_SEED", "1"))
OURS = ("fill", "fill", "poll", "poll", "mod", "lost+", "lost-", "ref", "cancel")
REST = ("boot", "askfail")
APP = ("app", "apppart")


class _Cell:
    """씨앗 하나의 주문과, 증권사가 아는 참값."""

    def __init__(self, at: Revised, hands: Hands, seed: int) -> None:
        self.at, self.hands = at, hands
        self.rng = random.Random(seed)
        self.side = self.rng.choice(["buy", "sell"])
        self.before = 0
        self.wrong: list[str] = []
        self.unasked = False

    def rows(self) -> list[tuple[str, float, float]]:
        orders = list(self.at.exchange.orders.items())[self.before :]
        return [
            (n, float(o.row["tot_ccld_qty"]), float(o.row["tot_ccld_amt"]))
            for n, o in orders
        ]

    def alive(self) -> list[str]:
        orders = self.at.exchange.orders
        return [n for n, *_ in self.rows() if orders[n].open]

    async def act(self, name: str) -> None:
        at, exchange, rng = self.at, self.at.exchange, self.rng
        alive = self.alive()
        if name == "poll":
            with suppress(CircuitOpenError):
                await at.poll()
        elif name == "cancel":
            await at.cancel()
        elif name == "askfail":
            exchange.asks = [_status(500, "")]
            self.unasked = True
        elif name == "boot":
            at.desk = await self.hands.reboot(start=True)
            at.watch()
        elif name in ("mod", "lost+", "lost-", "ref"):
            answers = {"lost+": [Applied(lost)], "lost-": [lost], "ref": [NO]}
            exchange.revisions = answers.get(name, [])
            await at.modify(PRICE)
            exchange.revisions = []
        elif alive:
            number = rng.choice(alive)
            order = exchange.orders[number]
            if name == "fill":
                price = rng.choice([990.0, 995.0, 1000.0])
                exchange.fill(min(order.left, rng.randint(1, 4)), price, number)
            elif name == "app":
                exchange.revise(number)
            elif order.left > 1:
                exchange.revise(number, part=1.0)

    async def check(self, name: str) -> None:
        record = await self.at.record()
        filled = sum(q for _, q, _ in self.rows())
        if record.recorded_filled_qty > filled or record.recorded_filled_qty > 10:
            self.wrong.append(f"{name}: 많이 셌다")
        held = self.at.desk.tracker.current(record)
        if record.status in ("open", "partially_filled") and (
            held.broker_order_id,
            held.number_unknown,
        ) != (record.broker_order_id, record.number_unknown):
            self.wrong.append(f"{name}: 메모리와 행이 다르다")

    async def run(self, *, app: bool) -> list[str]:
        at, rng = self.at, self.rng
        if self.side == "sell":
            await at.desk.hold()
            at.events.clear()
        self.before = len(at.exchange.orders)
        await at.submit(self.side)
        choices = [*OURS, *REST, *(APP if app else ())]
        for _ in range(rng.randint(3, 9)):
            name = rng.choice(choices)
            await self.act(name)
            self.hands.clock.advance(rng.choice([1, 11, 61]))
            await self.check(name)
        await self.settle(app=app)
        return self.wrong

    async def booked(self) -> dict[str, float]:
        """거래와 이벤트와 예산에 적힌 그 주문의 금액."""
        row = await self.at.desk.db.fetch_one(
            "SELECT COALESCE(SUM(quantity * price), 0) AS amount FROM trades"
            " WHERE order_id = ? AND status = 'filled'",
            (self.at.order_id,),
        )
        budget = self.at.desk.treasury.get_budget("bot-a")
        assert row is not None and budget is not None
        events = self.at.of(OrderFilledEvent)
        return {
            "거래의 금액": float(row["amount"]),
            "이벤트의 금액": sum(e.quantity * e.price for e in events),
            "예산": budget.spent if self.side == "buy" else budget.returned,
        }

    async def settle(self, *, app: bool) -> None:
        """폴이 다 따라잡은 뒤의 누적과 평균과, 정지 뒤의 남은 주문."""
        at = self.at
        at.exchange.asks = []
        self.hands.clock.advance(61)
        for _ in range(3):
            await at.poll()
        record = await at.record()
        quantity = sum(q for _, q, _ in self.rows())
        amount = sum(a for *_, a in self.rows())
        counts = (record.recorded_filled_qty, at.filled, await at.traded())
        if counts != (quantity,) * 3:
            self.wrong.append(f"끝의 누적 {counts}, 증권사 {quantity}")
        if quantity and abs(record.avg_fill_price - amount / quantity) > 1e-6:
            self.wrong.append(f"평균 {record.avg_fill_price}, {amount / quantity}")
        settled = amount * (1 + BUY_RATE if self.side == "buy" else 1 - SELL_RATE)
        for name, booked in (await self.booked()).items():
            due = settled if name == "예산" else amount
            if abs(booked - due) > 1e-6:
                self.wrong.append(f"{name} {booked}, 증권사 {due}")
        held = await at.desk.positions.get_current("bot-a", SYMBOL, account_id="acc")
        start = 0.0 if self.side == "buy" else 10.0
        if abs(held["quantity"] - start) != quantity:
            self.wrong.append(f"포지션 {held['quantity']}")
        await at.desk.stop()
        if not app:
            status = (await at.record()).status
            # 물음이 실패한 채 보낸 취소는 되었어도 열린 채다(받아들이는 칸)
            ended = status in ("cancelled", "filled") or self.unasked
            if self.alive() or not ended:
                self.wrong.append(f"정지 뒤 {status}, 산 것 {len(self.alive())}")


async def _run(path: Path, seed: int, *, app: bool) -> list[str]:
    hands = Hands(path)
    with clock.use_clock(hands.clock):
        try:
            return await _Cell(await revised(hands), hands, seed).run(app=app)
        finally:
            for desk in reversed(hands.opened):
                if desk.db._writer is not None:
                    await within(desk.shut())


async def test_random_sequences_lose_and_repeat_nothing(tmp_path: Path) -> None:
    wrong: dict[tuple[int, bool], list[str]] = {}
    for app in (False, True):
        for seed in range(SEED, SEED + CELLS):
            path = tmp_path / f"{seed}-{app}.db"
            if found := await _run(path, seed, app=app):
                wrong[seed, app] = found
            path.unlink(missing_ok=True)
    assert wrong == {}
