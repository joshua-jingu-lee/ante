"""받은 행의 대사의 표와 그 실행기 (#3958).

``python -m tests.unit._received_rows_table`` 은 지금의 소스의 표를 낸다. 고치기 전의 두
소스(#3933의 앞과 뒤)의 표는 ``received_rows_before`` 에 글자로 있다. 증권사의 HTTP와
시계만 가짜이고, 봇의 목록은 상태만 적은 대역이다.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import tempfile
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ante.bot.config import BotStatus
from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.broker.fill_scheduler import business_date_kst
from ante.core import clock
from ante.eventbus.events import (
    NotificationEvent,
    PositionMismatchEvent,
    ReconcileEvent,
)
from ante.trade.reconciler import PositionReconciler
from tests.unit._stop_limit_rig import BOT, SYMBOL, Desk, Hands, Placed
from tests.unit._unfinished_rig import (
    ACCOUNT,
    HISTORY,
    HOLDINGS,
    KEY_NOT_TEXT,
    NO_KEYS,
    CutExchange,
    cut_hands,
)

DAY = 24 * 60 * 60.0
HELD, SIZE = 10.0, 5.0
"봇이 가진 수량과 자기 주문 하나의 수량."
NEW, FILLER, WHOLE = "111110", "999990", "whole"

ORDERS = (
    "none",
    "buy",
    "buy_past",
    "sell",
    "sell_past",
    "sell_cancelled",
    "sell_failed",
)
HISTORIES = (
    "whole",
    "cut",
    "cut_failed",
    "failed",
    "never",
    "broken",
    "cut_day",
    "paper",
)
"""대사의 앞에 체결의 폴이 겪은 것.

