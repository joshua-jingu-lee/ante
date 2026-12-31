"""정지가 만난 취소를, 확인하지 못함으로 끝난 뒤의 회차가 한 번 다시 보낸다 (#3965 5b).

스펙: ``docs/specs/bot/03-design-decisions.md`` 「남은 주문의 다시 취소」. 회차의
때와 차례와 그 밖의 대상은 고치기 전과 같다(``_next_round_table``). 확인이 맡는 주문은
이 틀에만 있다.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import CancelUnconfirmedError
from ante.broker.kis import KISDomesticAdapter
from ante.core import clock
from ante.eventbus.events import OrderCancelEvent
from tests.unit import _halt_lanes, _halt_mark_table
from tests.unit._async_test_utils import until
from tests.unit._halt_lanes import OK, REFUSED, SILENT
from tests.unit._halt_mark_table import REBOOT, STAY, UNSENT, walked
from tests.unit._leftover_rig import retries, rounds
from tests.unit._next_round_table import Rounds, again, grid, measure, record, told
from tests.unit._sent_cancels import (
    DELETE,
    DONE,
    KILL,
    OPEN,
    STOP,
    STRATEGY,
    SUSPEND,
    Sent,
    SentCell,
    limits,
    sent_cell,
)
from tests.unit._stop_limit_rig import Hands
from tests.unit.test_halt_mark import tracked
from tests.unit.test_sent_cancels import busy

BEFORE = Path(__file__).parents[1] / "fixtures" / "next_round_before.json"
SHARE = 0.05
STILL = "멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요"
type Seen = list[tuple[Rounds, str, list[list[float]], list[Any], bool, Sent, int]]


@pytest.fixture(scope="module")
def table(tmp_path_factory: pytest.TempPathFactory) -> Seen:
    """칸마다 (칸, 전의 지문과 다시 취소와 확인, 회차가 같은가, 지금, 만난 수)."""
    cells = list(grid())
    now = asyncio.run(measure(tmp_path_factory.mktemp("next"), cells))
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert before.keys() == now.keys()
    found = []
    for cell in cells:
        seen, noted = now[cell.name]
        *was, rounds = before[cell.name]
        same = rounds == [round(at) for at in noted.rounds]
        found.append((cell, *was, same, seen, noted.count))
    return found


def test_without_a_met_cancel_every_record_is_as_before(table: Seen) -> None:
    """정지가 만난 취소가 없으면 부름과 때와 물음과 알림이 글자까지 같다."""
    alone = [row for row in table if row[-1] == 0]
    assert len(alone) > 100
    changed = [cell.name for cell, mark, *_, seen, _ in alone if record(seen) != mark]
    assert changed == []


def test_what_the_broker_took_is_confirmed_as_before(table: Seen) -> None:
    """증권사가 취소한 것이면 거짓 실패도, 물은 때도, 요청과 남은 주문의 수도 같다.

    한도 하나에 주문이 60부터면 처음의 취소만으로 확인의 기한을 넘겨 전에도 거짓이 난다.
    """
    taken = [
        (cell, was, told(seen))
        for cell, _, _, was, _, seen, _ in table
        if DONE == cell.answer
    ]
    assert len(taken) == 72
    assert sum(was[0] == 0 for _, was, _ in taken) == 64
    assert [(cell.name, was, now) for cell, was, now in taken if was != now] == []


def test_no_more_orders_are_left_open_than_before(table: Seen) -> None:
    """끝까지 열린 채 남는 주문이 느는 칸이 없다."""
    pairs = [
        (cell.name, was[3], told(seen)[3]) for cell, _, _, was, _, seen, _ in table
    ]
    assert [name for name, was, now in pairs if now > was] == []


def test_no_account_skips_another_round(table: Seen) -> None:
    """만난 것이 더해져도 어느 회차도 새로 건너뛰거나 옮겨지지 않는다."""
    assert sum(cell.long for cell, *_ in table) == 16
    assert [cell.name for cell, *_, same, _, _ in table if not same] == []


def test_every_repeat_is_as_early_as_before(table: Seen) -> None:
    """주문마다 몇 번째의 다시 취소도, 정지마다 첫 다시 취소도 늦지 않는다."""
    earlier = 0
    for cell, _, before, _, _, seen, _ in table:
        for index, (was, now) in enumerate(zip(before, again(seen), strict=True)):
            assert len(now) >= len(was), (cell.name, index)
            for a, b in zip(was, now, strict=False):
                assert b <= a + SHARE, (cell.name, index, was, now)
            for halt in cell.covering(index):
                first = [t for t in was if t >= halt - SHARE]
                mine = [t for t in now if t >= halt - SHARE]
                if first:
                    assert mine[0] <= first[0] + SHARE, (cell.name, index, was, now)
                    earlier += mine[0] < first[0] - 30.0
    assert earlier > 200


def test_only_a_met_cancel_moves_and_only_once_a_round(table: Seen) -> None:
    """더해진 다시 취소는 정지에 이은 회차의 것이고, 한 회차에 두 번은 없다."""
    for cell, _, before, _, _, seen, _ in table:
        for index, (was, now) in enumerate(zip(before, again(seen), strict=True)):
            if cell.orders[index][1] == REFUSED:
                assert len(now) == len(was), (cell.name, index)
            assert all(b - a >= 45.0 for a, b in zip(now, now[1:], strict=False)), (
                cell.name,
                index,
                now,
            )


async def test_the_first_repeat_is_in_the_next_round(tmp_path: Path) -> None:
    """확인이 끝난 뒤의 회차다. 회차의 때에 아직 맡고 있으면 전과 같은 그다음 회차다."""
    for number, (at, how) in enumerate(
        (at, how) for at in (1.5, 20.0, 56.0, 59.5) for how in (STOP, SUSPEND, KILL)
    ):
        seen = await sent_cell(
            tmp_path / f"{number}.db",
            [(at - 1.0, STRATEGY, 0), (at, how, 0)],
            limits(3),
            sure=False,
            answer=OPEN,
            horizon=130.0,
        )
        ticks = (120.0,) if at == 59.5 else (60.0, 120.0)
        for index, times in enumerate(again(seen)):
            due = [tick + 0.1 * index for tick in ticks]
            assert times == [pytest.approx(t, abs=0.11) for t in due], (at, how)


async def test_a_confirm_ending_with_the_round_loses_nothing(tmp_path: Path) -> None:
    """확인의 끝이 회차의 때를 잘게 가로질러도 다음이나 그다음 회차에 든다."""
    met = set()
    for step in range(16):
        begin = round(56.3 + 0.05 * step, 2)
        seen = await sent_cell(
            tmp_path / f"{step}.db",
            [(begin, STRATEGY, 0), (begin + 1.0, STOP, 0)],
            limits(3),
            sure=False,
            answer=OPEN,
            horizon=190.0,
        )
        for times in again(seen):
            ticks = [round(t / 60.0) for t in times]
            assert ticks in ([1, 2, 3], [2, 3]), (begin, times)
            met.add(ticks[0])
    assert met == {1, 2}


@pytest.mark.deadline_fact("step", "한도 하나에서 처음의 취소들이 단계의 기한을 넘긴다")
@pytest.mark.parametrize("others", [10, 20, 30])
async def test_what_does_not_fit_waits_for_the_next_round(
    tmp_path: Path, others: int
) -> None:
    """다음 회차의 때에 가까우면 남은 것은 넘긴다. 넘긴 것은 전과 같은 회차에 나간다.

    정지가 만난 것은 아홉이다. 정지가 스스로 낸 나머지는 전처럼 그다음 회차다.
    """

    def arrange(cell: SentCell) -> None:
        cell.desk.broker._rate_limit_per_window = 1

    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0), (195.0, STRATEGY, 1), (215.0, STOP, 1)],
        [*limits(others), *[("L", OK, 1)] * 16],
        sure=False,
        answer=OPEN,
        horizon=375.0,
        arrange=arrange,
    )
    firsts = [times[0] for times in again(seen)[others:]]
    now = [at for at in firsts if at < 300.0]
    assert all(at <= 240.0 + 25.0 + 1.3 for at in now)
    assert all(300.0 <= at < 375.0 for at in firsts if at not in now)
    assert len(now) == {10: 13, 20: 3, 30: 0}[others]


@pytest.mark.parametrize("window", [1, 2, 3])
async def test_a_halt_beside_it_waits_as_in_any_round(
    tmp_path: Path, window: int
) -> None:
    """그 회차와 겹친 정지의 첫 취소와 답은 뒤의 보통의 회차와 겹친 때와 같다."""
    late: dict[float, list[tuple[float, ...]]] = {60.0: [], 120.0: []}
    begin = round(50.4 - 11.5 / window, 1)
    for tick, step in ((tick, step) for tick in late for step in range(14)):
        at = round(tick + 0.03 + 0.37 * step, 2)

        def arrange(cell: SentCell) -> None:
            cell.desk.broker._rate_limit_per_window = window

        seen = await sent_cell(
            tmp_path / f"{at}.db",
            [(begin, STRATEGY, 0), (51.0, STOP, 0), (at, STOP, 1)],
            [*limits(10), ("L", OK, 1), ("L", OK, 1)],
            sure=False,
            answer=OPEN,
            horizon=at + 8.0,
            arrange=arrange,
        )
        waits = [times[0] - at for times in seen.times[10:]]
        late[tick].append((*waits, seen.returned["stop 1"] - at))
    first, second = (
        [max(column) for column in zip(*rows, strict=True)] for rows in late.values()
    )
    assert first == [pytest.approx(value, abs=0.11) for value in second]
    assert first[0] > 0.7


@pytest.mark.parametrize("size", [1, 3])
async def test_an_order_that_ended_is_not_sent(tmp_path: Path, size: int) -> None:
    """정지 뒤 회차 앞에 끝난 주문과 확인이 취소됨으로 끝낸 주문."""

    def arrange(cell: SentCell) -> None:
        one = cell._one

        async def turn(at: float, how: str, number: int) -> None:
            if how != "ends":
                await one(at, how, number)
                return
            await cell._until(at)
            await cell.desk.tracker.mark_terminal(cell.ids[number], "filled")

        cell._one = turn  # type: ignore[method-assign]

    for number, answer in enumerate((OPEN, DONE)):
        seen = await sent_cell(
            tmp_path / f"{number}.db",
            [(0.0, STRATEGY, 0), (1.0, STOP, 0), (30.0, "ends", 0)],
            limits(size),
            sure=False,
            answer=answer,
            horizon=100.0,
            arrange=arrange,
        )
        due = 0 if answer == DONE else 1
        assert [len(t) for t in again(seen)] == [0] + [due] * (size - 1)


async def test_a_bot_that_started_again_keeps_its_order(tmp_path: Path) -> None:
    def arrange(cell: SentCell) -> None:
        one = cell._one

        async def turn(at: float, how: str, number: int) -> None:
            if how != "start":
                await one(at, how, number)
                return
            await cell._until(at)
            manager: Any = cell.desk.manager
            await manager.start_bot(cell.bots[number].bot_id)

        cell._one = turn  # type: ignore[method-assign]

    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STRATEGY, 0), (1.0, STOP, 0), (30.0, "start", 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=130.0,
        arrange=arrange,
    )
    assert again(seen) == [[]]


@pytest.mark.parametrize(
    ("token", "others"), [(24.0, (1, 10, 19)), (30.0, (1, 4, 13)), (34.0, (4, 13))]
)
async def test_waiting_for_the_token_of_another_account_costs_no_round(
    tmp_path: Path, token: float, others: tuple[int, ...]
) -> None:
    """같은 앱 키의 다른 계좌의 갱신을 기다린 뒤 제 것을 받아도 전과 같다."""
    for count in others:
        path = tmp_path / f"{count}.db"
        seen = await _slow_cell(path, count, 1, token=token, took=19.8)
        assert seen[:2] == [240, 300], count


async def test_an_order_outside_the_mark_is_not_sent(tmp_path: Path) -> None:
    """정지가 만난 뒤 그 봇의 대상에서 빠진 주문은 다음 회차도 보내지 않는다."""

    def arrange(cell: SentCell) -> None:
        one = cell._one

        async def turn(at: float, how: str, number: int) -> None:
            if how != "drop":
                await one(at, how, number)
                return
            await cell._until(at)
            manager: Any = cell.desk.manager
            assert set(manager.met) == set(cell.ids)
            executor = manager._executors[cell.bots[0].bot_id]
            left = executor.mark.orders - {cell.ids[number]}
            executor._mark = replace(executor.mark, orders=left)

        cell._one = turn  # type: ignore[method-assign]

    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STRATEGY, 0), (1.0, STOP, 0), (30.0, "drop", 1)],
        limits(2),
        sure=False,
        answer=OPEN,
        horizon=130.0,
        arrange=arrange,
    )
    kept, dropped = again(seen)
    assert [round(at) for at in kept] == [60, 120]
    assert dropped == []


async def test_a_bot_that_starts_just_before_the_send_keeps_its_order(
    tmp_path: Path,
) -> None:
    """회차가 대상으로 읽은 뒤 보내기 직전에 다시 시작한 봇의 주문은 보내지 않는다."""
    started: list[float] = []

    def arrange(cell: SentCell) -> None:
        manager: Any = cell.desk.manager
        still = manager._still_open

        async def opened(order_id: str) -> bool:
            if cell.now() >= 60.0 and not started:
                started.append(cell.now())
                await manager.start_bot(cell.bots[0].bot_id)
            return bool(await still(order_id))

        manager._still_open = opened

    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STRATEGY, 0), (1.0, STOP, 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=130.0,
        arrange=arrange,
    )
    assert started == [60.0]
    assert again(seen) == [[]]


async def test_a_confirm_that_never_ends_still_leaves_every_other_round(
    tmp_path: Path,
) -> None:
    """남는 한계: 회차의 때마다 확인이 맡고 있으면 한 회차씩 지나간다. 전과 같다."""
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STRATEGY, 0), (1.0, STOP, 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=250.0,
        arrange=busy,
    )
    [times] = again(seen)
    assert times[0] == pytest.approx(120.0, abs=0.1)
    assert max(b - a for a, b in zip(times, times[1:], strict=False)) == pytest.approx(
        120.0, abs=0.2
    )


async def test_a_delete_marks_nothing(tmp_path: Path) -> None:
    """쉬던 봇의 삭제가 만난 것은 적지 않아, 멈춘 정지의 회차대로 나간다."""
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0), (1.0, DELETE, 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=100.0,
    )
    assert seen.returned["delete 0"] < 10.0
    assert again(seen) == [[]]


@pytest.mark.parametrize(("begin", "due"), [(1.0, 60.0), (58.5, 120.0)])
async def test_a_refused_repeat_is_not_tried_twice_and_nothing_stays_noted(
    tmp_path: Path, begin: float, due: float
) -> None:
    """넘긴 것이 뒤의 회차에서 거부돼도 그 회차에 한 번이고, 적은 것이 남지 않는다."""
    cells: list[SentCell] = []

    def arrange(cell: SentCell) -> None:
        cells.append(cell)
        one = cell._one

        async def turn(at: float, how: str, number: int) -> None:
            if how != "refuse":
                await one(at, how, number)
                return
            await cell._until(at)
            cell.orders[number] = ("L", REFUSED, 0)

        cell._one = turn  # type: ignore[method-assign]

    seen = await sent_cell(
        tmp_path / "a.db",
        [(begin, STRATEGY, 0), (begin + 1.0, STOP, 0), (59.8, "refuse", 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=due + 10.0,
        back=1000.0,
        arrange=arrange,
    )
    assert again(seen) == [[pytest.approx(due, abs=0.1)]]
    manager: Any = cells[0].desk.manager
    assert manager.met == {}


@pytest.mark.parametrize("twice", [True, False])
async def test_two_ends_of_one_order_release_its_money_once(
    tmp_path: Path, twice: bool
) -> None:
    """받아들인 대가: 맡긴 취소마다 「취소됨」과 기록의 행이 나고 돈은 한 번이다."""
    rows: list[int] = []

    def arrange(cell: SentCell) -> None:
        asked, play = cell._list, cell.play

        async def later(since: str) -> list[dict[str, Any]]:
            cell.answer = DONE if cell.now() > 2.0 else OPEN
            return await asked(since)

        async def played(plan: Any, horizon: float) -> Sent:
            seen = await play(plan, horizon)
            for name in ("trades", "treasury_transactions"):
                row = await cell.desk.db.fetch_one(f"SELECT count(*) AS n FROM {name}")
                assert row is not None
                rows.append(row["n"])
            rows.append(int(cell.desk.treasury.get_summary()["total_available"]))
            return seen

        cell.desk.broker.cancel_ends = later
        cell.play = played  # type: ignore[method-assign]

    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STRATEGY, 0), *([(0.5, STRATEGY, 0)] if twice else [])],
        limits(1),
        sure=False,
        answer=OPEN,
        arrange=arrange,
    )
    ends = [e for e in seen.events if "OrderCancelledEvent" in e]
    assert len(ends) == rows[0] == (2 if twice else 1)
    assert seen.reserved == 0.0
    assert rows[1:] == [1, 1_000_000]


@pytest.mark.parametrize(
    ("config", "limit"),
    [
        ({}, 35.0),
        ({"timeout.order": 20}, 45.0),
        ({"timeout.auth": 30}, 75.0),
        ({"timeout.order": 50, "timeout.query": 30}, 100.0),
    ],
)
def test_the_adapter_tells_the_limits_it_uses(
    config: dict[str, int], limit: float
) -> None:
    made = KISDomesticAdapter(
        {"app_key": "k", "app_secret": "s", "account_no": "1234567801", **config}
    )
    used = 2 * made._timeout_auth + made._timeout_order + made._timeout_query
    assert made.answer_limit == limit == used


async def _slow_cell(
    path: Path,
    others: int,
    window: int,
    order: float = 10.0,
    token: float | None = None,
    took: float = 9.9,
) -> list[int]:
    """만난 주문 넷의 다시 취소가 답하지 않는 계좌의, 만난 회차부터 회차가 시작한 때.

    ``order`` 는 그 계좌의 주문의 제한이다. 어댑터의 값으로 준다. ``token`` 이 있으면
    만난 회차의 그 초부터 첫 요청이 토큰을 새로 받느라 ``took`` 초를 쓴다.
    """
    cells: list[SentCell] = []

    def arrange(cell: SentCell) -> None:
        broker = cell.desk.broker
        more = order - broker._timeout_order
        broker.answer_limit = getattr(broker, "answer_limit", 0.0) + more
        broker._rate_limit_per_window, broker._timeout_order = window, order
        cells.append(cell)
        one, ready, renewed = cell._one, broker._ensure_authenticated, []

        async def renew() -> None:
            if token is not None and not renewed and cell.now() >= 240.0 + token:
                renewed.append(cell.now())
                await cell.sleeps.sleep(took)
            await ready()

        broker._ensure_authenticated = renew

        async def turn(at: float, how: str, number: int) -> None:
            if how != "silent":
                await one(at, how, number)
                return
            await cell._until(at)
            cell.orders[others:] = [("L", SILENT, 1)] * 4

        cell._one = turn  # type: ignore[method-assign]

    await sent_cell(
        path,
        [(0.0, STOP, 0), (220.4, STRATEGY, 1), (226.0, STOP, 1), (232.0, "silent", 0)],
        [*limits(others), *[("L", OK, 1)] * 4],
        sure=False,
        answer=OPEN,
        horizon=370.0,
        back=1000.0,
        arrange=arrange,
    )
    return [round(at) for at in cells[0].seen.rounds if at > 230.0]


@pytest.mark.deadline_fact("step", "한도 하나에서 처음의 취소들이 단계의 기한을 넘긴다")
@pytest.mark.parametrize(
    ("window", "token", "others"),
    [
        (1, 36.0, (20, 28, 30)),
        (1, 43.0, (20, 30, 38)),
        (2, 43.0, (61, 76)),
    ],
)
async def test_a_token_renewed_in_the_round_costs_no_round(
    tmp_path: Path, window: int, token: float, others: tuple[int, ...]
) -> None:
    """토큰을 새로 받는 데 제한을 거의 다 써도 전과 같이 300초의 회차가 돈다."""
    for count in others:
        path = tmp_path / f"{count}.db"
        assert await _slow_cell(path, count, window, token=token) == [240, 300], count


async def test_a_broker_that_cannot_connect_does_not_cut_the_round(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """연결된 어댑터가 없으면 넘긴다. 회차가 끊기지 않고 남은 주문의 알림이 나간다."""

    def arrange(cell: SentCell) -> None:
        accounts: Any = cell.desk.accounts
        real = accounts.get_broker

        async def down(account_id: str) -> Any:
            if cell.now() < 50.0:
                return await real(account_id)
            raise ConnectionError("연결하지 못함")

        async def cached(_: str) -> Any:
            return cell.desk.broker if cell.now() < 50.0 else None

        accounts.get_broker, accounts.get_cached_broker = down, cached

    seen = await sent_cell(
        tmp_path / "down.db",
        [(0.5, STRATEGY, 0), (1.5, STOP, 0)],
        limits(3),
        sure=False,
        answer=OPEN,
        horizon=130.0,
        arrange=arrange,
    )
    assert "남은 주문의 회차 실패" not in caplog.text
    assert STILL in [title for _, title, _ in seen.notices]


@pytest.mark.deadline_fact("step", "한도 하나에서 처음의 취소들이 단계의 기한을 넘긴다")
@pytest.mark.parametrize(
    ("window", "others"), [(1, (34, 37, 38, 39, 40, 41, 42, 43, 44)), (2, (76, 82, 88))]
)
async def test_an_answer_that_never_comes_costs_no_round(
    tmp_path: Path, window: int, others: tuple[int, ...]
) -> None:
    """답이 없는 요청이 제한을 다 써도 전과 같이 300초의 회차가 돌고 다음을 건너뛴다."""
    for count in others:
        seen = await _slow_cell(tmp_path / f"{count}.db", count, window)
        assert seen == [240, 300], count


@pytest.mark.deadline_fact("step", "한도 하나에서 처음의 취소들이 단계의 기한을 넘긴다")
@pytest.mark.parametrize(
    ("order", "others"),
    [
        (20.0, (24, 28, 29, 30, 31, 33, 35, 38, 41)),
        (40.0, (4, 8, 12, 13, 16)),
        (55.0, (1, 4, 20)),
        (70.0, (1, 4, 20)),
    ],
)
async def test_a_longer_limit_of_an_account_costs_no_round_either(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    order: float,
    others: tuple[int, ...],
) -> None:
    """넘기는 때가 그 계좌의 제한을 따른다. 제한의 합이 간격 이상이면 모두 넘긴다."""
    real = _halt_lanes._Slow

    def slow(sleeps: Any, answer: Any, took: float) -> Any:
        return real(sleeps, answer, order if took == 10.0 else took)

    monkeypatch.setattr(_halt_lanes, "_Slow", slow)
    for count in others:
        seen = await _slow_cell(tmp_path / f"{count}.db", count, 1, order)
        assert seen[:2] == [240, 300], count


async def test_an_order_named_by_the_mark_is_sent_once_a_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """정지의 표지가 ID로 든 주문을 계좌의 정지가 또 만나도 한 회차에 한 번이다."""
    checked: list[int] = []

    async def both(desk: Any, hands: Hands, _: int) -> None:
        manager, confirm, cancel = (
            desk.manager,
            desk.gateway._confirm,
            desk.broker.cancel_order,
        )
        gate = asyncio.Event()

        async def nap(seconds: float) -> None:
            await gate.wait()
            hands.clock.advance(seconds)

        async def ordered(number: str, **more: Any) -> bool:
            assert await cancel(number, **more)
            desk.exchange.orders[number].open = True
            raise CancelUnconfirmedError("주문 전송 완료", number=f"C{number}")

        async def ended() -> None:
            gate.set()
            lines = confirm._lines.values()
            await until(lambda: not any(x.waiting for x in lines), "확인의 끝")
            gate.clear()

        confirm._sleep, desk.broker.cancel_order = nap, ordered
        manager.set_cancel_confirm(confirm)
        opened = await desk.open_orders()
        for order in opened:
            await desk.bus.publish(
                OrderCancelEvent(
                    account_id=order.account_id,
                    bot_id=order.bot_id,
                    strategy_id=order.strategy_id,
                    order_id=order.order_id,
                    reason="test",
                )
            )
        try:
            await desk.suspend()
            wanted = {order.order_id for order in opened}
            assert set(manager.met) == wanted
            seen = retries(desk)
            for number in range(3):
                await ended()
                place = len(seen)
                await rounds(desk, hands, 1)
                sent = Counter(event.order_id for event in seen[place:])
                assert sent == dict.fromkeys(wanted, 1), number
                assert manager.met == {}
            checked.append(len(wanted))
        finally:
            gate.set()

    monkeypatch.setattr(_halt_mark_table, "rounds", both)
    cells = [
        cell
        for cell in _halt_mark_table.CELLS
        if cell[0] != UNSENT and tracked(cell) and cell[4] in (STAY, REBOOT)
    ]
    for number, cell in enumerate(cells):
        hands = Hands(tmp_path / f"{number}.db")
        with clock.use_clock(hands.clock):
            try:
                async with asyncio.timeout(30.0):
                    await walked(hands, cell)
            finally:
                for desk in reversed(hands.opened):
                    if desk.db._writer is not None:
                        await desk.shut()
    assert len(checked) == len(cells) > 60
