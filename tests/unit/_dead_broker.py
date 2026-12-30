"""조회의 실패로 열린 차단기에서 시작한 정지의 때와 요청을 재는 표의 틀 (#4010).

정지의 길과 시계와 가짜 증권사는 ``_halt_lanes.py`` 의 것이다. 고치기 전의 소스에서도
돌아서 새 이름을 쓰지 않는다. ``fixtures/dead_broker_before.json`` 을 다시 뜨려면 고치기
전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._dead_broker <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from itertools import product
from pathlib import Path

from tests.unit._halt_lanes import (
    CLOSED,
    CUT,
    LOST,
    OK,
    REFUSED,
    SILENT,
    WAYS,
    Order,
    Seen,
    halted,
)

BEFORE = Path(__file__).parents[1] / "fixtures" / "dead_broker_before.json"
ORDERS: dict[str, list[Order]] = {
    "서른, 성공": [("L", OK, 0)] * 30,
    "두 봇, 성공": [("L", OK, 0)] * 3 + [("L", OK, 1)] * 3,
    "섞임, 성공": [("S", OK, 0), ("L", OK, 0)] * 3,
    "하나 거부": [("L", REFUSED, 0), ("L", OK, 0)],
    "서른, 답 없음": [("L", SILENT, 0)] * 30,
    "서른, 세지 않는 끊김": [("L", LOST, 0)] * 30,
    "다섯, 끊김": [("L", CUT, 0)] * 5,
    "두 봇, 답 없음": [("L", SILENT, 0)] * 3 + [("L", SILENT, 1)] * 3,
    "섞임, 지정가만 답 없음": [("L", SILENT, 0), ("S", OK, 0)] * 3,
    "섞임, 답 없음": [("L", SILENT, 0), ("S", SILENT, 0)] * 2,
}
ALIVE = tuple(name for name in ORDERS if name.endswith("성공"))
STATES = (0.0, 40.0, CLOSED)
CELLS = [
    f"{how} | {breaker} | {orders}"
    for how, breaker, orders in product(WAYS, STATES, ORDERS)
]


async def measured(folder: Path, cell: str) -> Seen:
    how, breaker, orders = cell.split(" | ")
    path = folder / f"{CELLS.index(cell)}.db"
    state = None if breaker == "None" else float(breaker)
    try:
        return await halted(path, how, ORDERS[orders], breaker=state)
    finally:
        for made in folder.glob(f"{path.stem}.db*"):
            made.unlink()


async def _write(target: Path) -> None:
    rows = []
    with tempfile.TemporaryDirectory() as made:
        for cell in CELLS:
            seen = await measured(Path(made), cell)
            row = [seen.ended, len(seen.sent), seen.first, seen.done]
            text = json.dumps(row, separators=(",", ":"))
            rows.append(f"{json.dumps(cell, ensure_ascii=False)}: {text}")
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
