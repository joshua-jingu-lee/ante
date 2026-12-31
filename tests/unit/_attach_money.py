"""붙기 전과, 붙었으나 못 본 주문의 정산과 취소와 회수와 정정의 표 (#3945).

끊긴 목록의 체결이 먼저 오는 칸과 정정의 칸은 ``_unseen_ends.py`` 의 것이고, 주문만 답을
잃은 것으로 바꾼다. 여기서는 정정하고 취소하고 회수하는 칸을 더한다. 고치기 전의
소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/attach_money_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._attach_money <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ante.eventbus.events import OrderModifyEvent
from tests.unit import _unseen_ends as ends
from tests.unit._attach_ends import FAKES, dressed
from tests.unit._reservation_table import _cancelled
from tests.unit._revive_table import filled, ledger
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LOT,
    SYMBOL,
    signal,
    stop_limit,
    within,
)
from tests.unit._unanswered_rig import DAY, World

BEFORE, UNSEEN, SHOWN, USUAL = "붙기 전", "붙었으나 못 봄", "보임", "처음부터 추적됨"
STATES = (BEFORE, UNSEEN)
SHAPES = (*ends.SHAPES, *FAKES)
CUT_CELLS = [" / ".join(c) for c in product(SHAPES, ends.CUT_ENDS, ends.CUT_FILLS)]
CUT_CELLS = [f"{c} / {way}" for c, way in product(CUT_CELLS, ends.CUT_WAYS)]
REVISED_CELLS = [" / ".join(c) for c in product(SHAPES, ends.REVISED, ends.REVISIONS)]
TOLD, DIED = "실패를 들음", "실패를 듣지 못함"
FILLS = {"체결 없음": 0.0, "일부 체결": 4.0}
CLOSING_CELLS = [
    " / ".join(c)
    for c in product(
        ("국내 실전", "해외 실전, 근거 있음", "mock"),
        (*(f"{o} / {TOLD}" for o in ends.REVISED), f"limit buy / {DIED}"),
        ("정정하고 취소", "취소"),
        FILLS,
    )
]
"그 주문을 정정하고(또는 하지 않고) 취소한 뒤 회수하고 이튿날까지 가는 칸."
type Place = Callable[..., Awaitable[None]]


def placing(state: str, office: bool = True) -> Place:
    """그 상태까지 간 주문 하나를 만드는 함수. ``office`` 면 조직번호를 안다.

    국내의 정정은 접수의 답이 준 그 번호를 쓴다. 답을 잃었거나 다시 띄우면 모른다."""

    async def place(
        at: World,
        kind: Any,
        side: str,
        *,
        tracked: bool = False,
        size: float = LOT,
        died: bool = False,
    ) -> None:
        if tracked and size != LOT:
            await at.desk.give(signal(kind, side, size))
            return
        at.hands.clock.advance(DAY)
        order = stop_limit(side) if kind == "stop_limit" else signal(kind, side, size)
        at.exchange.losing = state != USUAL and not tracked
        if died and at.exchange.losing:
            at.exchange.losing = False
            await _cancelled(at, kind, True, dead=True)
            [left] = at.desk.tracker.submissions.left(ACCOUNT)
            at.order_id = left.order_id
        else:
            [at.order_id] = await at.desk.give(order)
        at.exchange.losing = False
        at.number = list(at.exchange.orders)[-1]
        at.sent_on = str(at.exchange.row_of(at.number)["ord_dt"])
        at.exchange.row_of(at.number)["cncl_yn"] = "N"
        broker: Any = at.desk.broker
        broker._krx_fwdg_orgno_cache.clear()
        if office:
            broker._cache_krx_fwdg_orgno(at.number, "00950")
        if state == UNSEEN and not tracked:
            await _unread(at)

    return place


async def _unread(at: World) -> None:
    """그 행으로 붙은 폴이 반영하지 못하고 끝난다."""
    poller: Any = at.desk.poller
    take = poller._take

    async def broken(rows: Any, *given: Any) -> Any:
        if rows:
            raise OSError("disk I/O error")
        return await take(rows, *given)

    poller._take = broken
    await at.poll()
    poller._take = take


async def closing(at: World, cell: str, state: str, office: bool) -> dict[str, Any]:
    """정정하고 취소하고 회수한 뒤의 때마다의 예약과 가용과 장부와, 나간 요청."""
    shape, order, told, change, fill = cell.split(" / ")
    kind, side = order.split(" ")
    ends._dress(at, shape)
    await placing(state, office)(at, kind, side, died=told == DIED)
    ends._dress(at, shape)
    desk = at.desk
    if state in (BEFORE, UNSEEN):
        at.exchange.hidden = {at.number}
    await at.poll()
    seen: list[Any] = []
    at.exchange.sent.clear()

    async def note() -> None:
        held = desk.reserved().get(at.order_id, 0.0)
        unknown = desk.tracker.known_doubt(ACCOUNT, SYMBOL) is not None
        seen.append([round(held), round(desk.available()), await filled(at), unknown])

    if change.startswith("정정"):
        await within(
            desk.bus.publish(
                OrderModifyEvent(
                    account_id=ACCOUNT,
                    bot_id=BOT,
                    strategy_id="s1",
                    order_id=at.order_id,
                    symbol=SYMBOL,
                    side=side,
                    quantity=LOT,
                    price=990.0,
                )
            )
        )
    revised = sum(b.get("RVSE_CNCL_DVSN_CD") == "01" for _, b in at.exchange.sent)
    if FILLS[fill]:
        at.exchange.fill(FILLS[fill], 985.0, at.number)
    await note()
    await ends._strategy(at)
    await note()
    for days in (0.0, 0.0, DAY, 0.0):
        if days:
            at.exchange.close()
        at.hands.clock.advance(days or 60.0)
        await at.poll()
        await desk.treasury._release_expired_reservations()
        await note()
    return {"revised": revised, "seen": seen}


async def cut_table(folder: Path, cells: list[str], state: str) -> dict[str, Any]:
    with dressed(), patch.object(ends, "place", placing(state)):
        return await ends.cut_table(folder, cells)


async def revised_table(
    folder: Path, cells: list[str], state: str, office: bool = True
) -> dict[str, Any]:
    with dressed(), patch.object(ends, "place", placing(state, office)):
        return await ends.revised_table(folder, cells)


async def closing_table(
    folder: Path, cells: list[str], state: str, office: bool = True
) -> dict[str, Any]:
    found = {}
    with dressed():
        for i, cell in enumerate(cells):
            async with ledger(folder, f"closing-{i}") as at:
                found[cell] = await closing(at, cell, state, office)
    return found


def _main(path: Path) -> None:
    found = {}
    for state in STATES:
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as folder:
            at = Path(folder)
            found[state] = {
                "cut": asyncio.run(cut_table(at, CUT_CELLS, state)),
                "revised": asyncio.run(revised_table(at, REVISED_CELLS, state)),
                "closing": asyncio.run(closing_table(at, CLOSING_CELLS, state)),
            }
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
