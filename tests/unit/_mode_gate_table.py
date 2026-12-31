"""계좌의 모드마다 새 주문과 취소와 정정이 어떻게 끝나는지의 표 (#3965).

칸은 계좌(모드와 상태, 읽지 못하는 꼴까지), 증권사 타입, 하는 일, 추적 기록과 요청의
꼴, 어댑터의 답의 곱이다. 추적기와 DB와 이벤트 버스가 실제이고 어댑터는 부름을 적는
가짜다. 칸의 글은 나간 이벤트와 알림, 어댑터에 간 부름과 물음, 추적의 행, 처리기가
양보한 수다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/mode_gate_before.json`` 을 다시 뜨려면 고치기 전의 커밋에서 이 파일만 얹고
``PYTHONPATH=src:. python -m tests.unit._mode_gate_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ante.account.errors import AccountNotFoundError
from ante.account.models import AccountStatus, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.broker.exceptions import BrokerError
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.broker.models import LivingAnswer, LivingOrder
from ante.core import clock
from ante.eventbus import EventBus
from ante.eventbus.events import (
    Event,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderModifyEvent,
)
from ante.trade.order_tracker import OrderTracker
from tests.conftest import ManualClock
from tests.unit._ending_rig import Cuts
from tests.unit._readiness_gate_helpers import make_account, ready_registry
from tests.unit._rule_verdict_rig import _rendered
from tests.unit._stop_limit_rig import TEN
from tests.unit._submission_rig import real_tracker, tracked_gateway

ACCOUNT, BOT, STRATEGY, SYMBOL = "acc-1", "bot-1", "s1", "005930"
ORDER, NUMBER, RENEWED = "order-1", "0000000001", "0000000002"
TODAY, PAST = "20261229", "20261228"
PRICE, LOT = 100.0, 10.0

LIVE, VIRTUAL = "live", "virtual"
TYPES = tuple(sorted(BROKER_PRESETS))
DOMESTIC, OVERSEAS = "kis-domestic", "kis-overseas"
STATUSES = tuple(status.value for status in AccountStatus)
UNREAD = ("글자의 모드", "모드 없음", "읽기의 실패", "없는 계좌", "물을 수 없음")
"실전이 아닌 것으로 확인되지 않은 계좌."

NEW, CANCEL, AGAIN, MODIFY = "new", "cancel", "again", "modify"
OK, NO, ERROR = "ok", "no", "error"
ANSWERS = (OK, NO, ERROR)


@dataclass(frozen=True)
class Order:
    """추적의 행과 요청의 꼴 하나."""

    row: dict[str, Any] | None
    ask: dict[str, Any]
    unknown: bool = False
    alive: bool = False
    approved: bool = True


def _order(ask: dict[str, Any] | None = None, **row: Any) -> Order:
    flags = {k: row.pop(k) for k in ("unknown", "alive", "approved") if k in row}
    return Order(row, ask or {}, **flags)


RECORDS: dict[str, Order] = {
    "기록 없음": Order(None, {}),
    "다른 계좌": _order(account_id="other"),
    "열린 매수": _order(),
    "열린 매도": _order(side="sell"),
    "다른 봇": _order(bot_id="other"),
    "부분 체결": _order(status="partially_filled"),
    "끝난 주문": _order(status="filled"),
    "시장가": _order(order_type="market", order_price=None),
    "스톱지정가": _order(order_type="stop_limit", stop_price=95.0),
    "지난 날": _order(submitted_date=PAST),
    "번호 모름, 찾음": _order(unknown=True, alive=True),
    "번호 모름, 못 찾음": _order(unknown=True),
    "번호 모름, 지난 날": _order(unknown=True, submitted_date=PAST),
}
REQUESTS: dict[str, Order] = {
    "승인 없음": _order(approved=False),
    "무효 가격": _order({"price": 0.0}),
    "수량 변경": _order({"quantity": LOT + 1}),
    "비싼 매수": _order({"price": PRICE + 1}),
}
SHAPES: dict[str, dict[str, Order]] = {
    NEW: {"기록 없음": RECORDS["기록 없음"]},
    CANCEL: RECORDS,
    AGAIN: RECORDS,
    MODIFY: {**RECORDS, **REQUESTS},
}

type Cell = tuple[str, str, str, str, str]
"계좌, 증권사 타입, 하는 일, 추적과 요청의 꼴, 어댑터의 답."


def accounts() -> Iterator[tuple[str, str]]:
    """계좌의 꼴과 증권사 타입. 읽지 못하는 꼴은 국내 하나로 본다."""
    for mode in (LIVE, VIRTUAL):
        for status in STATUSES:
            yield from ((f"{mode} {status}", kind) for kind in TYPES)
    yield from ((name, DOMESTIC) for name in UNREAD)


def cells() -> list[Cell]:
    return [
        (account, kind, lane, shape, answer)
        for account, kind in accounts()
        for lane, shapes in SHAPES.items()
        for shape in shapes
        for answer in ANSWERS
    ]


class Adapter:
    """부름을 적고 정한 답을 주는 어댑터. 해외의 정정은 실제 어댑터의 답이다.

    해외의 취소는 이 표를 뜬 때의 답을 글자로 둔다. 지금의 어댑터는 보낸다(#3965 5c).
    """

    def __init__(self, kind: str, answer: str, alive: bool) -> None:
        self.kind, self.answer, self.alive = kind, answer, alive
        self.calls: list[str] = []

    async def _said(self, name: str, yes: Any, no: Any, *args: Any, **kw: Any) -> Any:
        given = [repr(a) for a in args] + [f"{k}={v!r}" for k, v in kw.items()]
        self.calls.append(f"{name}({', '.join(given)})")
        if self.kind == OVERSEAS and name == "cancel_order":
            raise BrokerError("해외 어댑터는 주문을 받지 않습니다: 취소")
        if self.kind == OVERSEAS and name != "place_order":
            return await getattr(KISOverseasAdapter, name)(self, *args, **kw)
        if self.answer == ERROR:
            raise BrokerError("증권사의 거부")
        return yes if self.answer == OK else no

    async def prepare_order(self, *_: Any) -> bool:
        return False

    async def place_order(self, **given: Any) -> Any:
        return await self._said("place_order", "0000000009", None, **given)

    async def cancel_order(self, number: str, **given: Any) -> Any:
        return await self._said("cancel_order", True, False, number, **given)

    async def modify_order(self, number: str, **given: Any) -> Any:
        return await self._said("modify_order", "0000000009", None, number, **given)

    async def ask_living_orders(self, _: float) -> LivingAnswer:
        self.calls.append("ask_living_orders()")
        orders = [LivingOrder(RENEWED, NUMBER, LOT)] if self.alive else None
        return LivingAnswer(orders, clock.monotonic() + 1.0)


def _account_service(account: str, kind: str, adapter: Adapter) -> Any:
    mode, _, status = account.partition(" ")
    made = make_account(ACCOUNT, broker_type=kind, trading_mode=TradingMode.LIVE)
    if mode in (LIVE, VIRTUAL):
        made = replace(
            made, trading_mode=TradingMode(mode), status=AccountStatus(status)
        )
    elif account in ("글자의 모드", "모드 없음"):
        text: Any = VIRTUAL if account == "글자의 모드" else None
        made = replace(made, trading_mode=text)

    async def get(account_id: str) -> Any:
        if account == "읽기의 실패":
            raise OSError("disk")
        if account == "없는 계좌":
            raise AccountNotFoundError(account_id)
        return made

    async def get_broker(_: str) -> Adapter:
        return adapter

    if account == "물을 수 없음":
        return SimpleNamespace(get_broker=get_broker)
    return SimpleNamespace(get=get, get_broker=get_broker)


class Bench:
    """요청 하나를 되풀이해 내는 자리. 칸마다 행을 지우고 다시 적는다."""

    def __init__(self, tracker: OrderTracker) -> None:
        self.tracker = tracker
        self.bus = EventBus()
        self.events: list[Event] = []
        self.bus.use(self.events.append)
        self.gateway = tracked_gateway(
            tracker, self.bus, account_service=SimpleNamespace()
        )

    async def _record(self, order: Order) -> None:
        tracker, db = self.tracker, self.tracker._db
        for table in ("order_tracker", "order_broker_numbers", "order_submissions"):
            await db.execute(f"DELETE FROM {table}")
        tracker._open_cache.clear()
        tracker._unknown_since.clear()
        tracker._old_answers.clear()
        tracker.submissions._sending.clear()
        if order.row is None:
            return
        row = dict(order.row)
        status = row.pop("status", "open")
        given = {
            "account_id": ACCOUNT,
            "bot_id": BOT,
            "side": "buy",
            "order_type": "limit",
            "order_price": PRICE,
            "submitted_date": TODAY,
        }
        await tracker.open(
            order_id=ORDER,
            strategy_id=STRATEGY,
            broker_order_id=NUMBER,
            symbol=SYMBOL,
            ordered_qty=LOT,
            **(given | row),
        )
        if order.unknown:
            assert await tracker.begin_modify(ORDER) == NUMBER
            tracker.end_modify(ORDER)
        if status != "open":
            await db.execute("UPDATE order_tracker SET status = ?", (status,))
            tracker._open_cache.clear()
            await tracker._warm_open_cache()

    def _request(self, lane: str, order: Order) -> tuple[Any, Any]:
        """요청과 그 처리기."""
        known: Any = {
            "account_id": ACCOUNT,
            "bot_id": BOT,
            "strategy_id": STRATEGY,
            "order_id": ORDER,
        }
        if lane == NEW:
            approved = OrderApprovedEvent(
                **known,
                symbol=SYMBOL,
                side="buy",
                quantity=LOT,
                price=PRICE,
                order_type="limit",
            )
            return approved, self.gateway._on_order_approved
        if lane != MODIFY:
            cancel = OrderCancelEvent(**known, reason="시험", retry=lane == AGAIN)
            return cancel, self.gateway._on_order_cancel
        modify = OrderModifyEvent(**known, **({"price": PRICE - 1} | order.ask))
        if order.approved:
            object.__setattr__(modify, "_approved", True)
        return modify, self.gateway._on_order_modify

    async def seen(self, cell: Cell) -> str:
        """칸 하나의 글."""
        account, kind, lane, shape, answer = cell
        order = SHAPES[lane][shape]
        await self._record(order)
        adapter = Adapter(kind, answer, order.alive)
        self.gateway._account_service = _account_service(account, kind, adapter)
        self.gateway._runtime_readiness = ready_registry(
            ACCOUNT, broker_type=kind, trading_mode=TradingMode.LIVE
        )
        self.gateway._rate_limiters.clear()
        self.events.clear()
        event, handler = self._request(lane, order)
        cuts = Cuts()
        await asyncio.wait_for(cuts.wrap(handler)(event), 30.0)
        rows = await self.tracker._db.fetch_all(
            "SELECT status, broker_order_id FROM order_tracker"
        )
        numbers = await self.tracker._db.fetch_all(
            "SELECT broker_order_id FROM order_broker_numbers ORDER BY seq"
        )
        lines = [_rendered(e) for e in self.events]
        lines += [f"어댑터: {call}" for call in adapter.calls]
        lines += [f"추적: {tuple(row.values())}" for row in rows]
        lines += [f"번호: {[row['broker_order_id'] for row in numbers]}"]
        return "\n".join([*lines, f"양보: {cuts.count}"])


async def table(
    path: Path, wanted: Callable[[Cell], bool] = lambda _: True
) -> dict[str, str]:
    """칸마다의 글."""
    with clock.use_clock(ManualClock(TEN)):
        async with real_tracker(path) as tracker:
            bench = Bench(tracker)
            return {name(c): await bench.seen(c) for c in cells() if wanted(c)}


def name(cell: Cell) -> str:
    return " / ".join(cell)


def packed(found: dict[str, str]) -> list[dict[str, Any]]:
    """같은 글의 칸을 한 줄로 모은 것."""
    groups: dict[str, list[str]] = {}
    for cell, text in found.items():
        groups.setdefault(text, []).append(cell)
    return [{"seen": k.split("\n"), "cells": v} for k, v in groups.items()]


def unpacked(rows: list[dict[str, Any]]) -> dict[str, str]:
    return {cell: "\n".join(row["seen"]) for row in rows for cell in row["cells"]}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        found = asyncio.run(table(Path(folder) / "table.db"))
    lines = [json.dumps(row, ensure_ascii=False) for row in packed(found)]
    text = "[\n" + ",\n".join(lines) + "\n]\n"
    Path(sys.argv[1]).write_text(text, encoding="utf-8")
