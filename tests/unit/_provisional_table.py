"""대사가 쉬는 동안의 매도의 표 (#3945 X1, X2, X3).

칸은 까닭, 그 주문의 방향과 쉬기의 앞과 뒤의 체결, 외부의 매매, 다른 열린 주문,
반영의 차례의 곱이다. 때마다 전략이 보는 보유와 증권사의 보유를 적고, 매도를 내는 칸은
증권사에서 난 손익과 적힌 실현 손익을 적는다. 봇, 게이트웨이, 추적기, 반영, 폴러, 대사,
국내 어댑터와 DB가 실제이고 증권사의 HTTP와 시계만 가짜다. 고치기 전의 소스에서도 돌아서
새 이름을 쓰지 않는다.

``fixtures/provisional_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를 두고
``PYTHONPATH=src:. python -m tests.unit._provisional_table <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import product
from pathlib import Path
from typing import Any

from ante.bot.providers.live import LivePortfolioView
from ante.core import clock
from ante.core.fill_report import UnfitFill
from tests.unit._stop_limit_rig import ACCOUNT, BOT, KST, SYMBOL, Hands, signal
from tests.unit._unanswered_readers import opened
from tests.unit._unanswered_rig import World, lose
from tests.unit.test_unanswered_books import reconcile

KINDS = ("UNANSWERED", "HELD", "NAMELESS", "UNSEEN", "UNREAD")
OWNED = KINDS[:2]
SIDES = ("buy", "sell")
FILLS = ((0, 0), (4, 0), (10, 0), (4, 6), (0, 4))
"까닭이던 주문(열 주)의 체결. 쉬기의 앞과 뒤다."
BEFORE = (0, 3, -3, 13, -13)
AFTER = (0, 3, -3)
"외부의 매매. 쉬기의 앞과 뒤다."
OTHERS = ("없음", "buy 앞", "sell 앞", "buy 뒤", "sell 뒤", "buy 까닭", "sell 까닭")
"추적하던 네 주의 주문의 방향과 체결의 때. 「까닭」은 앞에 체결됐고 그것도 까닭이다."
SELLS = ("쉰 뒤", "반영한 뒤")
PARTS = ("모두", "다섯 주")
FIRST, SOLD = 1000.0, 950.0
"처음 산 값, 판 값."
DEAR = (1040.0, 1100.0)
"자기 매수의 값과 외부의 매수의 값."
PRICES = (DEAR, *product((900.0, FIRST, 1040.0), (900.0, FIRST)), (900.0, 1100.0))
PRICES += ((FIRST, 1100.0),)
TURNS = ("차례로", "거꾸로")
"쉬기 앞의 일의 차례. 차례로면 외부, 그 주문, 다른 주문이다."
type Cell = tuple[Any, ...]


@dataclass
class Truth:
    """증권사의 장부. 일어난 차례대로 이동평균으로 센다."""

    quantity: float = 30.0
    cost: float = FIRST
    pnl: dict[str, float] = field(default_factory=dict)

    def trade(self, change: float, price: float, whose: str = "") -> None:
        if change < 0:
            earned = (price - self.cost) * -change
            self.pnl[whose] = self.pnl.get(whose, 0.0) + earned
        elif change:
            total = self.quantity * self.cost + change * price
            self.cost = total / (self.quantity + change)
        self.quantity += change


def view(at: World) -> dict[str, Any]:
    """전략이 보는 그 종목의 보유. 없으면 빈 사전이다."""
    desk, given = at.desk, {}
    if "order_tracker" in inspect.signature(LivePortfolioView.__init__).parameters:
        given["order_tracker"] = desk.tracker
    seen = LivePortfolioView(desk.treasury, desk.positions, ACCOUNT, **given)
    return dict(seen.get_positions(BOT).get(SYMBOL, {}))


class Walk:
    """칸 하나를 걷는다."""

    def __init__(self, at: World, prices: tuple[float, float] = DEAR) -> None:
        self.at, self.truth = at, Truth()
        self.own, self.outside = prices
        ledger: Any = at.exchange
        truth = self.truth
        ledger.holdings = lambda: (
            {SYMBOL: (truth.quantity, truth.quantity * truth.cost)}
            if truth.quantity
            else {}
        )
        self.numbers: dict[str, str] = {}
        self.ids: dict[str, str] = {}
        self.sides: dict[str, str] = {}
        at.sent_on = clock.now(KST).strftime("%Y%m%d")

    async def order(self, name: str, side: str, quantity: float, lost: bool) -> None:
        """주문 하나를 내고 그 체결을 감춘다. ``lost`` 면 답을 잃는다."""
        at = self.at
        if lost:
            await lose(at, "limit", side, 0.0)
            self.ids[name] = at.order_id
        else:
            [self.ids[name]] = await at.desk.give(signal("limit", side, quantity))
        self.numbers[name] = list(at.exchange.orders)[-1]
        self.sides[name] = side
        at.exchange.hidden.add(self.numbers[name])

    def fill(self, name: str, quantity: float) -> None:
        """증권사에서 체결된다. 아직 통보되지 않는다."""
        if quantity:
            side = self.sides[name]
            price = self.own if side == "buy" else SOLD
            self.at.exchange.fill(quantity, price, self.numbers[name])
            sign = 1 if side == "buy" else -1
            self.truth.trade(sign * quantity, price, name)

    async def doubt(self, kind: str, *names: str) -> None:
        """그 까닭을 세운다."""
        tracker, day = self.at.desk.tracker, self.at.sent_on
        if kind == "NAMELESS":
            tracker.saw_nameless(ACCOUNT, day, frozenset({SYMBOL}))
        elif kind == "HELD":
            for name in names:
                record = await tracker.get(self.ids[name])
                assert record is not None
                unfit = UnfitFill(self.numbers[name], day, "까닭", False)
                tracker.hold_fill(record, unfit)
        elif kind in ("UNSEEN", "UNREAD"):
            if kind == "UNSEEN":
                tracker._history_seen.clear()
            tracker.asking_history(ACCOUNT, day)

    async def report(self, name: str) -> None:
        """그 주문의 체결이 통보돼 반영된다. 모르던 주문은 먼저 추적에 붙는다."""
        at, number = self.at, self.numbers[name]
        tracker = at.desk.tracker
        if await tracker.get(self.ids[name]) is None:
            await tracker.open(
                order_id=self.ids[name],
                account_id=ACCOUNT,
                bot_id=BOT,
                strategy_id="s1",
                broker_order_id=number,
                symbol=SYMBOL,
                side=self.sides[name],
                order_type="limit",
                ordered_qty=float(at.exchange.orders[number].row["ord_qty"]),
                submitted_date=at.sent_on,
                submitted_at=clock.now(None).isoformat(),
                order_price=FIRST,
            )
        at.exchange.hidden.discard(number)
        await at.poll()

    async def sell(self, quantity: float) -> bool:
        """전략이 그 수량을 시장가로 판다. 증권사가 받았으면 체결되고 반영된다."""
        exchange = self.at.exchange
        exchange.holding, placed = self.truth.quantity, len(exchange.orders)
        for order in exchange.orders.values():
            order.open = False
        await self.at.desk.give(signal("market", "sell", quantity))
        if len(exchange.orders) == placed:
            return False
        exchange.fill(quantity, SOLD)
        self.truth.trade(-quantity, SOLD, "판 것")
        await self.at.poll()
        return True

    async def look(self) -> list[float]:
        """전략이 보는 수량과 평단, 증권사의 수량과 평단, 장부의 수량."""
        desk, truth, seen = self.at.desk, self.truth, view(self.at)
        held = await desk.positions.get_current(BOT, SYMBOL, account_id=ACCOUNT)
        cost = round(seen.get("avg_entry_price", 0.0), 3)
        actual = [truth.quantity, round(truth.cost, 3)]
        return [seen.get("quantity", 0.0), cost, *actual, held["quantity"]]

    async def lost(self) -> list[float]:
        """수수료를 뺀 앞의 적힌 실현 손익과, 반영된 자기 매도가 증권사에서 낸 손익."""
        row = await self.at.desk.db.fetch_one(
            "SELECT TOTAL(pnl) + (SELECT TOTAL(commission) FROM trades"
            " WHERE side = 'sell') AS pnl FROM position_history"
        )
        assert row is not None
        hidden = self.at.exchange.hidden
        mine = sum(
            pnl
            for name, pnl in self.truth.pnl.items()
            if name and self.numbers.get(name) not in hidden
        )
        return [round(float(row["pnl"]), 2), round(mine, 2)]


async def arranged(
    at: World,
    cell: Cell,
    prices: tuple[float, float] = DEAR,
    turn: str = TURNS[0],
) -> Walk:
    """그 칸의 주문과 매매와 까닭을 만들고 대사를 한 번 돌린다."""
    kind, side, (first, later), before, after, other = cell
    walk = Walk(at, prices)
    way, _, when = other.partition(" ")
    if when:
        await walk.order("다른", way, 4.0, False)
    await walk.order("그", side, 10.0, kind == "UNANSWERED")
    early: list[Callable[[], None]] = [
        lambda: walk.truth.trade(before, walk.outside if before > 0 else SOLD),
        lambda: walk.fill("그", first),
    ]
    if when in ("앞", "까닭"):
        early.append(lambda: walk.fill("다른", 4.0))
    for happens in early if turn == TURNS[0] else early[::-1]:
        happens()
    if when == "까닭":
        await walk.doubt("HELD", "다른")
    await walk.doubt(kind, "그")
    await reconcile(at)
    walk.fill("그", later)
    if when == "뒤":
        walk.fill("다른", 4.0)
    walk.truth.trade(after, walk.outside if after > 0 else SOLD)
    return walk


async def walked(at: World, cell: Cell) -> dict[str, Any]:
    """때마다의 보유. 반영의 앞, 하나의 뒤, 모두의 뒤, 까닭이 끝난 대사의 뒤다."""
    *cell, turn = cell
    walk = await arranged(at, tuple(cell))
    names = ["그", "다른"] if "다른" in walk.ids else ["그"]
    names = names[::-1] if turn == "거꾸로" else names
    found: dict[str, Any] = {"쉼": len(at.desk.tracker.rests(ACCOUNT))}
    found["때"] = [await walk.look()]
    for name in names:
        await walk.report(name)
        found["때"].append(await walk.look())
    await ended(walk)
    found["끝"] = await walk.look()
    return found


async def ended(walk: Walk) -> None:
    """까닭이 모두 끝난 뒤의 대사다."""
    tracker = walk.at.desk.tracker
    for name in walk.ids:
        await walk.report(name)
        await tracker.mark_terminal(walk.ids[name], "cancelled")
    tracker.drop_nameless(ACCOUNT, walk.at.sent_on)
    tracker.history_applied(ACCOUNT)
    await reconcile(walk.at)
    found = [r.reason for r in tracker.rests(ACCOUNT)]
    assert not found, found


async def sold(at: World, cell: Cell) -> dict[str, Any]:
    """전략이 보는 것을 팔고, 적힌 손익을 때마다 적는다."""
    *cell, when, part, prices, turn = cell
    walk = await arranged(at, tuple(cell), prices, turn)
    names = [name for name in ("그", "다른") if name in walk.ids]
    if when == "반영한 뒤":
        for name in names:
            await walk.report(name)
    seen = view(at).get("quantity", 0.0)
    asked = seen if part == "모두" else min(5.0, seen)
    took = bool(asked) and await walk.sell(asked)
    found = {"쉼": len(at.desk.tracker.rests(ACCOUNT)), "팔았다": [asked, took]}
    found["손익"] = [await walk.lost()]
    for name in names:
        await walk.report(name)
    found["손익"].append(await walk.lost())
    found["때"] = await walk.look()
    await ended(walk)
    found["끝"] = await walk.look()
    return found


def looks(kinds: tuple[str, ...] = KINDS) -> list[Cell]:
    """보기만 하는 칸."""
    return [
        (*cell, turn)
        for *cell, turn in product(
            kinds, SIDES, FILLS, BEFORE, AFTER, OTHERS, ("차례로", "거꾸로")
        )
        if (turn == "차례로" or cell[5] != "없음")
        and ("까닭" not in cell[5] or cell[0] in OWNED)
    ]


def sales(kinds: tuple[str, ...] = KINDS) -> list[Cell]:
    """매도를 내는 칸."""
    return [
        cell
        for cell in product(
            kinds,
            SIDES,
            FILLS,
            BEFORE,
            (0, 3),
            OTHERS,
            SELLS,
            PARTS,
            PRICES,
            TURNS,
        )
        if "까닭" not in cell[5] or cell[0] in OWNED
    ]


def bought_since(cell: Cell) -> bool:
    """대사가 본 뒤에 산 것이 있는가. 외부와 까닭이던 주문과 다른 주문이다."""
    _, side, (_, later), _, after, other = cell[:6]
    return after > 0 or (side == "buy" and later > 0) or other == "buy 뒤"


def sold_unseen(cell: Cell) -> bool:
    """까닭이 아닌 열린 주문의 매도가 쉬기 앞에 체결되고 뒤에 반영되는가."""
    return cell[0] in OWNED and cell[5] == "sell 앞"


def bought(cell: Cell) -> bool:
    """처음 산 뒤의 매수가 있는가. 자기 주문이든 외부든이다."""
    mine = (cell[1] == "buy" and any(cell[2])) or cell[5].startswith("buy")
    return mine or cell[3] > 0 or cell[4] > 0


LOOKS, SALES = looks()[::19], sales()[::697]
"저장소의 표의 칸. 걸음이 축의 크기와 서로소라 모든 축의 값이 든다."


def key(cell: Cell) -> str:
    return " / ".join(map(str, cell))


async def table(folder: Path, cells: list[Cell], walk: Any) -> dict[str, Any]:
    """그 칸들의 표. 칸마다 시계를 처음부터 센다."""
    found: dict[str, Any] = {}
    for i, cell in enumerate(cells):
        manual = Hands(folder / "clock").clock
        with clock.use_clock(manual):
            async with opened(folder / f"{i}.db", manual) as at:
                await at.desk.hold(20.0)
                found[key(cell)] = await walk(at, cell)
        for left in folder.glob(f"{i}.db*"):
            left.unlink()
    return found


def _main(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder), LOOKS, walked))
        found |= asyncio.run(table(Path(folder), SALES, sold))
    lines = [f"{json.dumps(c)}: {json.dumps(v)}" for c, v in found.items()]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
