"""체결의 행이 어긋난 뒤의 다음 주문을 규칙마다 판정한 표 (#4000).

칸은 주문의 상태, 방향, 유형, 행의 꼴의 곱이고, 칸마다 때 셋에서 매수 셋과 매도 하나를
규칙의 열마다 실제 규칙 엔진에 넣는다. 봇, 자금, 추적기, 반영, 폴러, 국내 어댑터와
DB가 실제이고 증권사의 HTTP와 시계만 가짜다. 고치기 전의 소스에서도 돌아서 새 이름을
쓰지 않는다.

``fixtures/fill_verdicts_before.json`` 의 칸마다의 두 열은 #3903의 앞(b36915e0)과
#4000의 앞(26889aa1)이다. 다시 뜨려면 그 커밋을 빈 폴더에 풀고, 이 파일과
``_unfit_rig.py`` 를 그 위에 덮은 뒤 그 폴더에서 ``PYTHONPATH=src:. python -m
tests.unit._fill_verdicts <낼 파일>`` 을 돌려 두 파일을 칸마다 잇는다. 제품을 고칠 때
따라 고치지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, timedelta
from itertools import product
from pathlib import Path
from typing import Any, NamedTuple

from ante.core import clock
from ante.eventbus.events import Event, OrderRejectedEvent, OrderRequestEvent
from ante.rule.global_rules import DailyLossLimitRule, TotalExposureLimitRule
from ante.rule.strategy_rules import (
    PositionSizeRule,
    TradeFrequencyRule,
    UnrealizedLossLimitRule,
)
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    SYMBOL,
    Desk,
    Exchange,
    Hands,
    _Answer,
    ok,
    signal,
    within,
)
from tests.unit._unfit_rig import DAY, put, shift
from tests.unit.test_kis_order_outcome_unknown import _status

type Row = dict[str, Any]
LOT, FILLED = 10.0, 4.0
VALUE = 900.0
"잔고의 현재가. 매수의 체결가보다 낮아 미실현 손실이 있다."
ELSEWHERE, OTHER_BOT = "000660", "bot2"
OPEN, PARTLY, CANCELLED = "열림", "부분 체결", "취소됨"
EXPIRED, PAST, HELD_FIRST = "만료됨", "지난 날", "체결된 채 취소됨"
STATES = (OPEN, PARTLY, CANCELLED, EXPIRED, PAST, HELD_FIRST)
SIDES, KINDS = ("buy", "sell"), ("limit", "market")
WHENS = ("폴 하나 뒤", "폴 넷 뒤", "다음 날")


def _other_side(row: Row) -> None:
    row["sll_buy_dvsn_cd"] = "01" if row["sll_buy_dvsn_cd"] == "02" else "02"


def _other_day(row: Row) -> None:
    shift(row, 1)
    row["ord_qty"] = "9"


WHOLE, NAMELESS = "온전함", "번호가 없음"
LATER, LATER_OTHER = "뒤의 날", "뒤의 날이고 수량이 다름"
SHAPES: dict[str, Callable[[Row], None]] = {
    WHOLE: lambda row: None,
    "체결 수량을 모름": put(tot_ccld_qty=""),
    "체결이 수량보다 큼": put(tot_ccld_qty="11", tot_ccld_amt="11000"),
    "체결가를 모름": put(tot_ccld_amt="", avg_prvs=""),
    "체결가도 주문가도 모름": put(tot_ccld_amt="", avg_prvs="", ord_unpr=""),
    "종목이 다름": put(pdno=ELSEWHERE),
    "방향이 다름": _other_side,
    "주문 수량이 큼": put(ord_qty="11"),
    "날짜를 모름": put(ord_dt=""),
    LATER: lambda row: shift(row, 1),
    LATER_OTHER: _other_day,
    NAMELESS: put(odno=""),
}
NONE, SIZE, EXPOSURE = "없음", "포지션 크기", "총 노출"
LOSS, UNREALIZED, FREQUENCY = "일일 손실", "미실현 손실", "거래 빈도"
LIMITS: dict[str, tuple[float, ...]] = {
    NONE: (0.0,),
    SIZE: (1500.0, 3500.0, 5900.0, 8000.0),
    EXPOSURE: (1500.0, 3500.0, 5900.0, 8000.0),
    LOSS: (100.0, 300.0),
    UNREALIZED: (100.0, 300.0, 700.0),
    FREQUENCY: (1.0, 2.0),
}
SAME, SYMBOL_APART, BOT_APART, SELL = "같은 종목", "다른 종목", "다른 봇", "매도"
ORDERS = {
    SAME: (BOT, "s1", SYMBOL, "buy"),
    SYMBOL_APART: (BOT, "s1", ELSEWHERE, "buy"),
    BOT_APART: (OTHER_BOT, "s2", SYMBOL, "buy"),
    SELL: (BOT, "s1", SYMBOL, "sell"),
}


class Asked(NamedTuple):
    """때 하나에서 엔진에 넣는 주문 하나. 매도는 규칙마다 가장 엄한 한도에서만 본다."""

    order: str
    rule: str
    limit: float


ASKED = tuple(
    Asked(order, rule, limit)
    for rule, limits in LIMITS.items()
    for n, limit in enumerate(limits)
    for order in ORDERS
    if order != SELL or n == 0
)
CELLS = {
    state: [" / ".join((state, *rest)) for rest in product(SIDES, KINDS, SHAPES)]
    for state in STATES
}

PASSED, RULED, GUARDED, UNSETTLED, QUOTE = "o", "x", "g", "h", "q"
"통과, 규칙의 거부, 미복구 매수의 가드, 빠진 체결의 거부, 보유 시세의 거부."
_WORDS = {
    "exceed": RULED,
    "Unrecovered buy guard": GUARDED,
    "fills_unsettled: ": UNSETTLED,
    "holding_quote_unavailable: ": QUOTE,
}


class Facts(Exchange):
    """행의 원본은 늘 사실이고, 내는 행의 사본만 ``shapes`` 가 어긋나게 한다."""

    def __init__(self) -> None:
        super().__init__()
        self.shapes: dict[str, Callable[[Row], None]] = {}

    def holdings(self) -> dict[str, float]:
        held: dict[str, float] = {}
        for order in self.orders.values():
            row = order.row
            signed = 1.0 if row["sll_buy_dvsn_cd"] == "02" else -1.0
            quantity = held.get(row["pdno"], 0.0)
            held[row["pdno"]] = quantity + signed * float(row["tot_ccld_qty"])
        return {symbol: quantity for symbol, quantity in held.items() if quantity}

    def _shown(self) -> list[tuple[str, Row]]:
        shown = []
        for number, order in self.orders.items():
            row = dict(order.row)
            if float(row["tot_ccld_qty"]) > 0:
                self.shapes.get(number, lambda _: None)(row)
            shown.append((order.row["ord_dt"], row))
        return shown

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if url.endswith("inquire-psbl-order"):
            return _Answer(self, ok(ord_psbl_cash="1", nrcvb_buy_amt="1"))
        if url.endswith("inquire-price"):
            return _Answer(self, ok(stck_prpr="1000"))
        if url.endswith("inquire-balance"):
            held = self.holdings()
            worth = f"{sum(held.values()) * VALUE:g}"
            rows = [
                {
                    "pdno": symbol,
                    "hldg_qty": f"{quantity:g}",
                    "pchs_avg_pric": "1000",
                    "prpr": f"{VALUE:g}",
                    "evlu_amt": f"{quantity * VALUE:g}",
                }
                for symbol, quantity in held.items()
            ]
            totals = {
                "dnca_tot_amt": "10000000",
                "tot_evlu_amt": f"{10_000_000 + sum(held.values()) * VALUE:g}",
                "evlu_amt_smtl_amt": worth,
                "pchs_amt_smtl_amt": worth,
            }
            return self._listed(rows, output2=[totals])
        assert url.endswith("inquire-daily-ccld"), url
        first, last = params["INQR_STRT_DT"], params["INQR_END_DT"]
        return self._listed(
            row
            for day, row in self._shown()
            if first <= (row["ord_dt"] if row["ord_dt"].isdecimal() else day) <= last
        )

    def _listed(self, rows: Any, **more: Any) -> Any:
        body = {"rt_cd": "0", "output1": list(rows), **more}
        return _Answer(self, _status(200, json.dumps(body)))


@dataclass
class Seen:
    """칸 하나의 때마다의 글자들과, 그때의 보류와 적힌 것과 사실."""

    letters: list[str] = field(default_factory=list)
    held: list[list[str]] = field(default_factory=list)
    unowned: list[bool] = field(default_factory=list)
    recorded: list[bool] = field(default_factory=list)


@asynccontextmanager
async def opened(path: Path, hand: Any = None) -> AsyncIterator[tuple[Desk, Hands]]:
    """봇 하나와, 예산만 있는 다른 봇이 있는 실전 계좌."""
    hands = Hands(path)
    if hand is not None:
        hands.clock = hand
    hands.exchange = Facts()
    with clock.use_clock(hands.clock):
        try:
            desk = await hands.boot()
            await desk.treasury.allocate(OTHER_BOT, 1_000_000.0)
            desk.treasury._sync_interval_seconds = 10**9
            yield desk, hands
        finally:
            for made in reversed(hands.opened):
                if made.db._writer is not None:
                    await within(made.shut())


def use(desk: Desk, rule: str, limit: float) -> None:
    """그 규칙 하나만 켠다."""
    engine = desk.engine
    engine.clear_rules()
    if rule == EXPOSURE:
        given = {"max_exposure_percent": 1.0, "max_exposure_amount": limit}
        engine.add_account_rule(TotalExposureLimitRule("r", given))
    elif rule == LOSS:
        given = {"max_daily_loss_percent": limit / 10_000_000}
        engine.add_account_rule(DailyLossLimitRule("r", given))
    elif rule == FREQUENCY:
        given = {"max_trades_per_hour": limit}
        engine.add_account_rule(TradeFrequencyRule("r", given))
    for strategy_id in ("s1", "s2"):
        if rule == SIZE:
            given = {"max_position_percent": 1.0, "max_position_amount": limit}
            engine.add_strategy_rule(strategy_id, PositionSizeRule("r", given))
        elif rule == UNREALIZED:
            given = {"max_unrealized_loss_percent": limit / 1_000_000}
            engine.add_strategy_rule(strategy_id, UnrealizedLossLimitRule("r", given))


async def judged(desk: Desk, order: str, **over: Any) -> str:
    """실제 처리기에 주문 하나를 넣고 거부의 사유를 준다. 통과면 빈 글이다."""
    engine: Any = desk.engine
    bot_id, strategy_id, symbol, side = ORDERS[order]
    seen: list[Event] = []

    class _Bus:
        async def publish(self, event: Event) -> None:
            seen.append(event)

    given: dict[str, Any] = {"quantity": 1.0, "price": 1000.0, "order_type": "limit"}
    event = OrderRequestEvent(
        account_id=ACCOUNT,
        bot_id=bot_id,
        strategy_id=strategy_id,
        symbol=symbol,
        side=side,
        **{**given, **over},
    )
    bus, engine._eventbus = engine._eventbus, _Bus()
    try:
        await engine._on_order_request(event)
    finally:
        engine._eventbus = bus
    return "".join(e.reason for e in seen if isinstance(e, OrderRejectedEvent))


def letter(reason: str) -> str:
    if not reason:
        return PASSED
    found = [short for word, short in _WORDS.items() if word in reason]
    assert len(found) == 1, reason
    return found[0]


async def _polled(desk: Desk, hands: Hands, times: int) -> None:
    for _ in range(times):
        hands.clock.advance(60.0)
        try:
            await desk.poll()
        except Exception:
            await within(desk.publisher.catch_up_once())


async def _look(desk: Desk, order_id: str, number: str, seen: Seen) -> None:
    """동기화 하나 뒤에 모든 물음을 넣고, 그때의 모습을 적는다."""
    await within(desk.treasury._do_sync(desk.broker, desk.positions))
    letters = ""
    for order, rule, limit in ASKED:
        use(desk, rule, limit)
        letters += letter(await judged(desk, order))
    desk.engine.clear_rules()
    tracker: Any = desk.tracker
    seen.letters.append(letters)
    if hasattr(tracker, "held_fills"):
        seen.held.append([h.unfit.reason for h in tracker.held_fills(ACCOUNT)])
    doubts = getattr(tracker, "doubts", lambda _: [])(ACCOUNT)
    seen.unowned.append(any(d.record is None for d in doubts))
    traded = await desk.db.fetch_one(
        "SELECT COALESCE(SUM(quantity), 0) AS q FROM trades"
        " WHERE order_id = ? AND status = 'filled'",
        (order_id,),
    )
    assert traded is not None
    exchange = desk.exchange
    fact = float(exchange.orders[number].row["tot_ccld_qty"])
    seen.recorded.append(traded["q"] == fact)


async def shown(desk: Desk, hands: Hands, cell: str) -> Seen:
    """칸 하나: 주문을 그 상태로 두고 4주가 체결된 행을 어긋나게 한 뒤 때마다 본다."""
    state, side, kind, shape = cell.split(" / ")
    exchange: Any = desk.exchange
    if side == "sell":
        await desk.give(signal("limit", quantity=LOT))
        exchange.fill(LOT)
        await desk.poll()
    await within(desk.treasury._do_sync(desk.broker, desk.positions))
    before = (clock.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
    await desk.treasury.save_daily_snapshot(before)
    await desk.db.execute("UPDATE treasury_daily_snapshots SET total_asset = 10000000")
    made = signal(kind, side=side, quantity=LOT)
    (order_id,) = await desk.give(replace(made, symbol=SYMBOL))
    number, price = list(exchange.orders)[-1], 995.0 if side == "buy" else 900.0
    hands.clock.advance(400.0)

    async def cancel() -> None:
        desk.script.cancels = [order_id]
        await desk.step()

    if state == PARTLY:
        exchange.fill(2.0, price, odno=number)
        await _polled(desk, hands, 1)
    elif state == CANCELLED:
        await cancel()
    elif state in (EXPIRED, PAST):
        exchange.close()
        hands.clock.advance(DAY)
        if state == EXPIRED:
            await _polled(desk, hands, 1)
            await desk.treasury._release_expired_reservations()
    filled = float(exchange.orders[number].row["tot_ccld_qty"])
    exchange.fill(FILLED - filled, price, odno=number)
    exchange.shapes[number] = SHAPES[shape]
    if state == HELD_FIRST:
        await _polled(desk, hands, 1)
        await cancel()
    seen = Seen()
    for polls in (1, 3):
        await _polled(desk, hands, polls)
        await _look(desk, order_id, number, seen)
    exchange.close()
    hands.clock.advance(DAY)
    await _polled(desk, hands, 4)
    await desk.treasury._release_expired_reservations()
    await _look(desk, order_id, number, seen)
    return seen


IGNORED = "무시한 다른 날의 행"
SOLD = "매도를 옳게 적어 보유가 준 것"
TABLE = Path(__file__).parents[1] / "fixtures" / "fill_verdicts_before.json"


def _covers(seen: Seen, when: int, asked: Asked) -> bool:
    """스펙의 범위의 표(rule-engine 06)가 이 매수를 막는지."""
    if asked.rule == NONE or asked.order == SELL:
        return False
    if seen.unowned[when]:
        return True
    reach = {SIZE: (SAME,), UNREALIZED: (SAME, SYMBOL_APART)}
    return bool(seen.held[when]) and asked.order in reach.get(asked.rule, ORDERS)


def _excused(seen: Seen, when: int, asked: Asked, cell: str) -> str:
    """#3903의 앞은 거부했는데 이제 나가는 까닭. 이름이 없으면 빈 글이다."""
    _, side, _, shape = cell.split(" / ")
    if side == "sell" and seen.recorded[when] and asked.rule in (SIZE, UNREALIZED):
        return SOLD
    away = shape in (LATER, LATER_OTHER) and not seen.recorded[when]
    return IGNORED if away and not seen.held[when] else ""


