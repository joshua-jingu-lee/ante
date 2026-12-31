"""실제 해외 어댑터의 취소를 태워도 다시 보내기의 표가 선다 (#3965 5b와 5c).

칸은 ``_crossing_table`` 과 ``_next_round_table`` 의 것이고, 확인이 열리는 계좌의 한도의
것만 고른다(``contracts/test_cancel_confirm_limit.py``). 견주는 앞은 같은 어댑터에서
정지가 만난 것을 적지 않는 것이다.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.unit._crossing_table import broken, grid, measure
from tests.unit._halt_lanes import OK, REFUSED, SILENT
from tests.unit._next_round_table import Noted, told
from tests.unit._next_round_table import measure as next_measure
from tests.unit._next_round_table import row as next_row
from tests.unit._next_round_table import taken as next_taken
from tests.unit._overseas_lanes import Lane, riding
from tests.unit._sent_cancels import DONE, STOP, SentCell, sent_cell

LIMIT = 3
CROSSING = [c for c in grid() if (c.window, c.size, c.part) == (LIMIT, 92, 0.6)]
FOLLOWING = [c for c in next_taken() if (c.window, c.other) == (LIMIT, 40)]


class Ridden:
    """두 표의 칸과 그 어댑터들. ``met`` 이 아니면 정지가 만난 것을 적지 않는다."""

    def __init__(self, folder: Path, *, once_only: bool, met: bool) -> None:
        def forgotten(noted: Noted, *_: object) -> None:
            noted.count += 1

        self.lanes: list[Lane] = []
        folder.mkdir()
        with pytest.MonkeyPatch.context() as patched:
            watch = riding(SentCell._watch, self.lanes, once_only)
            patched.setattr(SentCell, "_watch", watch)
            if not met:
                patched.setattr(Noted, "__setitem__", forgotten)
            self.rows = asyncio.run(measure(folder, CROSSING))
            self.rounds = asyncio.run(next_measure(folder, FOLLOWING))


@pytest.fixture(scope="module", params=[False, True], ids=["taken", "refused"])
def pair(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Any:
    """(이미 받은 취소를 거부하는 증권사인가, 앞, 지금)."""
    folder = tmp_path_factory.mktemp("lanes")
    was, now = (
        Ridden(folder / str(met), once_only=request.param, met=met)
        for met in (False, True)
    )
    return request.param, was, now


def test_a_line_across_the_round_loses_nothing(pair: Any) -> None:
    """거짓 실패, 남은 주문, 예약, 회차와 다시 취소의 때가 나빠지지 않는다."""
    _, was, now = pair
    assert all(row["만남"] > 0 for row in now.rows.values()) and len(now.rows) == 5
    worse = {name: broken(was.rows[name], row) for name, row in now.rows.items()}
    assert {name: found for name, found in worse.items() if found} == {}


def test_what_the_halt_met_does_not_hurt_the_next_round(pair: Any) -> None:
    _, was, now = pair
    assert len(now.rounds) == 4
    for name, (seen, noted) in now.rounds.items():
        before, after = told(was.rounds[name][0]), told(seen)
        assert (after[0], after[3]) == (before[0], before[3]), name
        assert next_row(seen, noted)[3] == next_row(*was.rounds[name])[3], name


def test_each_cancel_is_at_most_one_request(pair: Any) -> None:
    """이미 받은 취소를 거부하는 증권사에서도 거부의 뒤에 더 나가는 요청이 없다."""
    once_only, was, now = pair
    for lane in (*was.lanes, *now.lanes):
        assert lane.requests.total() > 0
        assert all(lane.requests[n] <= lane.calls[n] for n in lane.requests)
    assert (sum(lane.refused for lane in now.lanes) > 100) is once_only


async def test_the_round_sends_again_what_was_refused_at_the_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """정지의 취소가 거부되면 되풀이하지 않고, 그 뒤의 회차가 내어 주문이 끝난다."""
    lanes: list[Lane] = []
    watch = riding(SentCell._watch, lanes, False)
    monkeypatch.setattr(SentCell, "_watch", watch)
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0)],
        [("L", REFUSED, 0)],
        sure=False,
        answer=DONE,
        horizon=290.0,
        back=20.0,
    )
    [[first, again]] = seen.times
    assert first < 20.0 < again
    assert (seen.orders, seen.reserved) == (["cancelled"], 0.0)


async def test_a_halt_answers_after_the_broker_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """정지의 답은 보낸 취소의 답의 뒤다."""
    watch = riding(SentCell._watch, [], False)
    monkeypatch.setattr(SentCell, "_watch", watch)
    answered = []
    for name, kind in (("quick", OK), ("silent", SILENT)):
        seen = await sent_cell(
            tmp_path / f"{name}.db",
            [(0.0, STOP, 0)],
            [("L", kind, 0)],
            sure=False,
            answer=DONE,
            horizon=60.0,
            back=5.0,
        )
        answered.append(seen.returned["stop 0"])
    quick, silent = answered
    assert quick < 5.0 < silent
