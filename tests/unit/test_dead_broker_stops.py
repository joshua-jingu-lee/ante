"""조회의 실패로 열린 차단기에서 시작한 정지의 취소와 때를 고치기 전과 견준다 (#4010).

스펙 broker-adapter 10의 「매도와 취소의 입구」의 「남는 것」의 짝이다. 표의 틀과 고치기
전의 값은 ``_dead_broker.py`` 에 있다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ante.bot.leftover_orders import INTERVAL_SECONDS
from tests.unit._dead_broker import (
    AGES,
    ALIVE,
    BEFORE,
    ORDERS,
    SHIFTED,
    STATES,
    STUCK,
    WAIT,
    measured,
    named,
)
from tests.unit._halt_lanes import CLOSED, REFUSED, WAYS

SLOT = 1.15 + 0.1
"요청 창의 한 자리와 반올림."
WAITED = WAIT + 2 * SLOT
"지나간 요청 하나가 줄을 늦추는 상한: 답의 기다림과, 두 봇까지의 줄의 자리."
DEAD = [name for name in STUCK if not any(a == REFUSED for _, a, _ in ORDERS[name])]
MORE = {"두 봇, 답 없음": 2}
"답이 오기 전에 다른 줄에서 함께 지나가는 요청의 수. 없으면 하나다."
OVERRAN = {"stop": 16, "delete": 22}
"정리의 단계의 기한을 새로 넘긴 칸의 수. 계좌와 전체의 정지와 전략에는 기한이 없다."
DEADLINE_LATE = {"delete | 42 | 서른, 답 없음"}
"""새로 넘긴 칸 가운데, 늦게 시작한 고치기 전의 정지가 기한 앞에 끝난 것. 그 끝에 요청
하나의 기다림을 더하면 기한을 넘는다."""
LATER = {"stop": 5, "delete": 16, "account": 14, "kill": 14, "strategy": 3}
"취소가 하나라도 전보다 늦게 받아들여진 칸의 수. 늦음은 많아야 다시 취소의 한 회차다."
LATE = pytest.mark.deadline_fact("step", "기한을 넘긴 취소의 단계가 뒤에서 이어진다")
type Row = tuple[float, int, int, list[float | None]]


def _before() -> dict[str, Any]:
    return dict(json.loads(BEFORE.read_text(encoding="utf-8")))


async def _now(folder: Path, cell: str) -> Row:
    seen = await measured(folder, cell)
    return seen.ended, len(seen.sent), seen.overran, seen.done


def _lateness(was: list[float | None], now: list[float | None]) -> float:
    """전에 받아들여진 취소가 늦어진 초의 최대. 이제 받아들여지지 않으면 무한이다."""
    pairs = [(a, b) for a, b in zip(was, now, strict=True) if a is not None]
    return max((float("inf") if b is None else b - a for a, b in pairs), default=0.0)


@pytest.mark.parametrize("how", WAYS)
async def test_every_cancel_leaves_while_only_the_queries_fail(
    tmp_path: Path, how: str
) -> None:
    """주문의 길이 멀쩡하면 정지와 전략의 취소가 모두 닫힌 차단기처럼 나간다."""
    before = _before()
    for breaker in STATES:
        for orders in ALIVE:
            cell = named(how, breaker, orders)
            ended, sent, overran, done = await _now(tmp_path, cell)
            closed = before[named(how, CLOSED, orders)]
            assert done == pytest.approx(closed[3], abs=SLOT), cell
            assert (sent, overran) == (closed[1], closed[2]), cell
            assert _lateness(before[cell][3], done) <= SLOT, cell
            assert ended == pytest.approx(closed[0], abs=SLOT), cell


@LATE
@pytest.mark.parametrize("how", WAYS)
async def test_a_silent_broker_makes_a_stop_as_late_as_one_request(
    tmp_path: Path, how: str
) -> None:
    """지나간 요청 하나만큼 늦어진 정지는, 그만큼 늦게 시작한 고치기 전의 정지와 같다.

    그래서 차단기의 회복을 만나는 때의 폭이 넓어지고, 그 때의 취소는 보통의 취소라
    되풀이를 끝까지 하고 단계의 기한을 넘을 수 있다. 전에 넘기고 이제 넘기지 않는 칸은
    없다.
    """
    before = _before()
    overran, unmatched, later = [], set(), []
    for age in AGES:
        near = [a for a in SHIFTED if age <= a <= age + WAITED]
        for orders in DEAD:
            cell = named(how, age, orders)
            was = before[cell]
            shifted = [before[named(how, a, orders)] for a in near]
            ended, sent, over, done = await _now(tmp_path, cell)
            assert ended <= max(s[0] for s in shifted) + WAITED, cell
            assert sent <= max(s[1] for s in shifted) + MORE.get(orders, 1), cell
            assert over >= was[2], cell
            if over > was[2]:
                overran.append(cell)
                if over > max(s[2] for s in shifted):
                    unmatched.add(cell)
            late = _lateness(was[3], done)
            assert late <= INTERVAL_SECONDS + SLOT, (cell, late)
            if late > SLOT:
                later.append(cell)
    assert len(overran) == OVERRAN.get(how, 0), overran
    assert unmatched == {c for c in DEADLINE_LATE if c.startswith(f"{how} ")}
    assert len(later) == LATER[how], later


@LATE
@pytest.mark.parametrize("how", WAYS)
async def test_refused_cancels_end_as_with_a_closed_breaker(
    tmp_path: Path, how: str
) -> None:
    """지나간 취소가 거부만 받으면 닫힌 차단기에서처럼 되풀이한다. 더하지는 않는다."""
    before = _before()
    for orders in STUCK:
        if orders in DEAD:
            continue
        closed = before[named(how, CLOSED, orders)]
        for age in AGES:
            cell = named(how, age, orders)
            ended, sent, overran, done = await _now(tmp_path, cell)
            assert [ended, sent, overran, done] == closed, cell


@LATE
@pytest.mark.parametrize("how", WAYS)
async def test_a_closed_breaker_stops_no_later_than_before(
    tmp_path: Path, how: str
) -> None:
    before = _before()
    for orders in ORDERS:
        cell = named(how, CLOSED, orders)
        ended, sent, overran, done = await _now(tmp_path, cell)
        was = before[cell]
        assert [ended, sent, overran] == was[:3], cell
        assert _lateness(was[3], done) <= 0.0, cell
