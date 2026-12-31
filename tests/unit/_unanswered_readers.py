"""접수 여부를 모르거나 보내는 중인 주문이 있는 동안의 이웃을 적는 표 (#3945 V4).

칸은 그 주문, 증권사의 사실, 함께 선 까닭의 곱이고, 칸마다 때 넷에서 규칙의 열마다의
매수 넷과 매도 하나의 판정과 대사가 한 일을 적는다. 봇, 규칙, 자금, 게이트웨이, 추적기,
반영, 폴러, 대사, 국내 어댑터와 DB가 실제다. 고치기 전의 소스에서도 돌아서 새 이름을
쓰지 않는다.

``fixtures/unanswered_readers_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를
두고 ``PYTHONPATH=src:. python -m tests.unit._unanswered_readers <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ante.core import clock
from ante.eventbus.events import (
    OrderApprovedEvent,
    PositionMismatchEvent,
)
from tests.unit import _unanswered_rig as rig
from tests.unit._cancel_times import _halt
from tests.unit._fill_verdicts import (
    BOT_APART,
    EXPOSURE,
    FREQUENCY,
    LOSS,
    NONE,
    OTHER_BOT,
    SAME,
    SELL,
    SIZE,
    SYMBOL_APART,
    UNREALIZED,
    judged,
    use,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, SYMBOL, Hands, signal, within
from tests.unit._unanswered_rig import DAY, OTHER, Raw, World, lose, world
from tests.unit._unanswered_table import _stray
from tests.unit.test_unanswered_books import Books, reconcile

FREED = "같은 종목, 겹침을 허용함"
QUESTIONS = (SAME, FREED, SYMBOL_APART, BOT_APART, SELL)
LIMITS: dict[str, tuple[float, ...]] = {
    NONE: (0.0,),
    SIZE: (12000.0, 90000.0),
    EXPOSURE: (6500.0, 90000.0),
    LOSS: (100.0, 90000.0),
    UNREALIZED: (5200.0, 90000.0),
    FREQUENCY: (2.0, 1000.0),
}
"규칙마다 대사가 보유를 고치면 넘는 한도와 넉넉한 한도."
COLUMNS = [(rule, limit) for rule, limits in LIMITS.items() for limit in limits]
ASKED = [f"{q} / {rule} {limit:g}" for (rule, limit), q in product(COLUMNS, QUESTIONS)]

MINE, SOLD = "그 봇의 매수", "그 봇의 매도"
GONE, SENDING = "지운 봇의 매수", "보내는 중인 매수"
WHOSE = (MINE, SOLD, GONE, SENDING)
FACTS: dict[str, float | None] = {"접수되지 않음": None, "부분 체결": 4.0, "전량": 10.0}
ALONE, OUTSIDE = "혼자", "외부의 매수와"
HELD, NAMELESS, UNSEEN = "보류와", "번호 없는 체결과", "기동 뒤 못 읽음과"
BESIDE = (ALONE, OUTSIDE, HELD, NAMELESS, UNSEEN)
TOGETHER, NEXT_DAY = "모르는 동안", "다음 날의 폴 앞"
ENDED, FIXED = "끝낸 폴의 뒤", "그 뒤의 대사의 뒤"
WHENS = (TOGETHER, NEXT_DAY, ENDED, FIXED)
CELLS = [" / ".join(cell) for cell in product(WHOSE, FACTS, BESIDE)]


class Ledger(Books):
    """매도를 뺀 보유로 답하고, ``down`` 이면 이력의 조회가 실패하는 증권사."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False

    def holdings(self) -> dict[str, tuple[float, float]]:
        found: dict[str, tuple[float, float]] = {}
        for row in [*(o.row for o in self.orders.values()), *self.extra]:
            sign = -1.0 if row["sll_buy_dvsn_cd"] == "01" else 1.0
            more = sign * float(row.get("_kept") or row["tot_ccld_qty"] or 0)
            have, _ = found.get(row["pdno"], (0.0, 0.0))
            found[row["pdno"]] = (have + more, (have + more) * 1000.0)
        return {name: held for name, held in found.items() if held[0]}

    def get(self, url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if self.down and url.endswith("inquire-daily-ccld"):
            self.broken = {params["INQR_END_DT"]}
        elif url.endswith("inquire-daily-ccld"):
            self.broken = set()
        return super().get(url, headers, params)


@asynccontextmanager
async def opened(path: Path, manual: Any) -> AsyncIterator[World]:
    """보유가 있는 봇 하나와 예산만 있는 봇이 있는 실전 계좌."""
    with patch.object(rig, "LosingExchange", Ledger):
        async with world(path, manual) as at:
            at.reclaims = False
            await at.desk.hold()
            await at.desk.treasury.allocate(OTHER_BOT, 1_000_000.0)
            at.desk.bus.subscribe(PositionMismatchEvent, at.seen.append, priority=0)  # type: ignore[arg-type]
            at.told.clear()
            yield at


async def _written(at: World, bot_id: str, *, sent: bool) -> None:
    """봇의 길을 지나지 않고 제출 기록에 매수를 적는다. ``sent`` 면 답을 잃었다."""
    tracker = at.desk.tracker
    at.order_id = "written"
    await tracker.record_submission(
        OrderApprovedEvent(
            account_id=ACCOUNT,
            order_id=at.order_id,
            bot_id=bot_id,
            strategy_id="s1",
            symbol=SYMBOL,
            side="buy",
            quantity=10.0,
            price=1000.0,
            order_type="limit",
            exchange="KRX",
        )
    )
    if sent:
        store = tracker.submissions
        await store.close(at.order_id, alive=True, number=None)
        store.finish(at.order_id, alive=True, number=None, told=True)


def _row(at: World, number: str, filled: float, **over: Any) -> Raw:
    return _stray(
        at,
        **{
            "odno": number,
            "ord_qty": "10",
            "ord_unpr": "1000",
            "tot_ccld_qty": f"{filled:g}",
            "tot_ccld_amt": f"{filled * 1000:g}",
            **over,
        },
    )


async def arranged(at: World, cell: str) -> None:
    """그 칸의 주문과 함께 선 까닭을 만든다."""
    whose, fact, beside = cell.split(" / ")
    exchange: Any = at.exchange
    at.sent_on = clock.now(rig.KST).strftime("%Y%m%d")
    filled = FACTS[fact]
    if beside == HELD:
        await at.desk.give(replace(signal("limit"), symbol=OTHER))
        exchange.fill(4.0)
        exchange.row_of().update(tot_ccld_qty="", _kept="4")
        await at.poll()
    if beside == NAMELESS:
        await at.desk.give(replace(signal("limit", quantity=1.0), symbol="000270"))
    if whose in (MINE, SOLD):
        await lose(at, "limit", "buy" if whose == MINE else "sell", filled)
    elif whose == GONE:
        await _written(at, "gone", sent=True)
    if whose in (GONE, SENDING) and filled is not None:
        exchange.extra.append(_row(at, "0000000088", filled))
    if beside == OUTSIDE:
        exchange.extra.append(_row(at, "0000000077", 3.0, ord_qty="3"))
    if beside == NAMELESS:
        exchange.extra.append(_row(at, "", 3.0, ord_qty="3"))
    if beside == UNSEEN:
        await at.desk.give(replace(signal("limit", quantity=1.0), symbol="000270"))
        exchange.down = True
        await at.reboot()
        at.desk.bus.subscribe(PositionMismatchEvent, at.seen.append, priority=0)  # type: ignore[arg-type]
    if whose == SENDING:
        await _written(at, BOT, sent=False)


SHORT = {
    "exceed": "x",
    "Unrecovered buy guard": "g",
    "holding_quote_unavailable: ": "q",
    "held_fill": "H",
    "unseen_day": "S",
    "unowned_fill": "N",
    "unanswered_order": "A",
    "history_overdue": "R",
    "reconcile_pending": "M",
}
"판정의 글자. 통과는 o다."


def letter(reason: str) -> str:
    """거부의 사유의 글자."""
    if not reason:
        return "o"
    [found] = [short for word, short in SHORT.items() if word in reason]
    return found


async def _look(at: World, when: str) -> dict[str, Any]:
    """그때의 판정과 보유와, 앞의 기록 뒤의 대사가 낸 것."""
    desk = at.desk
    desk.treasury._sync_interval_seconds = 10**9
    await within(desk.treasury._do_sync(desk.broker, desk.positions))
    letters = ""
    for (rule, limit), question in product(COLUMNS, QUESTIONS):
        use(desk, rule, limit)
        desk.engine._allow_unrecovered_buy_overlap_default = question == FREED
        order = SAME if question == FREED else question
        letters += letter(await judged(desk, order))
    desk.engine.clear_rules()
    desk.engine._allow_unrecovered_buy_overlap_default = False
    rows = await desk.db.fetch_all(
        "SELECT symbol, quantity FROM positions ORDER BY symbol"
    )
    events: list[Any] = at.seen
    found = {
        "when": when,
        "letters": letters,
        "positions": [[*row.values()] for row in rows],
        "reasons": [[e.symbol, e.reason] for e in events],
        "critical": sum(n.level == "critical" for n in at.told),
        "reserved": len(desk.treasury.get_reservations(BOT)),
        "rested": "RESTED" in {d.kind.name for d in desk.tracker.doubts(ACCOUNT)},
    }
    events.clear()
    at.told.clear()
    return found


async def walked(at: World, cell: str) -> list[dict[str, Any]]:
    """그 칸을 때 넷까지 걷고 적은 것을 준다. 때마다 대사가 판정의 앞이다."""
    seen: list[dict[str, Any]] = []
    await arranged(at, cell)
    at.seen.clear()
    await at.poll()
    await reconcile(at)
    seen.append(await _look(at, TOGETHER))
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await reconcile(at)
    seen.append(await _look(at, NEXT_DAY))
    exchange: Any = at.exchange
    exchange.down = False
    if cell.startswith(SENDING):
        await at.desk.tracker.submissions.close(at.order_id, alive=False, number=None)
    exchange.extra = [
        {**row, "odno": row["odno"] or "0000000099"} for row in exchange.extra
    ]
    for order in exchange.orders.values():
        if kept := order.row.pop("_kept", None):
            order.row["tot_ccld_qty"] = kept
    await at.poll()
    seen.append(await _look(at, ENDED))
    await reconcile(at)
    seen.append(await _look(at, FIXED))
    return seen


ACTS = ("매도", "취소", "정정", "봇의 정지", "계좌의 정지", "전체의 정지")


async def acted(at: World, act: str) -> list[Any]:
    """모르는 매수가 있는 봇에서 손을 댄 뒤 증권사로 나간 요청의 차례와 전략의 통보."""
    desk = at.desk
    [kept] = await desk.give(replace(signal("limit", quantity=1.0), symbol=OTHER))
    [more] = await desk.give(replace(signal("limit", quantity=1.0), symbol="000270"))
    await lose(at, "limit", "buy", 4.0)
    desk.engine.clear_rules()
    for rule in (SIZE, LOSS, UNREALIZED, FREQUENCY):
        for made in _made(at, rule):
            desk.engine.add_account_rule(made)
    at.exchange.sent.clear()
    desk.script.updates.clear()
    if act == "매도":
        await desk.give(signal("market", side="sell", quantity=1.0))
        await desk.give(signal("limit", side="sell", quantity=1.0))
    elif act == "취소":
        desk.script.cancels = [kept]
        await desk.step()
    elif act == "정정":
        desk.script.modifies = [(more, 990.0)]
        await desk.step()
    elif act == "봇의 정지":
        await desk.stop()
    elif act == "계좌의 정지":
        await desk.suspend()
    else:
        await _halt(at)  # type: ignore[arg-type]
    return [
        [
            [tr_id, body.get("ORGN_ODNO", ""), body.get("PDNO", "")]
            for tr_id, body in at.exchange.sent
        ],
        desk.script.statuses(),
        sorted(o.symbol for o in await desk.open_orders()),
        len(desk.reserved()),
    ]


def _made(at: World, rule: str) -> list[Any]:
    """그 규칙의 넉넉한 한도."""
    engine: Any = at.desk.engine
    use(at.desk, rule, 90000.0)
    made = [*engine._account_rules, *engine._strategy_rules.get("s1", [])]
    engine.clear_rules()
    return made


async def table(folder: Path, cells: list[str]) -> dict[str, Any]:
    """그 칸들의 표. 칸마다 시계를 처음부터 센다. 내역의 주문은 붙이지 않는다."""
    found: dict[str, Any] = {}
    for i, cell in enumerate(cells):
        manual = Hands(folder / "clock").clock
        with clock.use_clock(manual):
            async with opened(folder / f"{i}.db", manual) as at:
                at.keep_unrevived()
                found[cell] = await (acted if cell in ACTS else walked)(at, cell)
    return found


def _main(path: Path) -> None:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder), [*CELLS, *ACTS]))
    lines = [f"{json.dumps(c)}: {json.dumps(v)}" for c, v in found.items()]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
