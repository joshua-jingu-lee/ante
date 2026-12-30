"""정정한 주문의 체결은 어느 번호로 와도 한 번씩 반영된다 (#3946, 스펙 18).

칸의 글은 차례대로 하는 일이다. ``r`` 은 정정, ``p`` 는 폴, ``f번호:수량`` 은 그 번호의
체결, ``s번호:주문수량:체결`` 은 그 번호의 행을 그대로 적기, ``-번호`` 와 ``+번호`` 는
그 행을 이력에서 숨기고 보이기다. 번호는 0이 처음의 것이다.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ante.eventbus.events import OrderModifyExecutedEvent
from tests.unit._revised_rig import Revised, fresh
from tests.unit._stop_limit_rig import COST, LIMIT, SYMBOL, Hands, _Answer, hands
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

OVERLAP = "정정한 주문의 체결이 겹쳐 보임 — 직접 확인 필요"

CELLS: dict[str, tuple[float, int]] = {
    # 하나의 번호로만 온다
    "r f1:10 p": (10.0, 0),
    "r f0:10 p": (10.0, 0),
    "f0:3 r p": (3.0, 0),
    "f0:3 r f0:7 p p": (10.0, 0),
    "r f1:4 p f1:6 p": (10.0, 0),
    # 둘에 나뉜다
    "f0:3 r f1:7 p": (10.0, 0),
    "f0:3 r f1:4 p": (7.0, 0),
    "f0:3 r p f1:4 p f1:3 p p": (10.0, 0),
    "f0:3 r f1:4 -0 p +0 p": (7.0, 0),
    "f0:3 r f1:4 -1 p +1 p": (7.0, 0),
    # 둘에 겹친다
    "f0:3 r s1:10:3 p": (3.0, 1),
    "f0:3 r s1:10:5 p s1:10:10 p": (10.0, 1),
    "f0:3 r p s1:10:5 p": (5.0, 1),
    "f0:3 r s1:0:4 p p": (4.0, 1),
    "f0:3 r s1:2:4 p": (4.0, 1),
    # 두 번 정정한다
    "r r f2:10 p": (10.0, 0),
    "r r f0:10 p": (10.0, 0),
    "r r f1:10 p": (10.0, 0),
    "f0:2 r f1:3 r f2:5 p": (10.0, 0),
    "f0:2 r f1:3 r p f2:1 p f2:4 p": (10.0, 0),
    "f0:2 r f1:3 r f2:1 -1 p +1 p": (6.0, 0),
    "f0:2 r f1:3 r s2:10:6 p": (6.0, 1),
    "f0:2 r f1:3 r s2:10:4 p": (5.0, 1),
}
"칸마다 (주문의 누적, 겹침의 알림의 수). 손으로 적은 값이다."


async def _do(at: Revised, step: str, hidden: set[str], first: int) -> None:
    exchange = at.exchange
    if step == "r":
        await at.modify()
        return
    if step == "p":
        await at.poll()
        return
    index, *values = step[1:].split(":")
    odno = list(exchange.orders)[first + int(index)]
    if step[0] == "f":
        exchange.fill(float(values[0]), LIMIT, odno)
    elif step[0] == "s":
        quantity, filled = map(float, values)
        exchange.orders[odno].row.update(
            ord_qty=f"{quantity:g}",
            tot_ccld_qty=f"{filled:g}",
            tot_ccld_amt=f"{filled * LIMIT:g}",
        )
    elif step[0] == "-":
        hidden.add(odno)
    else:
        hidden.discard(odno)


def exchange_revised(at: Revised) -> int:
    """받아들여진 정정의 수."""
    return len(at.of(OrderModifyExecutedEvent))


def _history(at: Revised, hidden: set[str], *, backwards: bool) -> None:
    """이력의 행을 숨기고 차례를 뒤집는다."""
    exchange, get = at.exchange, at.exchange.get

    def answered(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if not url.endswith("inquire-daily-ccld"):
            return get(url, headers, params)
        rows = [o.row for n, o in exchange.orders.items() if n not in hidden]
        rows = rows[::-1] if backwards else rows
        body = {"rt_cd": "0", "output1": rows}
        return _Answer(exchange, _status(200, json.dumps(body)))

    exchange.get = answered  # type: ignore[method-assign]


async def _run(at: Revised, cell: str, side: str, *, backwards: bool) -> list[str]:
    """한 칸을 돌고 어긋난 것을 준다."""
    expected, alerts = CELLS[cell]
    if side == "sell":
        await at.desk.hold()
    at.events.clear()
    first = len(at.exchange.orders)
    await at.submit(side)
    hidden: set[str] = set()
    _history(at, hidden, backwards=backwards)
    for step in cell.split():
        try:
            await _do(at, step, hidden, first)
        except IndexError:
            return ["그 번호가 나지 않았다"]
    held = await at.desk.positions.get_current("bot-a", SYMBOL, account_id="acc")
    start, sign = (10.0, -1.0) if side == "sell" else (0.0, 1.0)
    rest = COST * (1 - expected / 10.0) if expected < 10.0 and side == "buy" else 0.0
    record = await at.record()
    seen = {
        "정정": exchange_revised(at) == cell.split().count("r"),
        "누적": record.recorded_filled_qty == expected,
        "거래": await at.traded() == expected,
        "이벤트": at.filled == expected,
        "포지션": held["quantity"] == start + sign * expected,
        "예약": abs(at.desk.reserved().get(at.order_id, 0.0) - rest) < 1e-6,
        "평단": abs(record.avg_fill_price - LIMIT) < 1e-6,
        "알림": at.desk.titles().count(OVERLAP) == alerts,
    }
    return [name for name, good in seen.items() if not good]


async def test_every_fill_of_a_revised_order_counts_once(
    tmp_path: Path, hands: Hands
) -> None:
    wrong: dict[str, list[str]] = {}
    for number, cell in enumerate(CELLS):
        for side in ("buy", "sell"):
            for backwards in (False, True):
                name = f"{cell} / {side} / {'뒤집음' if backwards else '그대로'}"
                path = tmp_path / f"{number}-{side}-{backwards}.db"
                async with fresh(path, hands) as at:
                    if off := await _run(at, cell, side, backwards=backwards):
                        wrong[name] = off
    assert wrong == {}
