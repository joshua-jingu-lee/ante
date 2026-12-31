"""해외의 취소를 여는 변경이 다른 증권사의 취소를 바꾸지 않음을 견주는 표 (#3965 5c).

증권사 타입 셋과 ``once`` 와 응답의 격자에서 나간 바디, 쉰 시간, 차단기의 값, 오류의
글, 양보의 수를 뜨고, 다른 끝마다 하나씩 실제 게이트웨이에 흘려 이벤트를 뜬다. 고치기
전의 소스에서도 돌아서 새 이름을 쓰지 않는다. ``fixtures/kept_cancels_before.json`` 은
고치기 전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._kept_cancels <낼 파일>`` 을 돌려 뜬다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Iterator
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ante.broker.mock import MockBrokerAdapter
from ante.broker.models import StopLimitTerms
from ante.broker.test import TestBrokerAdapter
from tests.unit._breaker_matrix import AnyWire, answers, ready
from tests.unit._confirm_rig import confirms
from tests.unit._ending_rig import Cuts
from tests.unit._kis_wire import ACCEPTED

BEFORE = Path(__file__).parents[1] / "fixtures" / "kept_cancels_before.json"
NUMBER = "0000000001"
KINDS = ("kis-domestic", "kis-domestic 모의투자", "mock", "test")
STATES = ("모르는 번호", "submitted", "cancelled", "filled")
"``mock`` 과 ``test`` 가 아는 주문의 상태."
TERMS = {"지정가": None, "스톱지정가": StopLimitTerms(1000.0, 990.0)}

type Cell = tuple[str, str, bool, str]
"증권사 타입, 주문의 유형, ``once`` , 증권사의 답이나 주문의 상태."


REPLIES: dict[str, Any] = {"200/accepted": ACCEPTED, **answers()}


def cells() -> Iterator[Cell]:
    for kind, terms, once in product(KINDS, TERMS, (False, True)):
        shapes = REPLIES if kind.startswith("kis") else STATES
        yield from ((kind, terms, once, shape) for shape in shapes)


def _made(cell: Cell, waits: list[float]) -> tuple[Any, AnyWire]:
    """그 칸의 어댑터와 그것이 보낸 요청."""
    kind, _, _, shape = cell
    wire = AnyWire()
    if not kind.startswith("kis"):
        build: Any = MockBrokerAdapter if kind == "mock" else TestBrokerAdapter
        broker = build({})
        if shape != STATES[0]:
            broker._orders[NUMBER] = SimpleNamespace(status=shape)
        return broker, wire
    wire.script = [REPLIES[shape]]
    broker = ready(wire, is_paper=kind != KINDS[0])

    async def wait(attempt: int, *_: Any) -> None:
        waits.append(2.0**attempt)

    broker._retry_handler.wait_and_log = wait
    return broker, wire


def _breaker(broker: Any) -> list[Any]:
    held = getattr(broker, "circuit_breaker", None)
    if held is None:
        return []
    return [held._state, held.failure_count, held._order_failed_at is not None]


async def end(cell: Cell) -> list[Any]:
    """[나간 바디, 쉰 초, 차단기, 끝, 코드, 상태, 글, 양보]."""
    waits: list[float] = []
    broker, wire = _made(cell, waits)
    cuts, shown = Cuts(), []

    async def run(_: object) -> None:
        given = {"stop_limit": TERMS[cell[1]], "once": cell[2]}
        shown.append(await broker.cancel_order(NUMBER, **given))

    try:
        await cuts.wrap(run)(None)
        told = [repr(shown[0]), "", 0, ""]
    except Exception as error:
        code = getattr(error, "error_code", "")
        told = [
            type(error).__name__,
            code,
            getattr(error, "status_code", 0),
            str(error),
        ]
    sent = [json.dumps(one) for one in wire.sent]
    return [sent, sum(waits), _breaker(broker), *told, cuts.count]


async def events(path: Path, wanted: list[Cell]) -> dict[str, list[Any]]:
    """실제 게이트웨이와 추적기와 자금에 흘린 취소의 끝과, 그 뒤까지 나간 요청의 수."""
    found = {}
    async with confirms(path) as made:
        for cell in wanted:
            waits: list[float] = []
            made.stack.broker, wire = _made(cell, waits)
            broker: Any = made.stack.broker
            made.stack.accounts.get_broker.return_value = broker
            order_id, number = await made.open()
            if orders := getattr(broker, "_orders", None):
                orders[number] = orders.pop(NUMBER)
            made.ends.clear()
            cuts = Cuts()
            handled = cuts.wrap(made.gateway._on_order_cancel)
            await asyncio.wait_for(handled(made.request(order_id, retry=cell[2])), 10.0)
            await made.rest()
            ends = [
                [type(e).__name__, getattr(e, "error_message", "")] for e in made.ends
            ]
            left = made.reserved(order_id) > 0
            status = await made.status(order_id)
            row = [ends, status, left, len(wire.sent), sum(waits), cuts.count]
            found[name(cell)] = json.loads(json.dumps(row).replace(order_id, "주문"))
            if left:
                await made.tracker._db.execute(
                    "UPDATE order_tracker SET status = 'cancelled' WHERE order_id = ?",
                    (order_id,),
                )
                made.tracker._open_cache.clear()
    return found


def name(cell: Cell) -> str:
    kind, terms, once, shape = cell
    return f"{kind} / {terms} / {'한 번' if once else '되풀이'} / {shape}"


async def table() -> dict[str, list[Any]]:
    """칸마다의 끝."""
    return {name(cell): await end(cell) for cell in cells()}


def first_of_each(found: dict[str, list[Any]]) -> list[Cell]:
    """타입마다 다른 끝의 처음의 칸. 바디나 거래 코드가 다르면 다른 끝이다."""
    seen: dict[str, Cell] = {}
    for cell in cells():
        seen.setdefault(cell[0] + json.dumps(found[name(cell)]), cell)
    return list(seen.values())


def pack(found: dict[str, list[Any]], told: dict[str, list[Any]]) -> str:
    """같은 바디와 같은 끝은 한 번만 적고 번호로 가리킨다."""
    bodies: dict[str, int] = {}
    ends: dict[str, int] = {}
    rows = []
    for sent, *rest in found.values():
        places = [bodies.setdefault(body, len(bodies)) for body in sent]
        text = json.dumps([places, *rest], ensure_ascii=False)
        rows.append(ends.setdefault(text, len(ends)))
    lines = [
        f"{json.dumps(cell, ensure_ascii=False)}: {json.dumps(row, ensure_ascii=False)}"
        for cell, row in told.items()
    ]
    return (
        '{"bodies": '
        + json.dumps(list(bodies), indent=0)
        + ',\n"ends": [\n'
        + ",\n".join(ends)
        + f'\n],\n"cells": {json.dumps(rows)},\n"events": {{\n'
        + ",\n".join(lines)
        + "\n}}\n"
    )


def unpack(text: str) -> tuple[dict[str, list[Any]], dict[str, list[Any]]]:
    """(칸마다의 끝, 흘린 칸마다의 이벤트)."""
    raw = json.loads(text)
    found = {}
    for cell, place in zip(cells(), raw["cells"], strict=True):
        sent, *rest = raw["ends"][place]
        found[name(cell)] = [[raw["bodies"][one] for one in sent], *rest]
    return found, raw["events"]


async def _write(path: Path) -> None:
    found = await table()
    with tempfile.TemporaryDirectory() as folder:
        told = await events(Path(folder) / "a.db", first_of_each(found))
    path.write_text(pack(found, told), encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
