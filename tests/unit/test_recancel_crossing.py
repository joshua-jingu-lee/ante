"""취소의 줄이 회차의 때를 가로지를 때 다시 보낸 것이 남을 늦추지 않는다 (#3965 5b).

스펙: ``docs/specs/bot/03-design-decisions.md`` 「남은 주문의 다시 취소」. 칸과 견줌은
``_crossing_table`` 이다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.gateway.cancel_confirm import CancelConfirm
from tests.unit._crossing_table import OTHERS, SIZES, Row, broken, ends, grid, measure

BEFORE = Path(__file__).parents[1] / "fixtures" / "crossing_before.json"
ENDS = BEFORE.with_name("crossing_ends_before.json")
type Table = dict[str, tuple[Row, Row]]


@pytest.fixture(scope="module", params=[1, 2, 3])
def table(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Table:
    """그 한도의 칸마다 (고치기 전, 지금)."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert before.keys() == {cell.name for cell in grid()}
    cells = [cell for cell in grid() if cell.window == request.param]
    assert {cell.size for cell in cells if not cell.others} >= set(SIZES[:3])
    assert request.param != 3 or len(cells) == 68
    now = asyncio.run(measure(tmp_path_factory.mktemp("crossing"), cells))
    return {name: (before[name], row) for name, row in now.items()}


def test_a_line_across_the_round_loses_nothing(table: Table) -> None:
    """거짓 실패, 남은 주문, 예약, 회차의 때, 다시 취소의 때가 나빠지지 않는다."""
    assert sum(now["만남"] > 0 for _, now in table.values()) > len(table) - 3
    assert any(was["거짓"] > 0 for was, _ in table.values())
    found = {name: broken(was, now) for name, (was, now) in table.items()}
    assert {name: worse for name, worse in found.items() if worse} == {}


def test_what_is_promised_where_the_confirmation_opens(table: Table) -> None:
    """보장하는 것: 남는 주문과 예약, 사라진 회차, 한 회차에 두 번이 늘지 않는다."""
    for name, (was, now) in table.items():
        assert now["열림"] <= was["열림"], name
        assert now["예약"] <= was["예약"], name
        assert set(was["회차"]) <= set(now["회차"]), name
        assert "두 번" not in broken(was, now), name


async def test_when_one_order_ends_is_not_promised(tmp_path: Path) -> None:
    """보장하지 않는 것: 어떤 주문은 뒤의 회차에서 전보다 늦게 끝난다.

    스펙의 「어떤 주문은 전보다 늦게 끝날 수 있다」의 짝이다. 늦은 주문이 없어져 붉으면
    그 문장을 지울지 본다. 그때마다 열린 주문은 전보다 많지 않다.
    """
    before = json.loads(ENDS.read_text(encoding="utf-8"))
    was = before["닫힘"]
    now, seen, rounds = await ends(tmp_path / "a.db")
    late = [n for n, (a, b) in enumerate(zip(was, now, strict=True)) if b > a + 1.0]
    assert late == [42, 43]
    assert sum(b < a - 1.0 for a, b in zip(was, now, strict=True)) > 100
    assert seen.orders.count("open") == OTHERS
    assert set(before["회차"]) <= {round(at) for at in rounds}
    for moment in sorted({*was, *now}):
        assert sum(at <= moment for at in now) >= sum(at <= moment for at in was)


def test_neither_a_first_cancel_nor_an_answer_is_later(table: Table) -> None:
    """줄의 주문의 첫 취소와 정지의 답은 전과 같은 때다."""
    for name, (was, now) in table.items():
        assert now["첫"] == pytest.approx(was["첫"], abs=0.15), name
        assert now["답"] == pytest.approx(was["답"], abs=0.15), name


def test_what_the_halt_met_is_still_early_in_a_quiet_account(table: Table) -> None:
    """줄이 회차의 앞에 있어도 만난 것이 앞당겨지는 칸이 있다."""
    pairs = [pair for row in table.values() for pair in zip(*(r["다시"] for r in row))]
    assert sum(bool(mine) and mine != was for was, mine in pairs) > 0


async def test_either_a_sent_or_a_held_cancel_of_another_makes_it_busy() -> None:
    """나가 있는 것만 있어도, 남이 맡긴 것만 있어도 참이다. 계좌마다 따로다."""
    confirm = CancelConfirm(None, lambda _: asyncio.sleep(0))
    assert not confirm.busy("acc", set())
    with confirm.underway("acc"):
        assert confirm.busy("acc", {"mine"})
        assert not confirm.busy("other", set())
    assert not confirm.busy("acc", set())

    async def end(_: str) -> None:
        return None

    order: Any = SimpleNamespace(account_id="acc", order_id="mine")
    confirm.hand(order, end)
    try:
        assert not confirm.busy("acc", {"mine", "more"})
        assert confirm.busy("acc", {"more"})
        assert not confirm.busy("other", set())
    finally:
        await confirm.close()