온전한 폴, 끊긴 목록, 끊긴 뒤 요청의 실패, 요청의 실패만, 폴이 없음, 연속 키가 깨진
응답, 끊긴 뒤 날이 바뀜, 모의투자의 메우기의 보유만 끊김이다."""
BOTS = ("running", "stopped", "two")
CHANGES: dict[str, tuple[str, float]] = {
    "same": (SYMBOL, HELD),
    "+2": (SYMBOL, HELD + 2),
    "+7": (SYMBOL, HELD + 7),
    "-3": (SYMBOL, HELD - 3),
    "-7": (SYMBOL, HELD - 7),
    "zero": (SYMBOL, 0.0),
    "new2": (NEW, 2.0),
    "new7": (NEW, 7.0),
}
"증권사의 수량이 장부와 다른 꼴. 둘은 봇이 가진 적이 없는 종목이다."

REASONS = {
    "외부 청산": "L",
    "외부 일부 매도": "P",
    "외부 매수": "B",
    "미귀속 보유": "u",
    "ante 미반영 체결": "s",
    "자기 매도의 체결을 다 확인하지 못해 보정하지 않음": "r",
    "마지막 체결 내역을 다 반영하지 못해 보정하지 않음": "n",
}
"""사유의 글자. 고치지 않은 외부 거래는 소문자이고, 계좌 단위의 알림은 ``a`` 다.
``n`` 은 마지막 이력으로 쉰 것이고 critical 알림이 없다(#4000)."""


@dataclass
class Bench:
    """장부와 추적과 폴이 실제인 계좌 하나와, 그 대사."""

    desk: Desk
    exchange: CutExchange
    bots: str = "running"
    heard: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        for kind in (NotificationEvent, PositionMismatchEvent, ReconcileEvent):
            self.desk.bus.subscribe(kind, self.heard.append)
        self.reconciler = PositionReconciler(
            trade_service=self.desk.trades,
            eventbus=self.desk.bus,
            order_tracker=self.desk.tracker,
            account_service=self.desk.accounts,
        )

    def _listed(self) -> list[dict[str, Any]]:
        status = BotStatus.STOPPED if self.bots == "stopped" else BotStatus.RUNNING
        made = [{"bot_id": BOT, "account_id": ACCOUNT, "status": status}]
        return made + ([{**made[0], "bot_id": "b2"}] if self.bots == "two" else [])

    def scheduler(self, **over: Any) -> ReconcileScheduler:
        return ReconcileScheduler(
            self.reconciler,
            self.desk.broker,
            SimpleNamespace(list_bots=self._listed),  # type: ignore[arg-type]
            self.desk.bus,
            broker_account_id=ACCOUNT,
            **over,
        )

    async def book(self, symbol: str = SYMBOL) -> tuple[float, float]:
        rows = await self.desk.trades.get_positions(BOT, account_id=ACCOUNT)
        found = [(p.quantity, p.avg_entry_price) for p in rows if p.symbol == symbol]
        return found[0] if found else (0.0, 0.0)

    async def put(self, quantity: float, symbol: str = SYMBOL) -> None:
        """장부를 그 수량으로 맞춘다."""
        if (await self.book(symbol))[0] != quantity:
            await self.desk.trades.correct_position(
                bot_id=BOT,
                symbol=symbol,
                quantity=quantity,
                avg_price=1000.0,
                reason="test",
                account_id=ACCOUNT,
            )

    async def order(
        self,
        side: str,
        status: str = "",
        symbol: str = SYMBOL,
        quantity: float = SIZE,
        kind: str = "limit",
    ) -> str:
        """증권사와 추적에 주문을 둔다. ``status`` 를 주면 그 상태로 끝낸다."""
        odno = f"{len(self.exchange.orders) + 1:010d}"
        day = business_date_kst(clock.now(UTC))
        row = {
            "ord_dt": day,
            "odno": odno,
            "orgn_odno": "",
            "pdno": symbol,
            "sll_buy_dvsn_cd": "01" if side == "sell" else "02",
            "ord_qty": f"{quantity:g}",
            "tot_ccld_qty": "0",
            "tot_ccld_amt": "0",
            "ord_unpr": "1000",
            "stpm_cndt_pric": "0",
            "rjct_qty": "0",
            "cncl_yn": "",
            "cncl_cfrm_qty": "0",
        }
        self.exchange.orders[odno] = Placed(row, quantity)
        await self.desk.tracker.open(
            order_id=odno,
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=odno,
            symbol=symbol,
            side=side,
            order_type=kind,
            ordered_qty=quantity,
            submitted_date=day,
            submitted_at=clock.now(UTC).isoformat(),
            order_price=1000.0,
            exchange="KRX",
        )
        if status:
            await self.desk.tracker.mark_terminal(odno, status)
        return odno

    async def poll(self, *, cut: str = "", failed: bool = False) -> None:
        """폴 한 번. ``cut`` 은 이력의 꼴이고 ``failed`` 는 요청의 실패다."""
        self.exchange.cut = {HISTORY: cut} if cut else {}
        if failed:
            self.exchange.failures = [ConnectionRefusedError("fake")] * 9
        with contextlib.suppress(Exception):
            await self.desk.poller._poll_and_apply()
        self.exchange.failures = []
        await self.desk.publisher.catch_up_once()

    async def reconcile(self, shape: str = WHOLE, **over: Any) -> list[Any]:
        """주기 대사 한 번과, 그것이 낸 이벤트."""
        self.exchange.cut = {} if shape == WHOLE else {HOLDINGS: shape}
        self.heard.clear()
        await self.scheduler().run_once(**over)
        told = [e for e in self.heard if "목록 조회" not in getattr(e, "title", "")]
        self.heard.clear()
        return told


def said(events: list[Any]) -> list[tuple[Any, ...]]:
    """이벤트의 글과 값. 이벤트의 ID와 때는 뺀다."""
    out: list[tuple[Any, ...]] = []
    for event in events:
        if isinstance(event, NotificationEvent):
            out.append((event.level, event.title, event.message, event.category))
        elif isinstance(event, PositionMismatchEvent):
            out.append(
                (event.symbol, event.internal_qty, event.broker_qty, event.reason)
            )
        else:
            fixed = [
                sorted((k, str(v)) for k, v in c.items() if k in ("symbol", "reason"))
                for c in event.corrections
            ]
            out.append((event.discrepancy_count, fixed))
    return out


async def bench(made: Hands, *, paper: bool = False, polled: bool = True) -> Bench:
    """장부에 열 주가 있는 계좌. ``polled`` 면 기동의 온전한 폴을 지난 뒤다."""
    exchange = cut_hands(made, is_paper=paper)
    desk = await made.boot(start=False)
    ready = Bench(desk, exchange)
    await ready.put(HELD)
    if polled:
        await ready.poll()
    return ready


async def world(made: Hands, order: str, history: str) -> Bench:
    """자기 주문과 폴의 이력이 놓인 계좌."""
    ready = await bench(made, paper=history == "paper", polled=history != "never")
    side, _, ended = order.partition("_")
    symbols = {"none": (), "buy": (SYMBOL, NEW)}.get(side, (SYMBOL,))
    if ended == "past":
        for symbol in symbols:
            await ready.order(side, symbol=symbol)
    if history == "cut_day":
        await _orders(ready, side, ended, symbols)
        await ready.poll(cut=NO_KEYS)
        made.clock.advance(DAY)
        return ready
    made.clock.advance(DAY)
    await _orders(ready, side, ended, symbols)
    if history in ("cut", "cut_failed"):
        await ready.poll(cut=NO_KEYS)
    if history in ("failed", "cut_failed"):
        await ready.poll(failed=True)
    if history == "broken":
        await ready.poll(cut=KEY_NOT_TEXT)
    if history == "whole":
        await ready.poll()
    if history == "paper":
        ready.exchange.positions = {SYMBOL: HELD}
        ready.exchange.cut = {HOLDINGS: NO_KEYS}
        with contextlib.suppress(Exception):
            await ready.desk.poller._poll_and_apply()
    return ready


async def _orders(
    ready: Bench, side: str, ended: str, symbols: tuple[str, ...]
) -> None:
    await ready.order("buy", symbol=FILLER)
    if ended != "past":
        for symbol in symbols:
            await ready.order(side, ended, symbol)


async def cell(
    ready: Bench, change: str, bots: str, shape: str, *, hidden: bool = False
) -> tuple[str, list[tuple[Any, ...]]]:
    """대사 한 번의 글자와 이벤트의 글. 장부는 되돌려 둔다."""
    symbol, actual = CHANGES[change]
    held = HELD if symbol == SYMBOL else 0.0
    ready.bots = bots
    ready.exchange.positions = {SYMBOL: HELD, symbol: actual}
    ready.exchange.hidden = {symbol} if hidden else set()
    told = await ready.reconcile(shape)
    after = (await ready.book(symbol))[0]
    letter = _letter(told, held, actual, after)
    await ready.put(held, symbol)
    assert await ready.book(SYMBOL) == (HELD, 1000.0)
    return letter, said(told)


def _letter(told: list[Any], held: float, actual: float, after: float) -> str:
    if not told:
        assert after == held
        return "."
    titles = [e.title for e in told if isinstance(e, NotificationEvent)]
    if titles == ["계좌 단위 포지션 불일치"]:
        assert (len(told), after) == (1, held)
        return "a"
    (mismatch,) = [e for e in told if isinstance(e, PositionMismatchEvent)]
    assert (mismatch.internal_qty, mismatch.broker_qty) == (held, actual)
    letter = REASONS[mismatch.reason]
    fixed = any(isinstance(e, ReconcileEvent) for e in told)
    assert after == (actual if fixed else held)
    titled = {"s": ["포지션 동기화 지연"], "n": []}
    assert titles == titled.get(letter, ["포지션 불일치"])
    assert not (fixed and letter in "usrn")
    return letter if fixed or letter in "usrn" else letter.lower()


async def rows(path: Path, order: str, history: str, shape: str) -> str:
    """한 계좌의 칸: 봇의 상태마다 변화의 차례로."""
    made = Hands(path / f"{order}-{history}.db")
    with clock.use_clock(made.clock):
        try:
            ready = await world(made, order, history)
            return " ".join(
                [
                    "".join([(await cell(ready, c, bots, shape))[0] for c in CHANGES])
                    for bots in BOTS
                ]
            )
        finally:
            for desk in made.opened:
                await desk.shut()


async def _main(shape: str) -> None:
    for order, history in itertools.product(ORDERS, HISTORIES):
        with tempfile.TemporaryDirectory() as path:
            row = await rows(Path(path), order, history, shape)
        print(f'    ("{order}", "{history}"): "{row}",')


if __name__ == "__main__":
    import sys

    asyncio.run(_main(sys.argv[1]))
