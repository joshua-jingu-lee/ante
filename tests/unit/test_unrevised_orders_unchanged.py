"""정정하지 않은 주문의 요청과 이벤트와 저장된 행은 #3946의 앞과 글자까지 같다.

표(``tests/fixtures/unrevised_orders_table.json``)는 고치기 전의 코드로 떴다. 같은
번호로 끝나는 정정도 함께 본다. ``ANTE_WRITE_UNREVISED`` 를 주면 표를 다시 뜬다.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from tests.unit._kis_wire import refused
from tests.unit._revised_rig import Revised, fresh, lost
from tests.unit._stop_limit_rig import LOT, NO, SYMBOL, Hands, hands
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

TABLE = Path(__file__).parents[1] / "fixtures" / "unrevised_orders_table.json"
DAY = 24 * 60 * 60.0
TABLES = ("order_tracker", "trades", "positions", "fill_outbox")
HIDDEN = {"trade_id", "created_at", "updated_at", "published_at"}
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
type Scene = Callable[[Revised, Hands], Awaitable[None]]


async def _resting(at: Revised, _: Hands) -> None:
    await at.poll()


async def _partly(at: Revised, _: Hands) -> None:
    for quantity in (3.0, 2.0):
        at.exchange.fill(quantity)
        await at.poll()
        await at.poll()


async def _whole(at: Revised, _: Hands) -> None:
    at.exchange.fill(LOT)
    await at.poll()


async def _cancelled(at: Revised, _: Hands) -> None:
    at.exchange.fill(4.0)
    await at.poll()
    await at.cancel()


async def _cancel_refused(at: Revised, _: Hands) -> None:
    at.exchange.cancels = [NO, NO, NO, NO]
    await at.cancel()


async def _cancel_bare_400(at: Revised, _: Hands) -> None:
    at.exchange.cancels = [_status(400, "")] * 4
    await at.cancel()


async def _cancel_bare_500(at: Revised, _: Hands) -> None:
    at.exchange.cancels = [_status(500, "")] * 4
    await at.cancel()


async def _cancel_lost(at: Revised, _: Hands) -> None:
    at.exchange.cancels = [lost] * 4
    await at.cancel()


async def _cancel_busy(at: Revised, _: Hands) -> None:
    at.exchange.cancels = [refused("EGW00201")]
    await at.cancel()


async def _stop_refused(at: Revised, _: Hands) -> None:
    at.exchange.cancels = [_status(400, "")] * 4
    await at.desk.stop()


async def _late(at: Revised, _: Hands) -> None:
    await at.cancel()
    at.exchange.fill(4.0)
    await at.poll()


async def _expired(at: Revised, hands: Hands) -> None:
    at.exchange.fill(4.0)
    at.exchange.close()
    hands.clock.advance(DAY)
    await at.poll()
    await at.cancel()


async def _stopped(at: Revised, _: Hands) -> None:
    await at.desk.stop()


async def _suspended(at: Revised, _: Hands) -> None:
    await at.desk.suspend()


async def _stranger(at: Revised, _: Hands) -> None:
    row = {**next(iter(at.exchange.orders.values())).row, "odno": "7", "orgn_odno": "8"}
    first = next(iter(at.exchange.orders.values()))
    at.exchange.orders["7"] = type(first)(row, 0.0, False)
    at.exchange.fill(4.0, odno="7")
    await at.poll()


async def _backfilled(at: Revised, _: Hands) -> None:
    broker = at.desk.broker
    broker.is_paper = True
    broker.get_positions = AsyncMock(
        return_value=[{"symbol": SYMBOL, "quantity": LOT, "avg_price": 1000.0}]
    )
    await at.poll()


async def _same_number(at: Revised, _: Hands) -> None:
    at.exchange.same = True
    await at.modify()
    at.exchange.fill(4.0, 990.0)
    await at.poll()
    await at.cancel()


async def _modify_refused(at: Revised, _: Hands) -> None:
    at.exchange.revisions = [NO]
    await at.modify()
    await at.cancel()


MARKS: dict[str, dict[str, str]] = {
    "표시": {"cncl_yn": "Y"},
    "표시 없음": {"cncl_yn": "N", "cncl_cfrm_qty": "0"},
    "모름": {"cncl_yn": "", "cncl_cfrm_qty": ""},
}
"취소의 행이 저를 취소라고 말하는 꼴."


def cancel_row(at: Revised, quantity: float, mark: str, price: str = "") -> None:
    """마지막 주문의 취소가 이력에 따로 남긴 행."""
    number, order = list(at.exchange.orders.items())[-1]
    row = {
        **order.row,
        "odno": "0000000099",
        "orgn_odno": number,
        "ord_qty": f"{quantity:g}",
        "tot_ccld_qty": "0",
        "tot_ccld_amt": "0",
        "ord_unpr": price or order.row["ord_unpr"],
        **MARKS[mark],
    }
    at.exchange.orders["0000000099"] = type(order)(row, 0.0, False)


def _with_a_cancel_row(how: str, mark: str, price: str, filled: float) -> Scene:
    async def scene(at: Revised, hands: Hands) -> None:
        order = list(at.exchange.orders.values())[-1]
        if filled:
            at.exchange.fill(filled, 995.0)
            await at.poll()
        gone = 3.0 if how == "앱의 일부 취소" else LOT - filled
        if how == "답을 잃은 우리 취소":
            at.exchange.cancels = [lost] * 4
            await at.cancel()
        order.left -= gone
        order.open = order.left > 0
        cancel_row(at, gone, mark, price)
        for _ in range(3):
            await at.poll()
        await at.desk.stop()
        at.exchange.close()
        hands.clock.advance(DAY)
        await at.poll()

    return scene


SCENES: dict[str, Scene] = {
    name[1:]: made
    for name, made in list(globals().items())
    if name.startswith("_") and getattr(made, "__annotations__", {}).get("at")
} | {
    f"{how}, {mark}, 가격 {price or '그대로'}, 체결 {filled:g}": _with_a_cancel_row(
        how, mark, price, filled
    )
    for how in ("앱의 일부 취소", "앱의 전부 취소", "답을 잃은 우리 취소")
    for mark in MARKS
    for price in ("", "0")
    for filled in (0.0, 2.0)
}


async def _trace(at: Revised) -> list[str]:
    """요청과 이벤트와 저장된 행의 글. 주문의 ID는 나온 차례로 바꾼다."""
    lines = [f"{tr} {json.dumps(body)}" for tr, body in at.exchange.sent]
    lines.append(f"queries {at.exchange.queries}")
    for event in at.events:
        shown = {
            k: v
            for k, v in vars(event).items()
            if k not in ("event_id", "timestamp") and not k.startswith("_")
        }
        lines.append(f"{type(event).__name__} {shown}")
    lines += [f"알림 {title}" for title in at.desk.titles()]
    lines += [f"전략 {update}" for update in at.desk.script.updates]
    for table in TABLES:
        for row in await at.desk.db.fetch_all(f"SELECT * FROM {table} ORDER BY rowid"):
            lines.append(f"{table} { {k: row[k] for k in row if k not in HIDDEN} }")
    lines.append(f"예약 {sorted(at.desk.reserved().values())}")
    names: dict[str, str] = {}

    def named(match: re.Match[str]) -> str:
        return names.setdefault(match[0], f"<주문 {len(names)}>")

    return [UUID.sub(named, line) for line in lines]


async def _seen(
    tmp_path: Path, hands: Hands, *, paper: bool = False
) -> dict[str, list[str]]:
    """장면마다의 글. ``paper`` 면 모의투자의 어댑터다."""
    table: dict[str, list[str]] = {}
    suffix = "/paper" if paper else ""
    for name, scene in SCENES.items():
        for side in ("buy", "sell"):
            async with fresh(tmp_path / f"{len(table)}-{paper}.db", hands) as at:
                at.desk.broker.is_paper = paper
                if paper:
                    at.desk.broker.get_positions = AsyncMock(return_value=[])
                if side == "sell":
                    await at.desk.hold()
                at.events.clear()
                await at.submit(side)
                await scene(at, hands)
                table[f"{name}/{side}{suffix}"] = await _trace(at)
                await _untouched(at, name)
    return table


async def _untouched(at: Revised, name: str) -> None:
    """정정하지 않은 주문은 새 표에 행이 없고 살아 있는 주문을 묻지 않는다."""
    found: list[Any] = await at.desk.db.fetch_all(
        "SELECT name FROM sqlite_master WHERE name = 'order_broker_numbers'"
    )
    if found and name != "same_number":
        assert await at.desk.db.fetch_all("SELECT * FROM order_broker_numbers") == []
    assert at.exchange.asked == 0


async def test_unrevised_orders_match_the_table(tmp_path: Path, hands: Hands) -> None:
    hands.fees = False
    seen = await _seen(tmp_path, hands) | await _seen(tmp_path, hands, paper=True)
    if os.environ.get("ANTE_WRITE_UNREVISED"):
        TABLE.write_text(json.dumps(seen, ensure_ascii=False, indent=1) + "\n")
    table = json.loads(TABLE.read_text())
    assert seen.keys() == table.keys()
    assert [k for k in seen if seen[k] != table[k]] == []
