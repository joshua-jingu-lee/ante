"""전략의 취소의 줄이 회차의 때를 가로지르는 칸을 고치기 전과 견주는 격자 (#3965 5b).

정지는 그 줄이 끝나기 앞에 온다. 증권사는 줄의 주문을 모두 취소한다. 고치기 전의
소스에서도 돈다: ``fixtures/crossing_before.json`` 은 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._crossing_table <낼 파일>`` 을 돌려 뜬다.
뒤에 ``ends`` 를 붙이면 ``fixtures/crossing_ends_before.json`` 을 낸다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

from ante.eventbus.events import OrderCancelledEvent
from tests.unit._halt_lanes import OK
from tests.unit._next_round_table import Noted, again, sending, told
from tests.unit._sent_cancels import (
    DONE,
    KILL,
    OPEN,
    STOP,
    STRATEGY,
    Sent,
    SentCell,
    sent_cell,
)

SIZES = (25, 40, 50, 92, 138, 200)
TICK = 180.0
"줄이 가로지르는 회차의 때."
type Row = dict[str, Any]


@dataclass(frozen=True)
class Crossing:
    """한 칸. 봇0의 전략이 ``size`` 건을 취소하고, 그 줄의 ``part`` 가 회차의 앞이다."""

    window: int
    size: int
    part: float
    halt: float
    "정지가 오는 때: 줄의 시작부터 회차의 때까지의 몫. 1을 넘으면 회차의 뒤다."
    others: int = 0
    "봇1의 주문. 회차의 앞에 정지가 만났고 증권사는 아직 취소하지 않았다."

    @property
    def name(self) -> str:
        return (
            f"한도 {self.window} | {self.size} | 앞 {self.part:g} | "
            f"정지 {self.halt:g} | 다른 봇 {self.others}"
        )

    @property
    def plan(self) -> list[tuple[float, str, int]]:
        ahead = self.part * sending(self.size, self.window)
        begin = round(TICK - ahead, 2)
        turns = [
            (begin, STRATEGY, 0),
            (round(begin + self.halt * ahead + 0.5, 2), STOP, 0),
        ]
        if self.others:
            first = round(TICK - 14.0 - sending(self.others, self.window), 2)
            turns += [(first, STRATEGY, 1), (TICK - 13.5, STOP, 1)]
        return sorted(turns)


def grid(wide: bool = False) -> Iterator[Crossing]:
    """확인이 열리는 한도 3은 모두, 1과 2는 ``wide`` 가 아니면 줄의 앞쪽만 낸다."""
    for window, size in product((1, 2, 3), SIZES):
        every = wide or window == 3
        parts = (0.3, 0.6, 0.95) if every else (0.3,)
        for part, halt in product(parts, (0.0, 0.6)):
            if sending(size, window) * part < 115.0:
                yield Crossing(window, size, part, halt)
        for others, part in product((3, 10, 25), (0.1, 0.6) if every else (0.1,)):
            if size + others * window <= 225 and size <= 92 * window:
                yield Crossing(window, size, part, 0.6, others * window)


async def play(path: Path, cell: Crossing) -> Row:
    """칸 하나의 기록."""
    noted = Noted()
    kept: list[SentCell] = []

    def arrange(made: SentCell) -> None:
        kept.append(made)
        made.desk.broker._rate_limit_per_window = cell.window
        if hasattr(made.desk.manager, "met"):
            made.desk.manager.met = noted
        take_line(made, cell.size)

    seen = await sent_cell(
        path,
        cell.plan,
        [*[("L", OK, 0)] * cell.size, *[("L", OK, 1)] * cell.others],
        sure=False,
        answer=OPEN if cell.others else DONE,
        horizon=TICK + 250.0,
        back=1000.0,
        arrange=arrange,
    )
    assert all(seen.times), cell.name
    return row(seen, cell.size, kept[0].seen.rounds, noted.count)


def unsure(seen: Sent) -> list[str]:
    """확인하지 못함으로 끝난 이벤트."""
    ends = [event for event in seen.events if "OrderCancelFailedEvent" in event]
    return [event for event in ends if "확인하지 못함" in event]


LINE, OTHERS = 165, 74


async def ends(path: Path) -> tuple[list[float], Sent, list[float]]:
    """회차가 60초를 넘는 한 칸의 (줄의 주문마다 취소됨의 때, 기록, 회차의 때).

    한도 3이다. 줄의 주문은 증권사가 모두 취소하고 다른 두 봇의 것은 아니다.
    """
    closed: dict[int, float] = {}
    kept: list[SentCell] = []

    def arrange(made: SentCell) -> None:
        kept.append(made)
        take_line(made, LINE)
        made.desk.bus.subscribe(
            OrderCancelledEvent,
            lambda e: closed.setdefault(made.ids.index(e.order_id), made.now()),
            priority=1001,
        )

    half = OTHERS // 2
    seen = await sent_cell(
        path,
        [
            (106.72, STRATEGY, 0),
            (113.53, STRATEGY, 2),
            (114.41, KILL, 0),
            (122.15, STRATEGY, 1),
        ],
        [("L", OK, bot) for bot, n in enumerate((LINE, half, half)) for _ in range(n)],
        sure=False,
        answer=OPEN,
        horizon=600.0,
        back=1000.0,
        arrange=arrange,
    )
    return [closed[n] for n in range(LINE)], seen, kept[0].seen.rounds


def take_line(made: SentCell, size: int) -> None:
    """증권사의 목록에서 앞의 ``size`` 건은 취소된 것으로 답한다."""
    ask = made.desk.broker.cancel_ends

    async def listed(since: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = await ask(since)
        line = set(made.numbers[:size])
        for row in rows:
            if row["order_id"] in line:
                row["cancelled_by"] = {f"C{row['order_id']}"}
        return rows

    made.desk.broker.cancel_ends = listed


def row(seen: Sent, size: int, rounds: list[float], met: int) -> Row:
    """``거짓`` 은 증권사가 취소한 줄의 주문이 확인하지 못함으로 끝난 수다."""
    _, _, requests, left = told(seen)  # type: ignore[misc]
    return {
        "만남": met,
        "거짓": sum(f"'주문{n}'" in e for e in unsure(seen) for n in range(size)),
        "열림": left,
        "예약": round(seen.reserved),
        "회차": [round(at) for at in rounds],
        "다시": again(seen),
        "요청": requests,
        "첫": [times[0] for times in seen.times],
        "답": seen.returned,
    }


def broken(before: Row, now: Row) -> dict[str, object]:
    """고치기 전보다 나빠진 것."""
    found: dict[str, object] = {}
    for kind in ("거짓", "열림", "예약"):
        if now[kind] > before[kind]:
            found[kind] = (before[kind], now[kind])
    if now["회차"] != before["회차"]:
        found["회차"] = (before["회차"], now["회차"])
    late = [
        (index, was, mine)
        for index, (was, mine) in enumerate(
            zip(before["다시"], now["다시"], strict=True)
        )
        if len(mine) < len(was)
        or any(b > a + 0.15 for a, b in zip(was, mine, strict=False))
    ]
    if late:
        found["늦음"] = late
    starts = now["회차"]
    twice = [
        index
        for index, times in enumerate(now["다시"])
        if len({sum(at >= t - 0.5 for t in starts) for at in times}) < len(times)
    ]
    if twice:
        found["두 번"] = twice
    return found


async def measure(folder: Path, cells: list[Crossing]) -> dict[str, Row]:
    seen = {}
    for number, cell in enumerate(cells):
        seen[cell.name] = await play(folder / f"{number}.db", cell)
        for made in folder.glob(f"{number}.db*"):
            made.unlink()
    return seen


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    if sys.argv[2:] == ["ends"]:
        with tempfile.TemporaryDirectory() as made:
            times, _, starts = asyncio.run(ends(Path(made) / "a.db"))
        text = json.dumps({"닫힘": times, "회차": [round(at) for at in starts]})
        Path(sys.argv[1]).write_text(text + "\n", encoding="utf-8")
        sys.exit()
    with tempfile.TemporaryDirectory() as made:
        found = asyncio.run(measure(Path(made), list(grid(len(sys.argv) > 2))))
    lines = [
        f"{json.dumps(name, ensure_ascii=False)}: "
        f"{json.dumps(line, ensure_ascii=False, separators=(',', ':'))}"
        for name, line in found.items()
    ]
    Path(sys.argv[1]).write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")
