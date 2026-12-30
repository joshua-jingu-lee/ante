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
    BUSY,
    CLOSED,
    CUT,
    HALF,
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
    "여섯 거부": [("L", REFUSED, 0)] * 6,
    "다섯, 답 없음": [("L", SILENT, 0)] * 5,
    "서른, 답 없음": [("L", SILENT, 0)] * 30,
    "서른, 세지 않는 끊김": [("L", LOST, 0)] * 30,
    "다섯, 끊김": [("L", CUT, 0)] * 5,
    "두 봇, 답 없음": [("L", SILENT, 0)] * 3 + [("L", SILENT, 1)] * 3,
    "섞임, 지정가만 답 없음": [("L", SILENT, 0), ("S", OK, 0)] * 3,
    "섞임, 답 없음": [("L", SILENT, 0), ("S", SILENT, 0)] * 2,
}
ALIVE = tuple(name for name in ORDERS if name.endswith("성공"))
STATES = (0.0, 40.0, CLOSED)
GONE_FIRST: dict[str, list[Order]] = {
    f"끝난 {name} 뒤의 산 주문": [*gone, ("L", OK, 0)]
    for name, gone in (
        ("여덟", [("L", REFUSED, 0)] * 8),
        ("서른", [("L", REFUSED, 0)] * 30),
        ("섞인 여덟", [("L", REFUSED, 0), ("S", REFUSED, 0)] * 4),
        ("두 봇의 스물", [("L", REFUSED, 0)] * 10 + [("L", REFUSED, 1)] * 10),
    )
}
"거부될 취소가 앞에 많고 받아들여질 취소가 맨 뒤인 줄."
GONE_FIRST["끝난 섞인 서른 뒤의 산 주문 둘"] = [
    *([("L", REFUSED, 0), ("S", REFUSED, 0)] * 15),
    ("S", OK, 0),
    ("L", OK, 0),
]
MORE_GONE = {
    f"끝난 {count} 뒤의 산 주문": [("L", REFUSED, 0)] * count + [("L", OK, 0)]
    for count in (20, 30, 45)
}
MORE_AGES = tuple(map(float, range(45, 56)))
"앞에 선 끝난 주문의 수에 따라 늦음이 자라는지 보는 줄과 나이. 봇의 정지만 잰다."
GONE_AGES = (0.0, 40.0, 48.0, 50.0, 51.0, 52.0, 53.0, 55.0, 58.0)
"회복을 만나지 않는 나이와, 줄이 도는 동안 회복을 만나는 나이."
LAG = 6.0
"거부될 취소 서른이 요청의 창의 자리를 써서 줄이 늦어지는 초의 상한."
LAGGED = sorted(
    {*GONE_AGES, 2.0, 4.0, 6.0, 42.0, 44.0, 46.0, *map(float, range(48, 65))}
)
"고치기 전에는 그만큼 늦게 시작한 나이도 잰다."
HURRIED: dict[str, list[Order]] = {
    "일시의 거부 하나": [("L", BUSY, 0)],
    "일시의 거부 셋과 산 주문": [("L", BUSY, 0)] * 3 + [("L", OK, 0)],
}
"첫 요청만 일시의 코드로 거부되는 취소."
ORDERS |= GONE_FIRST | HURRIED
GROWN = ORDERS | MORE_GONE
WAIT = 10.0
"답 없는 요청 하나의 기다림."
AGES = (0.0, 20.0, 31.0, 35.0, 38.0, 42.0, 45.0, 48.0, 49.5, 52.0, 55.0, 58.0, 59.5)
"정지할 때의 차단기의 나이. 회복이 정지의 도중에 오는 때를 촘촘히 본다."
STUCK = (
    "하나 거부",
    "여섯 거부",
    "다섯, 답 없음",
    "서른, 답 없음",
    "서른, 세지 않는 끊김",
    "두 봇, 답 없음",
    "섞임, 답 없음",
)
SHIFTED = sorted({age + late for age in AGES for late in (0.0, WAIT)})
"고치기 전에는 저마다의 나이와, 요청 하나의 기다림만큼 늦게 시작한 나이를 잰다."

EDGE_WAYS, EDGE_ORDERS = ("stop", "delete"), "서른, 답 없음"
EDGES = tuple(float(age) for age in range(36, 60))
"기한을 처음 넘기는 나이를 찾는 1초의 격자."


def named(how: str, breaker: float | None, orders: str) -> str:
    return f"{how} | {'닫힘' if breaker is None else f'{breaker:g}'} | {orders}"


CELLS = list(
    dict.fromkeys(
        named(*cell)
        for cell in (
            *product(WAYS, (*STATES, 30.0, 55.0), ORDERS),
            *product(WAYS, SHIFTED, STUCK),
            *product(EDGE_WAYS, EDGES, (EDGE_ORDERS,)),
            *product(WAYS, LAGGED, GONE_FIRST),
            *product(("stop",), MORE_AGES, MORE_GONE),
        )
    )
)


async def measured(folder: Path, cell: str) -> Seen:
    how, breaker, orders = cell.split(" | ")
    path = folder / f"{CELLS.index(cell)}.db"
    state: float | str | None = CLOSED
    if breaker != "닫힘":
        state = HALF if float(breaker) >= 60.0 else float(breaker)
    try:
        return await halted(path, how, GROWN[orders], breaker=state)
    finally:
        for made in folder.glob(f"{path.stem}.db*"):
            made.unlink()


async def _write(target: Path) -> None:
    rows = []
    with tempfile.TemporaryDirectory() as made:
        for cell in CELLS:
            seen = await measured(Path(made), cell)
            row = [seen.ended, len(seen.sent), seen.overran, seen.done]
            text = json.dumps(row, separators=(",", ":"))
            rows.append(f"{json.dumps(cell, ensure_ascii=False)}: {text}")
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
