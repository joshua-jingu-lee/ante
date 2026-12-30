"""열린 차단기에 온 요청들의 끝을 고치기 전과 견주는 표의 틀 (#4010).

앞의 실패들을 실제 요청으로 쌓고, 때를 옮기고, 요청 하나와 뒤이은 요청들을 보낸다.
저마다 보낸 수와 오류와 그 뒤의 차단기의 값을 뜨고, 끝에 차단기의 전이를 뜬다. 고치기
전의 소스에서도 돌아서 새 이름을 쓰지 않는다. ``fixtures/breaker_entry_before.json`` 을
다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._breaker_entry <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

import aiohttp

from ante.broker.exceptions import BrokerError
from ante.broker.kis import KISDomesticAdapter
from ante.broker.models import StopLimitTerms
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit._breaker_matrix import MODEL, AnyWire, ready
from tests.unit._kis_wire import ACCEPTED, refused
from tests.unit._stop_limit_rig import TEN
from tests.unit.test_kis_order_outcome_unknown import _status

BEFORE = Path(__file__).parents[1] / "fixtures" / "breaker_entry_before.json"
RECOVERY, GAP = 60.0, 30.0
TERMS = StopLimitTerms(1000.0, 990.0)
type Call = Callable[[KISDomesticAdapter], Awaitable[Any]]
BUY, SELL, SELL_STOP = "매수", "매도", "스톱지정가 매도"
CANCEL, ONCE = "취소", "한 번만 보내는 취소"
STOP_CANCEL, STOP_ONCE = "스톱지정가의 취소", "한 번만 보내는 스톱지정가의 취소"
MODIFY, QUERY = "정정", "조회"
CALLS: dict[str, Call] = {
    BUY: lambda a: a.place_order("005930", "buy", 1.0, "limit", 1000.0),
    SELL: lambda a: a.place_order("005930", "sell", 1.0),
    SELL_STOP: lambda a: a.place_order(
        "005930", "sell", 1.0, "stop_limit", 1000.0, 990.0
    ),
    CANCEL: lambda a: a.cancel_order("777"),
    ONCE: lambda a: a.cancel_order("777", once=True),
    STOP_CANCEL: lambda a: a.cancel_order("777", stop_limit=TERMS),
    STOP_ONCE: lambda a: a.cancel_order("777", stop_limit=TERMS, once=True),
    MODIFY: lambda a: a.modify_order("777", price=900.0),
    QUERY: lambda a: a.get_current_price("005930"),
}
OPENED = "Circuit breaker OPEN"
PASSING = (SELL, SELL_STOP, CANCEL, ONCE)
"조회의 실패만으로 열린 차단기를 지나가는 요청."
OK, DOWN, LATE, RESET = "성공", "500", "시간 초과", "연결의 끊김"
GATE, CUT, PART = "504", "답의 앞의 끊김", "본문의 끊김"
GARBLED, MOVED, CODELESS = "해석하지 못한 200", "3xx", "결과 코드 없는 200"
BUSY, LIMITED, GONE = "일시의 거부", "429", "분명한 거부"
TOKEN, TOKEN_LATER = "입구의 토큰의 실패", "보내기 직전의 토큰의 실패"
ANSWERS: dict[str, Callable[[], Any]] = {
    OK: ACCEPTED,
    DOWN: _status(500),
    LATE: TimeoutError,
    RESET: ConnectionResetError,
    GATE: _status(504),
    CUT: aiohttp.ServerDisconnectedError,
    PART: aiohttp.ClientPayloadError,
    GARBLED: _status(200, "<html>"),
    MOVED: _status(307),
    CODELESS: _status(200, "{}"),
    BUSY: refused("EGW00201"),
    LIMITED: _status(429),
    GONE: refused(MODEL),
    TOKEN: ACCEPTED,
    TOKEN_LATER: ACCEPTED,
}
COUNTED = {DOWN, LATE, RESET, CODELESS, BUSY, LIMITED}
"스펙의 표가 센다고 한 답."
ANSWERED = {OK, BUSY, LIMITED, GONE}
"증권사가 답한 것. 이 밖의 실패는 지나간 요청이면 모두 때를 적는다."
TELLING = {BUY, SELL, SELL_STOP, CANCEL, MODIFY}
"센다고 한 실패가 때를 적는 요청. 한 번만 보내는 취소와 스톱지정가의 취소는 없다."


class Told:
    """주문의 길이 마지막으로 실패한 때를 스펙의 표대로 따로 셈한 것."""

    def __init__(self) -> None:
        self.now = 0.0
        self.failed: float | None = None

    @property
    def lately(self) -> bool:
        return self.failed is not None and self.now - self.failed < RECOVERY - 1e-6

    def see(self, kind: str, answer: str, *, passed: bool) -> None:
        if kind == QUERY:
            return
        lost = passed and answer not in ANSWERED
        if lost or (kind in TELLING and answer in COUNTED):
            self.failed = self.now
        elif answer == OK:
            self.failed = None


type Step = tuple[str, str] | float
QUERIES: tuple[Step, ...] = ((QUERY, DOWN), (QUERY, DOWN))
"차단기를 여는 조회의 실패."
PRIORS: dict[str, tuple[Step, ...]] = {
    "없음": (),
    "조회 하나": ((QUERY, DOWN),),
    "조회만": QUERIES,
    "취소만": ((CANCEL, DOWN),) * 2,
    "매수만": ((BUY, LATE),) * 5,
    "매도만": ((SELL, DOWN),) * 5,
    "정정만": ((MODIFY, RESET),) * 5,
    **{
        f"{kind}({answer}) 뒤 조회": ((kind, answer), GAP, *QUERIES)
        for kind, answer in (
            (BUY, DOWN),
            (SELL, LATE),
            (CANCEL, RESET),
            (MODIFY, DOWN),
            (CANCEL, LIMITED),
            (BUY, GATE),
            (CANCEL, GATE),
            (CANCEL, CUT),
            (CANCEL, GONE),
            (ONCE, DOWN),
            (STOP_CANCEL, DOWN),
            (CANCEL, TOKEN),
        )
    },
    "취소의 실패, 매수의 성공, 조회": ((CANCEL, DOWN), (BUY, OK), GAP, *QUERIES),
    "매수의 실패, 스톱지정가의 취소의 성공, 조회": (
        (BUY, DOWN),
        (STOP_CANCEL, OK),
        GAP,
        *QUERIES,
    ),
    "취소의 실패, 조회의 성공, 조회": ((CANCEL, DOWN), (QUERY, OK), GAP, *QUERIES),
}
NEXT = (CANCEL, SELL, ONCE, BUY, MODIFY, QUERY)
"그 요청의 바로 뒤에 같은 답을 받는 요청들."


def waits(prior: str) -> tuple[float, ...]:
    """마지막 앞의 실패에서 보내는 때까지. 두 회복의 시간의 앞과 경계와 뒤다."""
    if not PRIORS[prior]:
        return (0.0,)
    own = (0.0, RECOVERY - 0.1, RECOVERY, RECOVERY + 1)
    return (*own, GAP - 0.1, GAP, GAP + 1) if GAP in PRIORS[prior] else own


@dataclass(frozen=True)
class Cell:
    prior: str
    wait: float
    kind: str
    answer: str

    @property
    def row(self) -> str:
        return f"{self.prior} | {self.wait:g} | {self.kind}"


def cells() -> Iterator[Cell]:
    for prior in PRIORS:
        for wait, kind, answer in product(waits(prior), CALLS, ANSWERS):
            yield Cell(prior, wait, kind, answer)


class Line:
    """차단기가 실제인 어댑터 하나와 그 전이의 기록."""

    def __init__(self, manual: ManualClock) -> None:
        self.manual, self.wire = manual, AnyWire()
        self.made = made = ready(self.wire)
        self.began = clock.monotonic()
        self.turns: list[str] = []
        self.ends: list[list[Any]] = []
        transition = made.circuit_breaker._transition

        def traced(new: Any, why: str) -> None:
            self.turns.append(f"{self.now():g} {made.circuit_breaker._state} {new}")
            self.turns.append(why)
            transition(new, why)

        made.circuit_breaker._transition = traced  # type: ignore[method-assign]

    def now(self) -> float:
        return round(clock.monotonic() - self.began, 1)

    async def send(self, kind: str, answer: str) -> list[Any]:
        """[보낸 수, 오류의 종류, 코드, 글, 차단기의 상태, 셈, 마지막 실패의 때]."""
        made, sent = self.made, len(self.wire.sent)
        self.wire.script = [ANSWERS[answer]]

        async def fine() -> None:
            return None

        async def expired() -> None:
            raise TimeoutError

        made._ensure_authenticated = expired if answer == TOKEN else fine  # type: ignore[method-assign]
        made._rate_limit_wait = expired if answer == TOKEN_LATER else fine  # type: ignore[method-assign]
        shown = ["", "", ""]
        try:
            await CALLS[kind](made)
        except (BrokerError, OSError, ValueError, aiohttp.ClientError) as error:
            code = getattr(error, "error_code", "")
            shown = [type(error).__name__, code, str(error)]
        breaker = made.circuit_breaker
        last = breaker._last_failure_time
        return [
            len(self.wire.sent) - sent,
            *shown,
            str(breaker._state),
            breaker.failure_count,
            round(last - self.began, 1) if last else None,
        ]


async def run(cell: Cell) -> list[Any]:
    """[그 요청과 뒤이은 요청마다의 끝, 전이]."""
    manual = ManualClock(TEN)
    with clock.use_clock(manual):
        line = Line(manual)
        for step in PRIORS[cell.prior]:
            if isinstance(step, float):
                manual.advance(step)
            else:
                await line.send(*step)
        manual.advance(cell.wait)
        ends = [await line.send(cell.kind, cell.answer)]
        ends += [await line.send(kind, cell.answer) for kind in NEXT]
        return [ends, line.turns]


async def table() -> dict[Cell, list[Any]]:
    return {cell: await run(cell) for cell in cells()}


def pack(found: dict[Cell, list[Any]]) -> str:
    """같은 것은 한 번만 적는다. 줄마다 답의 차례로 그 칸의 번호를 적는다."""
    parts: dict[str, dict[str, int]] = {"ends": {}, "turns": {}, "cells": {}}
    rows: dict[str, list[int]] = {}

    def number(part: str, value: Any) -> int:
        return parts[part].setdefault(_text(value), len(parts[part]))

    for cell, (seen, turned) in found.items():
        made = [*(number("ends", end) for end in seen), number("turns", turned)]
        rows.setdefault(cell.row, []).append(number("cells", made))
    lists = [
        f'"{part}": [\n' + ",\n".join(made) + "\n]" for part, made in parts.items()
    ]
    shown = ",\n".join(f"{_text(name)}: {_text(row)}" for name, row in rows.items())
    return "{" + ",\n".join(lists) + ',\n"rows": {\n' + shown + "\n}}\n"


def unpack(text: str) -> dict[Cell, list[Any]]:
    raw = json.loads(text)
    found: dict[Cell, list[Any]] = {}
    order = list(ANSWERS)
    for cell in cells():
        *seen, turned = raw["cells"][raw["rows"][cell.row][order.index(cell.answer)]]
        found[cell] = [[raw["ends"][i] for i in seen], raw["turns"][turned]]
    assert len(found) == sum(map(len, raw["rows"].values()))
    return found


def _text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    Path(sys.argv[1]).write_text(pack(asyncio.run(table())), encoding="utf-8")
