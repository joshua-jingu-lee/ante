"""이력의 주소만 고장 난 계좌에서 규칙을 켠 봇의 매수와 매도와 취소가 나가는지 (#4000).

칸은 ``_excuse_table.py`` 의 것이고, 칸마다 규칙의 열 여섯에서 매수 둘과 매도 하나를,
끝에 그 주문의 취소를 전략의 스텝으로 낸다. 한도는 넉넉해서 규칙이 스스로 거부하는
것은 없다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/excuse_orders_before.json`` 의 두 열은 ``_fill_verdicts.py`` 와 같은 두
커밋이다. 같은 방법으로 이 파일과 ``_excuse_table.py``, ``_unfit_rig.py`` 를 덮고 뜬다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from pathlib import Path
from typing import Any, NamedTuple

from ante.broker.fill_scheduler import business_date_kst
from ante.core import clock
from ante.rule.base import Rule
from ante.rule.global_rules import DailyLossLimitRule, TotalExposureLimitRule
from ante.rule.strategy_rules import (
    PositionSizeRule,
    TradeFrequencyRule,
    UnrealizedLossLimitRule,
)
from tests.unit._excuse_table import CELLS, broken_down, fresh_hands
from tests.unit._revised_rig import Revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LIMIT,
    SYMBOL,
    Desk,
    Hands,
    _Answer,
    ok,
    signal,
    within,
)
from tests.unit.test_kis_order_outcome_unknown import _status

ALLOCATED = 1_000_000.0
BUYING, SELLING = 0.00015, 0.00245
ROUNDING = 10.0
"실전의 체결이 적지 않는 수수료(#2802)까지의 차이."
ELSEWHERE, ORDERED = "000200", "000660"
"아무 주문도 없던 종목과, 이 칸의 주문의 종목."
OPEN_LIMITS: dict[str, tuple[type[Rule] | None, dict[str, float]]] = {
    "없음": (None, {}),
    "포지션 크기": (PositionSizeRule, {"max_position_percent": 1.0}),
    "총 노출": (TotalExposureLimitRule, {"max_exposure_percent": 1.0}),
    "일일 손실": (DailyLossLimitRule, {"max_daily_loss_percent": 1.0}),
    "미실현 손실": (UnrealizedLossLimitRule, {"max_unrealized_loss_percent": 1.0}),
    "거래 빈도": (TradeFrequencyRule, {"max_trades_per_hour": 1000.0}),
}
ORDERS = ((ELSEWHERE, "buy"), (ORDERED, "buy"), (SYMBOL, "sell"))


class Sent(NamedTuple):
    """칸 하나의 답: 나간 요청의 0과 1, 그때의 까닭의 주문, 가용에서 사실을 뺀 값."""

    letters: str
    doubts: list[tuple[str, str] | None]
    excess: float
    today: bool
    "취소할 주문이 오늘 낸 것인지."


def _use(desk: Desk, name: str) -> None:
    kind, given = OPEN_LIMITS[name]
    desk.engine.clear_rules()
    if kind in (PositionSizeRule, UnrealizedLossLimitRule):
        desk.engine.add_strategy_rule("s1", kind("r", given))
    elif kind is not None:
        desk.engine.add_account_rule(kind("r", given))


async def _synced(at: Revised) -> None:
    """이력이 고장 나기 앞에 잔고를 한 번 온전히 맞춘다."""
    exchange = at.exchange
    get = exchange.get

    def balanced(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if url.endswith("inquire-psbl-order"):
            return _Answer(exchange, ok(ord_psbl_cash="1", nrcvb_buy_amt="1"))
        if url.endswith("inquire-price"):
            return _Answer(exchange, ok(stck_prpr="1000"))
        if not url.endswith("inquire-balance"):
            return get(url, headers, params)
        rows = [
            {
                "pdno": symbol,
                "hldg_qty": "10",
                "pchs_avg_pric": "1000",
                "prpr": "1000",
                "evlu_amt": "10000",
            }
            for symbol in (SYMBOL, ORDERED)
        ]
        totals = {
            "dnca_tot_amt": "10000000",
            "tot_evlu_amt": "10020000",
            "evlu_amt_smtl_amt": "20000",
            "pchs_amt_smtl_amt": "20000",
        }
        body = {"rt_cd": "0", "output1": rows, "output2": [totals]}
        return _Answer(exchange, _status(200, json.dumps(body)))

    exchange.get = balanced  # type: ignore[method-assign]
    at.desk.treasury._sync_interval_seconds = 10**9
    await within(at.desk.treasury._do_sync(at.desk.broker, at.desk.positions))


def _watched(at: Revised) -> dict[str, list[float]]:
    """증권사의 체결의 사실: 주문번호마다의 금액. 행을 바꿔도 남는다."""
    paid: dict[str, list[float]] = {}
    exchange = at.exchange
    fill = exchange.fill

    def filling(quantity: float, price: float = LIMIT, odno: str = "") -> None:
        number = odno or list(exchange.orders)[-1]
        paid.setdefault(number, []).append(quantity * price)
        fill(quantity, price, odno)

    exchange.fill = filling  # type: ignore[method-assign]
    return paid


def _free(at: Revised, paid: dict[str, list[float]]) -> float:
    """사실에서 셈한 가용: 산 돈과 오늘 살아 있는 매수가 쓸 돈을 뺀다."""
    free, today = ALLOCATED, business_date_kst(clock.now(UTC))
    for number, order in at.exchange.orders.items():
        amount = sum(paid.get(number, []))
        if order.row["sll_buy_dvsn_cd"] == "01":
            free += amount * (1 - SELLING)
            continue
        free -= amount * (1 + BUYING)
        if order.open and order.row["ord_dt"] == today:
            price = float(order.row["ord_unpr"] or 0) or LIMIT
            free -= order.left * price * (1 + BUYING)
    return free


async def _asked(at: Revised, hands: Hands, cell: str) -> Sent:
    paid = _watched(at)
    await broken_down(at, hands, cell, _synced)
    desk, exchange = at.desk, at.exchange
    excess = desk.available() - _free(at, paid)
    tracker: Any = desk.tracker
    doubts = getattr(tracker, "doubts", lambda _: [])(ACCOUNT)
    letters = ""
    for name in OPEN_LIMITS:
        _use(desk, name)
        for symbol, side in ORDERS:
            placed = len(exchange.placed)
            made = signal("limit", side=side, quantity=1.0)
            await desk.give(replace(made, symbol=symbol))
            letters += str(len(exchange.placed) - placed)
    day = (await at.record()).submitted_date
    cancels = len(exchange.cancel_bodies)
    await at.cancel()
    letters += str(len(exchange.cancel_bodies) - cancels)
    orders = [
        None if d.record is None else (d.record.bot_id, d.record.symbol) for d in doubts
    ]
    return Sent(letters, orders, excess, day == business_date_kst(clock.now(UTC)))


def cells(day: str) -> list[str]:
    return [cell for cell in CELLS if cell.endswith(day)]


async def sent_table(folder: Path, day: str, hands: Hands) -> dict[str, Sent]:
    """그 날의 칸 모두."""
    root = logging.getLogger("ante")
    level = root.level
    root.setLevel(logging.CRITICAL)
    found = {}
    try:
        for i, cell in enumerate(cells(day)):
            async with fresh_hands(folder / f"{i}.db", hands) as (at, own):
                found[cell] = await _asked(at, own, cell)
    finally:
        root.setLevel(level)
    return found


TABLE = Path(__file__).parents[1] / "fixtures" / "excuse_orders_before.json"


def _blocked(name: str, symbol: str, sent: Sent) -> bool:
    """스펙의 범위의 표(rule-engine 06)가 이 매수를 막는지."""
    reach = {
        "없음": lambda _: False,
        "포지션 크기": lambda order: order in (None, (BOT, symbol)),
        "미실현 손실": lambda order: order is None or order[0] == BOT,
    }.get(name, lambda _: True)
    return any(map(reach, sent.doubts))


def compared(day: str, found: dict[str, Sent]) -> tuple[list[str], int, set[str]]:
    """앞의 두 소스와의 어긋남, 다시 나가게 된 매수의 수, 가용이 사실보다 큰 칸.

    매도는 모두 나간다. 취소는 전에 나가던 것은 그대로고, 막히던 것은 오늘 낸 주문이면
    한 번 나간다(#4010). 지난 날의 주문의 취소는 증권사에 보내지 않는다(#3933).
    """
    before = json.loads(TABLE.read_text(encoding="utf-8"))
    asked = [(name, *order) for name in OPEN_LIMITS for order in ORDERS]
    asked.append(("없음", ORDERED, "cancel"))
    wrong, restored, over = [], 0, set[str]()
    for cell in cells(day):
        sent = found[cell]
        old, main = before[cell]
        for (name, symbol, side), was, had, now in zip(
            asked, old, main, sent.letters, strict=True
        ):
            at = f"{cell} / {name} / {symbol} / {side}: {was}{had}{now}"
            blocked = side == "buy" and _blocked(name, symbol, sent)
            if side == "sell" and now != "1":
                wrong.append(f"{at} 막혔다")
            freed = "1" if sent.today else "0"
            if side == "cancel" and now != (freed if had == "0" else had):
                wrong.append(f"{at} 취소의 수가 다르다")
            if side == "buy" and now != ("0" if blocked else had):
                wrong.append(at)
            if side == "buy" and was < now:
                restored += 1
                if sent.excess > ROUNDING:
                    over.add(cell)
    return wrong, restored, over


async def _write(path: Path) -> None:
    lines = []
    with tempfile.TemporaryDirectory() as folder:
        hands = Hands(Path(folder) / "clock.db")
        with clock.use_clock(hands.clock):
            for day in ("오늘", "지난 날"):
                part = Path(folder) / str(len(lines))
                part.mkdir()
                for cell, sent in (await sent_table(part, day, hands)).items():
                    lines.append(
                        f"{json.dumps(cell, ensure_ascii=False)}: "
                        f"{json.dumps([sent.letters, round(sent.excess, 2)])}"
                    )
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n")


if __name__ == "__main__":
    asyncio.run(_write(Path(sys.argv[1])))
