"""정지의 앞에 보낸 취소가 다음 회차에 드는 것을 고치기 전과 견주는 격자 (#3965 5b).

틀은 ``_sent_cancels`` 의 것이고 고치기 전의 소스에서도 돈다.
``fixtures/next_round_before.json`` 을 다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔
``PYTHONPATH`` 로 ``python -m tests.unit._next_round_table <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import product
from pathlib import Path

from tests.unit._halt_lanes import OK, REFUSED, Order
from tests.unit._sent_cancels import (
    DONE,
    KILL,
    OPEN,
    STOP,
    STRATEGY,
    SUSPEND,
    UNOPENED,
    Sent,
    SentCell,
    sent_cell,
)

ENDS = "ends"
HORIZON = 310.0
TAKEN = 330.0
LONG = 500.0
WIDE = (SUSPEND, KILL)
NEAR = (49.9, 50.1, 58.5, 59.3, 59.7, 59.9, 60.0, 60.05, 60.3, 60.9, 61.6)
"둘째 봇이 멈추는 때. 60초의 회차의 앞과 도중과 뒤이고, 처음 둘은 「방금」의 경계다."


@dataclass(frozen=True)
class Rounds:
    """한 칸. 봇0은 0초에 멈추고 봇1은 ``at`` 에 멈춘다."""

    mine: tuple[str, ...]
    "봇0의 주문의 취소의 답."
    other: int
    "봇1의 맡긴 주문의 수."
    at: float
    window: int = 3
    ends: int | None = None
    "90초에 다른 길로 끝나는 주문."
    after: tuple[tuple[float, str, int], ...] = ()
    "이어지는 정지."
    answer: str = OPEN
    stuck: bool = False
    "확인이 묻지 못하는 계좌."
    apart: float = 1.5
    "봇1의 전략의 취소가 끝나고 정지까지. 길면 확인이 먼저 끝나 정지가 만나지 않는다."

    @property
    def orders(self) -> list[Order]:
        third = [("L", OK, bot) for _, how, bot in self.after if how == STOP]
        return [
            *(("L", answer, 0) for answer in self.mine),
            *[("L", OK, 1)] * self.other,
            *third,
        ]

    @property
    def long(self) -> bool:
        return self.at in (205.0, 230.0)

    @property
    def halts(self) -> list[tuple[float, str, int]]:
        return [(0.0, STOP, 0), (self.at, STOP, 1), *self.after]

    @property
    def name(self) -> str:
        mine = f"{self.mine.count(OK)}+{self.mine.count(REFUSED)}"
        first = "" if not self.mine else self.mine[0][0]
        after = " ".join(f"{how}{bot}@{at:g}" for at, how, bot in self.after)
        return (
            f"{mine}{first} {self.other} | {self.at:g} | {self.window} | {self.ends} | "
            f"{after} | {self.answer}{' 묶임' if self.stuck else ''} | {self.apart:g}"
        )

    def covering(self, index: int) -> list[float]:
        """그 주문을 거두는 정지의 때."""
        bot = self.orders[index][2]
        return [at for at, how, whose in self.halts if how in WIDE or whose == bot]


def grid() -> Iterator[Rounds]:
    mixed = (REFUSED, OK, REFUSED)
    for window, at, apart in product((1, 2, 3), NEAR, (1.5, 9.0)):
        yield Rounds(mixed, 2, at, window, apart=apart)
        yield Rounds((OK,) * 4 + (REFUSED,), 2, at, window, ends=2, apart=apart)
        yield Rounds((OK, OK), 2, at + 57.0, window, apart=apart)
    for window, answer, stuck, apart in product(
        (1, 3), (UNOPENED, OPEN), (True, False), (1.5, 9.0)
    ):
        yield Rounds(mixed, 2, 58.5, window, answer=answer, stuck=stuck, apart=apart)
    for window, at, gap, apart in product(
        (1, 2, 3), (57.5, 59.8, 119.0), (0.4, 2.6), (1.5, 9.0)
    ):
        after = ((at + gap, STOP, 2), (at + 2 * gap, KILL, 0))
        yield Rounds(mixed, 2, at, window, after=after[:1], apart=apart)
        yield Rounds(mixed, 2, at, window, after=after[1:], apart=apart)
        yield Rounds(mixed, 2, at, window, after=after, apart=apart)
    for many, window, at in product((46, 80), (1, 2, 3), (118.5, 176.0)):
        yield Rounds((OK,) * many, 2, at, window)
        yield Rounds((OK,) * many, 2, at, window, apart=9.0)
    yield from taken()
    yield from long()


def long() -> Iterator[Rounds]:
    """만난 것이 더해지면 회차가 60초를 넘기거나 그 가까이 가는 계좌."""
    many = [(45, 16, 1), (48, 10, 1), (51, 4, 1), (36, 4, 1), (64, 16, 1)]
    for mine, met, window in [*many, (84, 16, 2), (98, 20, 2), (84, 16, 3)]:
        for at in (205.0, 230.0):
            yield Rounds((OK,) * mine, met, at, window)


def taken() -> Iterator[Rounds]:
    """증권사가 모두 취소했고 목록도 그렇게 답한다. 정지는 회차의 앞, 뒤, 한가운데다."""
    for count, window, after in product(
        (10, 30, 40, 50, 60, 80), (1, 2, 3), (-1.5, -0.4, 0.2, 30.0)
    ):
        at = 60.0 * (1 + sending(count, window) // 60) + 60.0 + after
        yield Rounds((), count, at, window, answer=DONE, apart=0.6)


def sending(count: int, window: int) -> float:
    """그 수의 취소를 잇달아 다 보내는 데 드는 때."""
    return 1.15 * ((count - 1) // window) + 0.1 * ((count - 1) % window + 1)


class Noted(dict[str, object]):
    """정지가 만나 적은 것의 수를 센다."""

    count = 0
    rounds: list[float]
    "회차가 시작한 때."

    def __setitem__(self, key: str, value: object) -> None:
        self.count += 1
        super().__setitem__(key, value)


async def play(path: Path, cell: Rounds) -> tuple[Sent, Noted]:
    """칸 하나. 고치기 전의 소스에는 적는 자리가 없어 세는 것이 0이다."""
    noted = Noted()

    def arrange(made: SentCell) -> None:
        made.desk.broker._rate_limit_per_window = cell.window
        if hasattr(made.desk.manager, "met"):
            made.desk.manager.met = noted
        noted.rounds = made.seen.rounds
        if cell.stuck:
            confirm = made.desk.gateway._confirm
            held = confirm.underway(made.bots[0].config.account_id)
            held.__enter__()
            made.kept.append(held)
        one = made._one

        async def turn(at: float, how: str, number: int) -> None:
            if how != ENDS:
                await one(at, how, number)
                return
            await made._until(at)
            await made.desk.tracker.mark_terminal(made.ids[number], "cancelled")

        made._one = turn  # type: ignore[method-assign]

    late = cell.apart + sending(cell.other, cell.window)
    plan = [*cell.halts, (round(cell.at - late, 2), STRATEGY, 1)]
    if cell.ends is not None:
        plan.append((200.0 if cell.at > 100.0 else 90.0, ENDS, cell.ends))
    seen = await sent_cell(
        path,
        sorted(plan),
        cell.orders,
        sure=False,
        answer=cell.answer,
        horizon=TAKEN if cell.answer == DONE else LONG if cell.long else HORIZON,
        back=1000.0,
        arrange=arrange,
    )
    return seen, noted


def again(seen: Sent) -> list[list[float]]:
    """주문마다 회차가 다시 낸 취소를 증권사에 넘긴 때."""
    found: list[list[float]] = [[] for _ in seen.times]
    for call in seen.calls:
        at, _, index, terms = call.split(" ", 3)
        if "'once': True" in terms:
            found[int(index)].append(float(at))
    return found


def told(seen: Sent) -> list[object]:
    """확인하지 못함으로 끝난 수, 물은 때, 나간 요청의 수, 열린 채 남은 주문의 수."""
    ends = [event for event in seen.events if "OrderCancelFailedEvent" in event]
    lost = sum("확인하지 못함" in event for event in ends)
    asked = [round(at, 1) for at in seen.asked]
    return [lost, asked, sum(map(len, seen.times)), seen.orders.count("open")]


def record(seen: Sent) -> str:
    """어댑터의 부름, 나간 때, 돌아온 때, 물은 때, 알림의 때와 제목의 지문."""
    told = [notice[:2] for notice in seen.notices]
    kept = [seen.calls, seen.times, seen.returned, seen.asked, told]
    text = json.dumps(kept, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def row(seen: Sent, noted: Noted) -> list[object]:
    """고정 자료의 한 줄. 끝은 회차가 시작한 때다."""
    return [record(seen), again(seen), told(seen), [round(t) for t in noted.rounds]]


async def measure(folder: Path, cells: list[Rounds]) -> dict[str, tuple[Sent, Noted]]:
    seen = {}
    for number, cell in enumerate(cells):
        seen[cell.name] = await play(folder / f"{number}.db", cell)
        for made in folder.glob(f"{number}.db*"):
            made.unlink()
    return seen


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as made:
        found = asyncio.run(measure(Path(made), list(grid())))
    rows = [
        f"{json.dumps(name, ensure_ascii=False)}: "
        f"{json.dumps(row(seen, noted), separators=(',', ':'))}"
        for name, (seen, noted) in found.items()
    ]
    Path(sys.argv[1]).write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")
