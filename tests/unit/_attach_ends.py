"""답을 잃은 매수의 행이 늦게 보이거나 보이지 않는 동안의 끝의 길 전부의 표 (#3945).

걷는 법과 때와 어댑터의 꼴은 ``_unseen_ends.py`` 의 것이다. 그 주문은 번호를 받지
못했고, 조건이 같은 다른 주문의 행이 먼저 보이는 칸을 더한다. 고치기 전의 소스에서도
돌아서 새 이름을 쓰지 않는다.

``fixtures/attach_ends_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._attach_ends <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ante.broker.mock import MockBrokerAdapter
from ante.broker.test import TestBrokerAdapter
from tests.unit import _unseen_ends as ends
from tests.unit._revive_table import ledger
from tests.unit._stop_limit_rig import BOT, signal
from tests.unit._unanswered_rig import DAY, World
from tests.unit._unseen_ends import (
    ENDS,
    FACTS,
    NEVER,
    NEXT_DAY,
    SAME_DAY,
    SHAPES,
    WHENS,
    Seen,
    packed,
    unpacked,
)

ALONE, TRACKED, TWIN = "혼자", "추적된 같은 주문의 행", "답을 잃은 같은 주문의 행"
FAKES = {"mock": MockBrokerAdapter, "test": TestBrokerAdapter}
"폴이 그 타입의 실제 어댑터에게 묻는 꼴. 내역은 가짜 증권사의 것이다."
CELLS = [
    " / ".join(c) for c in product((ALONE,), (*SHAPES, *FAKES), FACTS, ENDS, WHENS)
]
CELLS += [
    " / ".join(c)
    for c in product(
        (TRACKED, TWIN),
        ("국내 실전", "해외 실전, 근거 있음"),
        ("없는 주문", "열림", "일부 체결"),
        ENDS,
        (NEVER, SAME_DAY, NEXT_DAY),
    )
]

__all__ = ["CELLS", "FAKES", "dressed", "packed", "table", "unpacked"]


@contextmanager
def dressed() -> Iterator[None]:
    """어댑터의 꼴에 ``mock`` 과 ``test`` 를 더한다. 다시 띄운 뒤에도 같은 꼴이다."""
    dress, reboot = ends._dress, ends._reboot
    worn: dict[int, str] = {}

    def wear(at: World, shape: str) -> None:
        worn[id(at)] = shape
        if shape not in FAKES:
            dress(at, shape)
            return
        poller: Any = at.desk.poller
        real, fake = poller._broker, FAKES[shape]({})
        for name in ("get_order_history", "get_positions", "tell_incomplete_list"):
            setattr(fake, name, getattr(real, name))
        fake.ask_living_orders = real.ask_living_orders
        poller._broker = fake

    async def again(at: World) -> None:
        await reboot(at)
        wear(at, worn[id(at)])

    with patch.object(ends, "_dress", wear), patch.object(ends, "_reboot", again):
        yield


async def walked(at: World, cell: str) -> dict[str, Any]:
    """그 칸을 끝까지 걷는다. 두 주문의 체결과 예약의 합도 적는다."""
    beside, rest = cell.split(" / ", 1)
    other: list[str] = []
    real_seen = ends._seen

    async def lost(at: World, kind: Any, side: str) -> None:
        at.hands.clock.advance(DAY)
        at.repeat()
        at.exchange.losing = True
        [at.order_id] = await at.desk.give(signal(kind, side))
        at.number = list(at.exchange.orders)[-1]
        at.sent_on = str(at.exchange.row_of(at.number)["ord_dt"])
        at.exchange.row_of(at.number)["cncl_yn"] = "N"
        if beside != ALONE:
            at.hands.clock.advance(1.0)
            at.exchange.losing = beside == TWIN
            other.extend(await at.desk.give(signal(kind, side)))
            number = list(at.exchange.orders)[-1]
            at.exchange.row_of(number)["cncl_yn"] = "N"
            at.exchange.fill(4.0, 995.0, number)
        at.exchange.losing = False

    async def seen(at: World) -> Seen:
        both = [at.order_id, *other]
        found = await real_seen(at)
        rows = await at.desk.db.fetch_all(
            "SELECT order_id, SUM(quantity) AS n FROM trades WHERE status = 'filled'"
            " AND order_id IN (SELECT value FROM json_each(?)) GROUP BY order_id",
            (json.dumps(both),),
        )
        held = at.desk.treasury.get_reservations(BOT)
        found["whole"] = sum(float(row["n"]) for row in rows)
        found["orders"] = len(rows)
        found["held"] = round(sum(held.get(i, 0.0) for i in both), 4)
        return found

    seams = patch.object(ends, "place", lost), patch.object(ends, "_seen", seen)
    with dressed(), seams[0], seams[1]:
        return await ends.walked(at, rest)


async def table(folder: Path, cells: list[str]) -> dict[str, Any]:
    found = {}
    for i, cell in enumerate(cells):
        async with ledger(folder, str(i)) as at:
            found[cell] = await walked(at, cell)
    return found


def _main(path: Path) -> None:
    with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as folder:
        found = packed(asyncio.run(table(Path(folder), CELLS)))
    path.write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
