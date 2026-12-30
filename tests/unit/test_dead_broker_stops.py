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
    EDGE_ORDERS,
    EDGE_WAYS,
    EDGES,
    GONE_AGES,
    GONE_FIRST,
    HURRIED,
    LAG,
    LAGGED,
    MORE_AGES,
    MORE_GONE,
    ORDERS,
    SHIFTED,
    STATES,
    STUCK,
    WAIT,
    measured,
    named,
)
from tests.unit._halt_lanes import CLOSED, REFUSED, STRATEGY, WAYS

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
OPENED = "Circuit breaker OPEN"
THIRTY, MIXED = "끝난 서른 뒤의 산 주문", "끝난 섞인 서른 뒤의 산 주문 둘"
KEPT = 2 * SLOT
"늦은 것으로 치지 않는 창의 자리 둘."
LATE_LIVING = {
    ("L", THIRTY): {50.0, 51.0, 52.0, 53.0},
    ("L", MIXED): {53.0, 55.0},
    ("S", MIXED): {0.0, 40.0, 48.0, 50.0, 51.0, 52.0, 53.0},
}
"""살아 있는 주문의 취소가 고치기 전보다 늦은 칸: 유형과 줄과 차단기의 나이. 길 다섯이
같다. 잰 나이(``GONE_AGES``)에서는 이 밖에 없다. 그 사이의 나이는 재지 않았다. 지정가는
줄이 도는 동안 차단기가 회복되는 나이뿐이고, 스톱지정가는 다른 줄의 취소가 쓰는 창의
자리만큼이다."""
REFUSED_LATE = {
    "stop": {(MIXED, 52.0), (MIXED, 53.0)},
    "delete": {(THIRTY, 40.0), (MIXED, 40.0), (MIXED, 52.0), (MIXED, 53.0)},
}
"거부만 받는 줄에서 기한을 새로 넘긴 칸. 모두 회복을 만나는 정지다."
EDGE_WIDTH = {"stop": WAIT, "delete": WAIT + 3}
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
async def test_refused_cancels_keep_a_living_order_waiting_only_where_named(
    tmp_path: Path, how: str
) -> None:
    """이미 끝난 주문의 취소가 앞에 많을 때, 잰 나이의 이름 붙인 칸 밖에서는 늦지 않다.

    지나간 취소는 거부를 받으면 끝나 되풀이하지 않지만 창의 자리는 쓴다. 그만큼 늦게
    시작한 고치기 전의 정지보다 늦은 칸은 없다.
    """
    before = _before()
    late: dict[tuple[str, str], set[float]] = {}
    overran = set()
    for orders, given in GONE_FIRST.items():
        for age in GONE_AGES:
            cell = named(how, age, orders)
            was = before[cell]
            shifted = [
                before[named(how, a, orders)] for a in LAGGED if age <= a <= age + LAG
            ]
            ended, _, over, done = await _now(tmp_path, cell)
            assert over >= was[2], cell
            if over > was[2]:
                overran.add((orders, age))
            assert ended <= max(s[0] for s in shifted) + 2 * LAG, cell
            assert _lateness(was[3], done) <= INTERVAL_SECONDS + KEPT, cell
            for index, (kind, answer, _) in enumerate(given):
                old, now = was[3][index], done[index]
                if answer == REFUSED or old is None:
                    continue
                assert now is not None, cell
                taken = [s[3][index] for s in shifted if s[3][index] is not None]
                # 전략의 취소는 늦게 시작하면 막히기도 해, 받아들여진 때와만 견준다
                assert how == STRATEGY or len(taken) == len(shifted), cell
                assert now <= max(taken) + LAG, cell
                if kind == "S":
                    ahead = sum(k == "L" for k, *_ in given)
                    assert now - old <= ahead / 3 * 1.15 + SLOT, cell
                if now - old > KEPT:
                    late.setdefault((kind, orders), set()).add(age)
    assert late == LATE_LIVING
    assert overran == REFUSED_LATE.get(how, set())


@LATE
async def test_the_wait_grows_with_the_dead_orders_ahead(tmp_path: Path) -> None:
    """회복을 만나는 정지의 늦음은 앞에 선 끝난 주문의 수에 따라 자란다."""
    before = _before()
    longest = []
    for orders in MORE_GONE:
        late = 0.0
        for age in MORE_AGES:
            cell = named("stop", age, orders)
            late = max(
                late, _lateness(before[cell][3], (await _now(tmp_path, cell))[3])
            )
        longest.append(late)
    twenty, thirty, more = longest
    assert twenty <= SLOT < thirty < more / 2


@pytest.mark.parametrize("how", WAYS)
async def test_a_cancel_refused_once_is_left_to_the_next_round(
    tmp_path: Path, how: str
) -> None:
    """지나간 취소는 일시의 거부 하나에도 끝나고, 그 실패가 뒤의 취소를 막는다.

    정지의 것은 두 회차 안에 다시 취소가 거둔다. 전략의 것은 통보 하나로 끝나고 다시
    나가지 않는다. 어느 것도 차단기가 막던 때보다 늦지 않다.
    """
    before = _before()
    for orders in HURRIED:
        for age in (0.0, 30.0, 55.0):
            cell = named(how, age, orders)
            seen = await measured(tmp_path, cell)
            assert _lateness(before[cell][3], seen.done) <= SLOT, cell
            if how == STRATEGY:
                assert seen.done == [None] * len(seen.done), cell
                [[first], *others] = seen.told
                assert not first.startswith(OPENED), cell
                assert all(told[0].startswith(OPENED) for told in others), cell
                assert {len(told) for told in seen.told} == {1}, cell
                continue
            last = seen.ended + 2 * INTERVAL_SECONDS + SLOT * len(seen.done)
            assert all(d is not None and d <= last for d in seen.done), cell


@LATE
@pytest.mark.parametrize("how", EDGE_WAYS)
async def test_the_deadline_is_met_by_a_little_more_of_the_ages(
    tmp_path: Path, how: str
) -> None:
    """기한을 넘기 시작하는 나이가 앞당겨지는 폭. 삭제는 단계가 이어져 조금 더 넓다."""
    before = _before()
    first: list[dict[int, float]] = [{}, {}]
    for age in EDGES:
        cell = named(how, age, EDGE_ORDERS)
        overs = (before[cell][2], (await _now(tmp_path, cell))[2])
        for found, over in zip(first, overs, strict=True):
            for count in range(1, over + 1):
                found.setdefault(count, age)
    was, now = first
    assert was.keys() == now.keys()
    assert max(was[count] - now[count] for count in was) == EDGE_WIDTH[how]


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
