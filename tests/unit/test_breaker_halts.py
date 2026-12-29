"""유형이 섞인 취소를 거둘 때 취소가 빠지거나 늦지 않는다 (#3951, 스펙 bot/03).

``fixtures/halt_lanes_before.json`` 은 고치기 전의 소스로 잰 때다. 전에는 나갔는데
이제 막히는 취소는 차단기가 열려 있는 동안의 것뿐이다. 정지와 삭제와 계좌의 정지의
것은 남은 주문의 회차가 거두고, 전략의 것은 전략이 통보를 받고 정한다.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from ante.bot.leftover_orders import INTERVAL_SECONDS
from tests.unit._halt_lanes import (
    CLOSED,
    CUT,
    FULL,
    HALF,
    HALTS,
    OK,
    REFUSED,
    SILENT,
    STRATEGY,
    WAYS,
    Grid,
    Order,
    grids,
    halted,
    measure,
    shut,
    three,
)

BEFORE: dict[str, list[list[float | None]]] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "halt_lanes_before.json").read_text(
        encoding="utf-8"
    )
)
SLOT = 1.15 + 0.1
"요청 창의 한 자리와 반올림."
OPENED = "Circuit breaker OPEN"
RECOVERY = 60.0
THREE, ONE, MANY = "three", "one", "many"
"주문 셋의 격자와, 봇 하나와 여럿의 나머지. 나누는 것은 한 테스트의 시간 때문이다."
BLOCKED = {
    ("stop", ONE): (10, 6),
    ("delete", ONE): (2, 2),
    ("account", ONE): (10, 10),
    (STRATEGY, ONE): (10, 0),
    ("stop", THREE): (13, 11),
    ("delete", THREE): (12, 12),
    ("account", THREE): (13, 13),
    ("kill", THREE): (13, 13),
    (STRATEGY, THREE): (13, 0),
    ("stop", MANY): (6, 4),
    ("delete", MANY): (0, 0),
    ("account", MANY): (8, 8),
    (STRATEGY, MANY): (6, 0),
}
"새로 막힌 취소와, 그 때문에 전보다 60초 넘게 늦게 거둔 주문의 수. 늘면 붉다."
STRATEGY_BLOCKED = {
    "0.0 | S0:silent S0:silent L0:ok",
    "40.0 | L0:cut S0:silent L0:ok",
    "40.0 | L0:ok S0:silent L0:ok",
    "40.0 | L0:refused S0:silent L0:ok",
    "40.0 | S0:ok S0:silent L0:ok",
    "40.0 | S0:silent L0:ok L0:cut",
    "40.0 | S0:silent L0:ok L0:ok",
    "40.0 | S0:silent L0:ok L0:refused",
    "40.0 | S0:silent L0:ok S0:ok",
    "40.0 | S0:silent L0:ok S0:silent",
    "40.0 | S0:silent S0:silent L0:ok",
    "40.0 | S0:silent S0:ok L0:ok",
}
"봇 하나에 주문 셋인 격자에서 전략의 새로 막힌 취소가 있는 칸. 취소로는 열셋이다."
LATE = pytest.mark.deadline_fact("step", "기한을 넘긴 취소의 단계가 뒤에서 이어진다")
CUT_OFF = pytest.mark.deadline_fact("cap", "종료의 상한이 정지의 취소를 끊는다")


def test_the_baseline_has_every_cell() -> None:
    assert sorted(BEFORE) == sorted(g.name for g in grids() if not g.torn)


def _part(grid: Grid, small: set[str]) -> str:
    if grid.name in small:
        return THREE
    return MANY if any(bot for *_, bot in grid.orders) else ONE


def _slots(grid: Grid) -> float:
    """처음 나간 때가 다를 수 있는 만큼. 다른 줄이 하나씩 먼저 서는 차례의 몫이다.

    창 하나에 셋이 나가므로 봇이 둘까지면 한 자리, 넷이면 세 자리다.
    """
    others = 2 * grid.bots - 1
    return 1.15 * max(1, math.ceil(others / 3)) + 0.1


def _ago(grid: Grid) -> float:
    """차단기가 그 앞에 열린 초."""
    return RECOVERY if grid.breaker == HALF else float(grid.breaker or 0.0)


@LATE
@pytest.mark.parametrize(("how", "part"), BLOCKED)
async def test_no_cancel_is_lost_or_late_but_the_named(
    tmp_path: Path, how: str, part: str
) -> None:
    small = {g.name for g in three()}
    cells = {
        g.name: g
        for g in grids()
        if g.how == how and g.shut_at is None and not g.torn and _part(g, small) == part
    }
    blocked: list[str] = []
    much_later = 0
    for name, seen in (await measure(tmp_path, list(cells.values()))).items():
        grid = cells[name]
        first, taken = BEFORE[name]
        for index, (_, answer, _) in enumerate(grid.orders):
            if answer != OK:
                continue
            was, now = first[index], seen.first[index]
            if grid.breaker is CLOSED and grid.reached:
                assert now is not None, name
            if how != STRATEGY:
                # 차단기가 회복되고 정지가 끝난 뒤의 두 회차 안에 거둔다
                began = 0.0 if grid.breaker is CLOSED else -_ago(grid)
                ready = max(at + RECOVERY for at in [began, *seen.opened])
                done = seen.done[index]
                assert done is not None, name
                last = max(ready, seen.ended) + 2 * INTERVAL_SECONDS
                assert done <= last + SLOT * len(grid.orders), (name, done)
                before = taken[index]
                much_later += before is not None and done - before > 60.0
            if was is None:
                continue
            if now is not None:
                assert now - was <= _slots(grid), (name, index, was, now)
                continue
            blocked.append(name)
            if grid.breaker is CLOSED:
                assert seen.opened and not grid.reached, name
            if how == STRATEGY:
                assert seen.done[index] is None, name
                [reason] = seen.told[index]
                assert reason.startswith(OPENED), (name, reason)
    assert (len(blocked), much_later) == BLOCKED[how, part], blocked
    if (how, part) == (STRATEGY, THREE):
        names = {n.partition(" | ")[2] for n in blocked}
        assert names == STRATEGY_BLOCKED


@LATE
@pytest.mark.parametrize("how", FULL)
async def test_every_order_ends_whichever_bot_takes_the_recovered_breaker(
    tmp_path: Path, how: str
) -> None:
    """차례에 따라 막히는 주문이 바뀌는 칸. 어느 쪽이든 두 회차 안에 끝난다.

    전략의 것은 나가거나, 나가지 않고 차단을 말하는 통보를 한 번 받는다.
    """
    cells = {g.name: g for g in grids() if g.how == how and g.torn}
    assert len(cells) == 50
    for name, seen in (await measure(tmp_path, list(cells.values()))).items():
        grid = cells[name]
        for index, (_, answer, _) in enumerate(grid.orders):
            if answer != OK:
                continue
            done = seen.done[index]
            if how == STRATEGY:
                told = [reason.startswith(OPENED) for reason in seen.told[index]]
                assert (done is None, told) in ((False, []), (True, [True])), name
                continue
            assert done is not None, name
            opened = [-_ago(grid), *seen.opened]
            ready = max(seen.ended, *(at + RECOVERY for at in opened))
            assert sum(ready < at <= done for at in seen.rounds) <= 2, name


@LATE
@CUT_OFF
async def test_a_shutdown_in_the_middle_leaves_no_fewer_cancels(
    tmp_path: Path,
) -> None:
    """종료의 상한 안에서 거둔 주문이 전의 것을 모두 품고, 뒤에 도는 것이 없다."""
    cells = {g.name: g for g in shut()}
    more = 0
    for name, seen in (await measure(tmp_path, list(cells.values()))).items():
        at, before = cells[name].shut_at, BEFORE[name][1]
        assert at is not None
        assert seen.left == 0, name
        for index, was in enumerate(before):
            done = seen.done[index]
            assert was is None or done is not None, (name, index)
            assert done is None or done <= at + 10.0 + SLOT, (name, done)
            more += was is None and done is not None
    assert more


GA: list[Order] = [("S", SILENT, 0), ("L", OK, 0)]
NA: list[Order] = [
    ("L", CUT, 0),
    ("S", OK, 0),
    ("L", CUT, 0),
    ("S", OK, 0),
    ("L", OK, 0),
]


@LATE
@pytest.mark.parametrize("back", [100.0, 160.0, 280.0])
@pytest.mark.parametrize("how", HALTS)
async def test_a_blocked_cancel_goes_out_when_the_broker_is_back(
    tmp_path: Path, how: str, back: float
) -> None:
    """증권사가 한 회차나 세 회차 늦게 돌아와도 그 뒤의 두 회차 안에 거둔다."""
    for number, (orders, breaker) in enumerate(((GA, 40.0), (NA, CLOSED))):
        # 돌아오기 전에는 받아들이던 주문도 받지 않는다
        lost = [(k, CUT if a == OK and k == "L" else a, b) for k, a, b in orders]
        seen = await halted(
            tmp_path / f"{number}.db",
            how,
            lost,
            breaker=breaker,
            back=back,
            horizon=back + 200.0,
        )
        assert None not in seen.done
        last = max(at for at in seen.done if at is not None)
        assert back <= last <= back + 2 * INTERVAL_SECONDS + SLOT * len(orders)


@LATE
async def test_the_bound_is_two_rounds_and_a_silent_order_makes_them_longer(
    tmp_path: Path,
) -> None:
    """답 없는 주문이 앞에 있으면 초로는 늦어져도 둘째 회차에는 나간다."""
    taken = []
    for silent in (1, 8):
        seen = await halted(
            tmp_path / f"{silent}.db",
            "account",
            [*[("S", SILENT, 0)] * silent, ("L", OK, 0)],
            breaker=40.0,
            back=float("inf"),
            horizon=900.0,
        )
        assert seen.first[-1] is None
        done = seen.done[-1]
        assert done is not None
        end = max(seen.ended, *(at + RECOVERY for at in seen.opened), 20.0)
        assert 1 <= sum(end < at <= done for at in seen.rounds) <= 2
        taken.append(done - end)
    assert taken[0] < 2 * INTERVAL_SECONDS < taken[1]


@pytest.mark.parametrize("how", WAYS)
async def test_a_cancel_sent_early_may_wait_for_the_next_round(
    tmp_path: Path, how: str
) -> None:
    """먼저 나간 취소가 돌아오기 전에 되풀이를 다 쓰면 다음 회차까지 기다린다.

    차단기가 닫혀 있고 거부뿐이어도, 스톱지정가여도 그렇다. 전략의 것은 다시 나가지
    않는다.
    """
    orders: list[Order] = [("L", REFUSED, 0), ("L", REFUSED, 0), ("S", REFUSED, 0)]
    seen = await halted(tmp_path / "ledger.db", how, orders, back=14.0)
    assert (seen.first[2], seen.opened) == (0.0, [])
    done = seen.done[2]
    if how == STRATEGY:
        assert done is None
        assert len(seen.told[2]) == 1
        return
    assert done is not None
    rounds = sum(max(14.0, seen.ended) < at <= done for at in seen.rounds)
    # 삭제는 정지의 뒤에 스스로 한 번 더 취소한다
    assert (rounds == 0) if how == "delete" else (1 <= rounds <= 2)


@pytest.mark.parametrize("breaker", [0.0, 40.0, 55.0, HALF])
async def test_a_strategy_can_send_a_blocked_cancel_again(
    tmp_path: Path, breaker: float | str
) -> None:
    """막힌 취소는 스스로 다시 나가지 않고, 회복된 뒤 전략이 다시 내면 나간다."""
    seen = await halted(
        tmp_path / "ledger.db",
        STRATEGY,
        [("L", OK, 0)],
        breaker=breaker,
        again_at=130.0,
    )
    if breaker == HALF:
        assert (seen.done, seen.told) == ([0.0], [[]])
        return
    [reason], [done] = seen.told[0], seen.done
    assert reason.startswith(OPENED)
    assert done == 130.0


@pytest.mark.parametrize(
    ("how", "orders", "breaker", "failed"),
    [("account", GA, 40.0, 2), ("account", NA, CLOSED, 3), ("stop", NA, CLOSED, 3)],
)
async def test_a_blocked_cancel_is_counted_in_the_notice(
    tmp_path: Path,
    how: str,
    orders: list[Order],
    breaker: float | None,
    failed: int,
) -> None:
    """차단기가 막은 취소도 결과의 알림의 실패에 든다."""
    seen = await halted(tmp_path / "ledger.db", how, orders, breaker=breaker)
    assert (seen.first[-1], seen.failed) == (None, failed)


@pytest.mark.parametrize("how", WAYS)
async def test_refused_cancels_do_not_hold_the_stop_limit(
    tmp_path: Path, how: str
) -> None:
    """거부가 되풀이하는 동안 같은 줄의 취소만 기다린다."""
    orders: list[Order] = [("L", REFUSED, 0)] * 3 + [("S", OK, 0), ("L", OK, 0)]
    seen = await halted(tmp_path / "ledger.db", how, orders)
    assert seen.first[3] == 0.0
    assert seen.first[4] == pytest.approx(3 * 7.4, abs=0.1)
    assert seen.opened == []
