"""체결 내역의 행마다의 답: 반영, 드러내며 반영, 보류, 무시 (#3903, 스펙 18 5.4절, V2).

국내의 가짜 응답에서 거래와 예산과 알림까지 한 길로 태운다. 칸의 답은 손으로 적은
``answer`` 가 정하고, 돈과 수량은 ``expected`` 가 답에서 셈한다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.unit._revised_rig import fresh
from tests.unit._stop_limit_rig import Hands, hands
from tests.unit._unfit_rig import (
    AWAY,
    BROKEN,
    CELLS,
    DAYLESS,
    FILLED,
    HELD,
    HOLDING,
    KINDS,
    LATER,
    MANY_DAYS,
    NAMELESS,
    ORDERED,
    PRICE,
    PRICELESS,
    STATES,
    TELLING,
    TOLD,
    UNREAD,
    polled,
    seen,
    shown,
)

__all__ = ["hands"]

APPLIED, TELLS, HOLDS, IGNORED = "반영", "드러내며 반영", "보류", "무시"
BROKE, CUT = "해석 오류", "온전하지 않은 목록"
CASH, RESERVED, HELD_QTY = 1_000_000.0, 10_001.5, 10.0
"배정한 예산, 매수 10주의 예약, 매도의 앞에 가진 수량."
ALIVE = ("열림", "부분 체결", "지난 날")
OURS = {HELD, TOLD, UNREAD}
ERRORS = {BROKE: "JSONDecodeError", CUT: "IncompleteListError"}


def answer(state: str, kind: str, name: str) -> str:
    """칸의 답. 스펙 18의 5.4절의 표를 손으로 옮긴 것이다."""
    if name in DAYLESS:
        return HOLDS if state in MANY_DAYS else TELLS
    if name in PRICELESS:
        return HOLDS if kind == "market" else TELLS
    if name in LATER:
        return HOLDS if state in ALIVE else IGNORED
    for cells, given in (
        (TELLING, TELLS),
        (HOLDING, HOLDS),
        (AWAY, IGNORED),
        (NAMELESS, CUT),
        (BROKEN, BROKE),
    ):
        if name in cells:
            return given
    return APPLIED


def expected(state: str, side: str, name: str, given: str) -> dict[str, Any]:
    """답에서 셈한 거래와 보유와 돈."""
    price = ORDERED if name in PRICELESS else PRICE
    before = [[2.0, PRICE]] if state == "부분 체결" else []
    filled = 2.0 if before else 0.0
    trades = list(before)
    if given in (APPLIED, TELLS):
        trades.append([FILLED - filled, price])
    value = sum(quantity * at for quantity, at in trades)
    count = sum(quantity for quantity, _ in trades)
    alive = state in ALIVE
    if side == "sell":
        spent = 10_000.0
        money = {"available": CASH - spent + value, "reserved": 0.0}
    elif alive:
        money = {"available": CASH - RESERVED, "reserved": RESERVED - value}
    else:
        money = {"available": CASH - value, "reserved": 0.0}
    held = HELD_QTY - count if side == "sell" else count
    return {"trades": trades, "holding": held, **money}


def wrong(cell: dict[str, Any], want: dict[str, Any]) -> bool:
    """칸의 거래나 보유나 돈이 셈과 다른가."""
    return (
        [[q, pytest.approx(p)] for q, p in want["trades"]] != cell["trades"]
        or cell["holding"][0] != want["holding"]
        or cell["available"] != pytest.approx(want["available"], abs=1e-3)
        or cell["reserved"] != pytest.approx(want["reserved"], abs=1e-3)
    )


async def _check(
    tmp_path: Path, hands: Hands, state: str, kind: str, side: str
) -> list[str]:
    """한 상태와 유형과 방향의 모든 행. 틀린 칸의 글을 준다."""
    off = []
    for name, change in CELLS.items():
        given = answer(state, kind, name)
        want = expected(state, side, name, given)
        async with fresh(tmp_path / f"{state}{kind}{side}{name}.db", hands) as at:
            days = at.desk.poller
            if name in DAYLESS and state in MANY_DAYS:
                _no_day_question(days)
            cell = await shown(at, hands, state, kind, side, change)
            told = [t for t in cell["titles"] if t in OURS]
            quiet = wrong(cell, want) or cell["error"] != ERRORS.get(given, "")
            if quiet or told != ([TOLD] if given == TELLS else []):
                off.append(f"{name} ({given}): {cell}")
                continue
            for _ in range(2):
                await polled(at)
            later = await seen(at)
            told = [t for t in later["titles"] if t in OURS]
            repeated = {TELLS: [TOLD], HOLDS: [HELD], BROKE: [UNREAD]}.get(given, [])
            if told != repeated or (given == HOLDS and wrong(later, want)):
                off.append(f"{name} ({given}), 세 번째 폴: {later}")
    return off


def _no_day_question(poller: Any) -> None:
    """지난 날의 보류를 따로 묻지 않게 한다(답이 정해지기 앞을 보려고)."""

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    poller._ask_held_day = nothing


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("kind", KINDS)
async def test_every_row_gets_its_answer(
    tmp_path: Path, hands: Hands, kind: str, side: str
) -> None:
    off = {
        state: found
        for state in STATES
        if (found := await _check(tmp_path, hands, state, kind, side))
    }
    count = sum(map(len, off.values()))
    assert off == {}, f"{count}칸이 다르다: " + "\n".join(
        f"[{state}] {line}" for state, found in off.items() for line in found[:4]
    )
