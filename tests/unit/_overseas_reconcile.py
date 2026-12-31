"""해외의 계좌를 대사와 폴과 규칙 엔진에 태우는 틀과, 국내의 대사의 글의 표 (#3968).

체결 내역과 보유를 한 장부로 답하는 가짜 증권사다. 해외의 칸은 실제 어댑터의 요청과
해석을 지나고, 국내와 ``mock`` 과 ``test`` 는 그 타입의 어댑터가 장부를 그 꼴로 준다.
추적기, 반영, 폴러, 대사와 그 주기, 규칙 엔진, 알림, DB가 실제다. 고치기 전의 소스에서도
돌아서 새 이름을 쓰지 않는다.

``fixtures/mismatch_texts_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를 두고
``PYTHONPATH=src:. python -m tests.unit._overseas_reconcile <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ante.account.models import TradingMode
from ante.bot.config import BotStatus
from ante.bot.providers.live import LivePortfolioView
from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.core import clock
from ante.core.database import Database
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
)
from ante.rule.engine import RuleEngine
from ante.trade.performance import PerformanceTracker
from ante.trade.reconciler import PositionReconciler
from ante.trade.service import TradeService
from tests.conftest import ManualClock
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit._stop_limit_bench import BOT
from tests.unit._unseen_orders import (
    HOME_PAPER,
    LISTED,
    NOON,
    PAPER,
    PLAIN,
    Raw,
    Till,
    number,
)
from tests.unit._us_account import us_account
from tests.unit.kis_overseas_adapter_kit import BALANCE_PATH, LIVE, master_replies
from tests.unit.kis_overseas_adapter_kit import PAPER as PAPER_HOST
from tests.unit.kis_overseas_orders import ACCT, TODAY, fill_row
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import FILES
from tests.unit.kis_overseas_wire import Reply

BEFORE = Path(__file__).parent.parent / "fixtures" / "mismatch_texts_before.json"
EXCHANGES = {"KO": "NYSE", "BRK.B": "NYSE", "SPY": "AMEX"}
"종목마다의 거래소. 없으면 나스닥이다."
APART = "SPY"
"다른 거래소의 다른 종목. 대사가 그 회에 돌았음을 본다."
OTHER_BOT = "bot-2"
COST = 100.0


class Shop(Till):
    """한 종목마다의 수량과 평단을 증권사의 장부 ``held`` 로 갖는 계좌.

    ``cut`` 은 보유의 목록이 끝까지 오지 않는 거래소다."""

    def __init__(self, db: Database, hand: ManualClock, kind: str) -> None:
        self.held: dict[str, tuple[float, float]] = {}
        self.cut = ""
        self.bots = [BOT]
        super().__init__(db, hand, kind)
        self._wired()

    def _wired(self) -> None:
        """보유의 답과, 대사와 규칙 엔진을 지금의 서비스에 잇는다."""
        broker = self.broker
        if self.kind in LISTED:
            wire = self.orders.wire
            wire.replies.update(master_replies(FILES))
            for host in (LIVE, PAPER_HOST):
                wire.replies[f"{host}{BALANCE_PATH}"] = self._balance
        else:
            broker.get_account_positions = broker.get_positions = self._positions
        self.trades = TradeService(
            self.recorder, self.positions, PerformanceTracker(self.db)
        )
        self.scheduler = self.new_scheduler(trade_service=self.trades)
        live = TradingMode.LIVE
        home = make_account(ACCT, trading_mode=live)
        account = us_account(ACCT, trading_mode=live) if self.kind in LISTED else home
        self.engine = RuleEngine(
            self.bus,
            account_id=ACCT,
            trade_service=self.trades,
            account=account,
            order_tracker=self.tracker,
            runtime_readiness=ready_registry(ACCT, trading_mode=live),
        )

    async def reboot(self) -> None:
        await super().reboot()
        self._wired()

    # ── 증권사 ──

    def _balance(self, params: dict[str, str]) -> Reply:
        code = params["OVRS_EXCG_CD"]
        rows = [
            holding_row(
                symbol.replace(".", "/"),
                ovrs_excg_cd=EXCHANGES.get(symbol, "NASD"),
                ovrs_cblc_qty=f"{quantity:g}",
                pchs_avg_pric=f"{cost:g}",
                now_pric2="100",
                frcr_pchs_amt1=f"{quantity * cost:g}",
                ovrs_stck_evlu_amt=f"{quantity * 100:g}",
                frcr_evlu_pfls_amt="0",
            )
            for symbol, (quantity, cost) in self.held.items()
            if self.kind != PAPER or code == EXCHANGES.get(symbol, "NASD")
        ]
        mark = "F" if code == self.cut else "D"
        return Reply.of({"rt_cd": "0", "output1": rows}, tr_cont=mark)

    async def _positions(self) -> list[Raw]:
        """해외가 아닌 타입의 보유."""
        return [
            {"symbol": symbol, "quantity": quantity, "avg_price": cost}
            for symbol, (quantity, cost) in self.held.items()
            if quantity
        ]

    def trade(self, symbol: str, change: float) -> None:
        """증권사의 장부에서 산 것이나 판 것. 값은 늘 같다."""
        have, cost = self.held.get(symbol, (0.0, COST))
        self.held[symbol] = (have + change, cost)

    async def own(self, symbol: str, quantity: float, bot: str = BOT) -> None:
        """장부와 증권사에 같은 보유를 둔다."""
        await self.positions.force_update(bot, symbol, quantity, COST, account_id=ACCT)
        self.trade(symbol, quantity)

    async def send(self, at: int, symbol: str, side: str, day: str = TODAY) -> str:
        """열 주의 지정가 주문. 그 행은 아직 체결이 0이다."""
        order_id = await self.limit(number(at), day, symbol=symbol, side=side)
        self.show(at, symbol, side, day)
        return order_id

    async def lost(self, at: int, symbol: str, side: str) -> str:
        """증권사는 받았으나 번호를 받지 못한 열 주의 지정가 주문."""
        order_id = f"ord-{at + 101}"
        await self.tracker.record_submission(
            OrderApprovedEvent(
                account_id=ACCT,
                order_id=order_id,
                bot_id=BOT,
                strategy_id="st1",
                symbol=symbol,
                side=side,
                quantity=10.0,
                price=101.0,
                order_type="limit",
                exchange="US",
            )
        )
        await self.tracker.submissions.close(order_id, alive=True, number=None)
        self.show(at, symbol, side)
        return order_id

    def show(self, at: int, symbol: str, side: str, day: str = TODAY) -> None:
        self.orders.rows.append(
            fill_row(
                number(at),
                10,
                0,
                ord_dt=day,
                pdno=symbol.replace(".", "/"),
                ovrs_excg_cd=EXCHANGES.get(symbol, "NASD"),
                sll_buy_dvsn_cd="02" if side == "buy" else "01",
            )
        )

    def fill(self, at: int, symbol: str, quantity: float) -> None:
        """그 번호의 누적 체결이 는다. 보유가 함께 움직인다."""
        [row] = [r for r in self.orders.rows if r["odno"] == number(at)]
        filled = float(row["ft_ccld_qty"]) + quantity
        row.update(
            ft_ccld_qty=f"{filled:g}",
            nccs_qty=f"{float(row['ft_ord_qty']) - filled:g}",
            ft_ccld_amt3=f"{filled * COST:.5f}",
            ft_ccld_unpr3=f"{COST if filled else 0:.8f}",
        )
        buying = row["sll_buy_dvsn_cd"] == "02"
        self.trade(symbol, quantity if buying else -quantity)

    # ── 우리 ──

    async def reconcile(self, **over: Any) -> list[dict[str, Any]]:
        """주기 대사 한 회. 고친 것을 준다."""
        self.broker.token_expires_at = clock.now(None).astimezone().replace(year=2100)
        bots = [
            {"bot_id": bot, "account_id": ACCT, "status": BotStatus.RUNNING}
            for bot in self.bots
        ]
        reconciler = PositionReconciler(self.trades, self.bus, self.tracker)
        manager: Any = SimpleNamespace(list_bots=lambda: bots)
        loop = ReconcileScheduler(
            reconciler, self.broker, manager, self.bus, broker_account_id=ACCT
        )
        return await asyncio.wait_for(loop.run_once(**over), 10)

    async def book(self, symbol: str, bot: str = BOT) -> tuple[float, float]:
        """장부의 수량과 평단."""
        held = await self.positions.get_current(bot, symbol, account_id=ACCT)
        return float(held["quantity"]), float(held["avg_entry_price"])

    def view(self, symbol: str) -> float:
        """전략이 보는 수량."""
        treasury: Any = SimpleNamespace()
        seen = LivePortfolioView(treasury, self.positions, ACCT, self.tracker)
        return float(seen.get_positions(BOT).get(symbol, {}).get("quantity", 0.0))

    async def refused(self, symbol: str, side: str = "sell") -> str:
        """그 종목의 한 주의 주문의 거부의 사유. 통과하면 빈 글이다."""
        engine: Any = self.engine
        seen: list[Any] = []

        async def publish(event: Any) -> None:
            seen.append(event)

        engine._eventbus = SimpleNamespace(publish=publish)
        await engine._on_order_request(
            OrderRequestEvent(
                account_id=ACCT,
                bot_id=BOT,
                strategy_id="st1",
                symbol=symbol,
                side=side,
                quantity=1.0,
                price=COST,
                order_type="limit",
                exchange=engine._account.exchange,
            )
        )
        engine._eventbus = self.bus
        found = [e.reason for e in seen if isinstance(e, OrderRejectedEvent)]
        assert found or any(isinstance(e, OrderValidatedEvent) for e in seen)
        return "".join(found)

    async def traded(self) -> dict[str, float]:
        """주문마다 거래에 적힌 수량의 합."""
        rows = await self.db.fetch_all(
            "SELECT order_id, SUM(quantity) AS sum FROM trades"
            " WHERE order_id LIKE 'ord-%' GROUP BY order_id"
        )
        return {row["order_id"]: row["sum"] for row in rows}

    def texts(self) -> list[list[str]]:
        """그때까지의 알림의 수준과 제목과 글. 지운다."""
        found = [[n.level, n.title, n.message] for n in self.alerts]
        self.alerts.clear()
        return found


@asynccontextmanager
async def shop(path: Path, kind: str) -> AsyncIterator[Shop]:
    hand = ManualClock(NOON)
    db = Database(str(path))
    with clock.use_clock(hand):
        await db.connect()
        try:
            made = Shop(db, hand, kind)
            await made.ready()
            yield made
        finally:
            await db.close()


# ── 국내의 대사의 글 (R3) ──────────────────────────────────────────────────

HOME = (*PLAIN, HOME_PAPER)
OWNED = 25.0
RATIOS = {"두 배": 2.0, "다섯에 하나": 0.2, "열에 하나": 0.1, "그대로": 1.0}
"분할과 병합의 뒤의 수량. ``열에 하나`` 면 소수가 남는다."
COSTS = ("새 평단", "옛 평단", "평단 0")
RENAMED = "이름이 바뀜"
SMALL = "소수의 외부 매수"
OURS = "열린 자기 주문"
SHARED = "봇 둘"
STORIES = [
    *(f"{ratio} / {cost}" for ratio, cost in product(RATIOS, COSTS)),
    RENAMED,
    SMALL,
    OURS,
    f"{OURS}의 소수",
    f"{SHARED} / 두 배",
    f"{SHARED} / 열에 하나",
]
CELLS = [f"{kind} / {story}" for kind, story in product(HOME, STORIES)]
HALF = 0.4
"수량이 반올림하면 앞의 것과 같아 보이는 소수."


async def _happens(desk: Shop, symbol: str, story: str) -> None:
    """이야기대로 증권사의 보유를 바꾼다."""
    if story.startswith(OURS):
        await desk.send(0, symbol, "buy")
        desk.trade(symbol, HALF if story != OURS else 4.0)
    elif story == SMALL:
        desk.trade(symbol, HALF)
    elif story == RENAMED:
        desk.held["MSFT"] = desk.held.pop(symbol)
    else:
        ratio, _, cost = story.removeprefix(f"{SHARED} / ").partition(" / ")
        times = RATIOS[ratio]
        given = {"옛 평단": COST, "평단 0": 0.0}.get(cost, COST / times)
        desk.held[symbol] = (OWNED * times, given)


async def told(folder: Path, cell: str, symbol: str = "AAPL") -> dict[str, Any]:
    """대사 두 회의 보정과 장부와 알림."""
    kind, _, story = cell.partition(" / ")
    async with shop(folder / "cell.db", kind) as desk:
        await desk.own(symbol, OWNED if not story.startswith(SHARED) else 20.0)
        if story.startswith(SHARED):
            desk.bots.append(OTHER_BOT)
            await desk.own(symbol, 5.0, OTHER_BOT)
        await _happens(desk, symbol, story)
        fixed = [
            [c["symbol"], c["old_quantity"], c["new_quantity"], c["reason"]]
            for _ in range(2)
            for c in await desk.reconcile()
        ]
        rows = await desk.db.fetch_all(
            "SELECT bot_id, symbol, quantity, avg_entry_price AS cost FROM positions"
            " ORDER BY bot_id, symbol"
        )
        found = {
            "fixed": fixed,
            "books": [[*row.values()] for row in rows],
            "told": sorted(desk.texts()),
        }
        return json.loads(json.dumps(found))  # type: ignore[no-any-return]


async def table(folder: Path, cells: Iterable[str]) -> dict[str, Any]:
    found = {}
    for at, cell in enumerate(cells):
        room = folder / f"{at}"
        room.mkdir()
        found[cell] = await told(room, cell)
    return found


def _main(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder), CELLS))
    lines = [
        f"{json.dumps(cell, ensure_ascii=False)}: "
        f"{json.dumps(seen, ensure_ascii=False)}"
        for cell, seen in found.items()
    ]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