def compared(state: str, found: dict[str, Seen]) -> tuple[list[str], set[str]]:
    """앞의 두 소스와 나란히 견준 어긋남과, 나온 예외의 이름."""
    before = {
        cell: columns
        for cell, columns in json.loads(TABLE.read_text(encoding="utf-8")).items()
        if cell.startswith(f"{state} / ")
    }
    assert before.keys() == found.keys()
    wrong, names = [], set[str]()
    for cell, seen in found.items():
        for when, name in enumerate(WHENS):
            old, main = (column[when] for column in before[cell])
            for asked, was, had, now in zip(
                ASKED, old, main, seen.letters[when], strict=True
            ):
                at = f"{cell} / {name} / {asked}"
                blocked = had in (PASSED, RULED) and _covers(seen, when, asked)
                if now != (UNSETTLED if blocked else had):
                    wrong.append(f"{at}: {had} -> {now}")
                if asked.order == SELL and was == PASSED != now:
                    wrong.append(f"{at}: 나갔던 매도가 막혔다")
                if was != PASSED == now:
                    excuse = _excused(seen, when, asked, cell)
                    names.add(excuse)
                    if not excuse:
                        wrong.append(f"{at}: 거부가 통과로 바뀌었다")
    return wrong, names


_NOISY = ("ante.treasury", "ante.rule", "ante.broker", "ante.trade", "ante.bot")


async def table(folder: Path, state: str, hand: Any = None) -> dict[str, Seen]:
    """그 상태의 모든 칸."""
    levels = {logging.getLogger(name): 0 for name in _NOISY}
    for logger in levels:
        levels[logger] = logger.level
        logger.setLevel(logging.CRITICAL)
    found = {}
    try:
        for i, cell in enumerate(CELLS[state]):
            async with opened(folder / f"{i}.db", hand) as (desk, hands):
                found[cell] = await shown(desk, hands, cell)
    finally:
        for logger, level in levels.items():
            logger.setLevel(level)
    return found


async def _write(path: Path) -> None:
    lines = []
    for state in STATES:
        with tempfile.TemporaryDirectory() as folder:
            for cell, seen in (await table(Path(folder), state)).items():
                shown_cell = json.dumps(cell, ensure_ascii=False)
                lines.append(f"{shown_cell}: {json.dumps(seen.letters)}")
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n")


if __name__ == "__main__":
    asyncio.run(_write(Path(sys.argv[1])))
