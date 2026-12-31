"""날짜의 기준이 공개 자료와 다른 증권사 셋의 자정 뒤의 주문 (#4031, 스펙 18의 5.4절).

실전의 전제만 선 실전의 해외 어댑터다. 근거의 목록은 비어 있다. 틀은
``_unseen_orders`` 의 ``premised`` 이고 번호는 다시 쓰이지 않는다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ante.broker.fill_scheduler import FillReconcileScheduler
from tests.unit import _unseen_orders as table
from tests.unit._unfit_rig import HELD
from tests.unit._unseen_orders import LOST, number

LATE = "한국의 자정의 뒤"
LONE = [(LATE, 4)]
"자정 뒤의 주문 하나. 이웃한 주문의 감시가 본 조회를 돌리지 않는다."
SPLIT = "응답은 현지, 거름은 한국"
ENDS = {0: "e", 4: "x", 10: "f"}
type Seen = tuple[str, list[tuple[str, int]], dict[str, Any]]


async def _worlds(
    folder: Path, world: str, polls: int, *, control: bool = False, proved: bool = False
) -> list[Seen]:
    """그 세계의 칸마다 주문을 함께 둔 것과 하나만 둔 것. 대조군은 앞의 것만이다."""
    found = []
    for cell in table.PREMISE_CELLS:
        _, where, count, _, _ = cell.split(" / ")
        if (where, int(count)) != (world, polls):
            continue
        for lines in [LOST] if control else [LOST, LONE]:
            room = folder / f"{len(found)}"
            room.mkdir()
            seen = await table.premised(room, cell, lines, proved=proved)
            found.append((cell, lines, seen))
    assert len(found) == len(table.BOOTS) * 2 * (1 if control else 2)
    return found


def _wrongs(lines: list[tuple[str, int]], seen: dict[str, Any]) -> set[str]:
    """스펙의 한계의 글에서 어긋난 것의 이름. 폴의 차례는 다시 띄운 뒤부터 센다."""
    wrong = set()
    today, letters = seen["same_day"], seen["letters"]
    for at, (when, filled) in enumerate(lines):
        mine = [one[at] for one in letters]
        for poll, letter in enumerate(mine):
            if when == LATE and poll < today:
                if seen["since"][poll] >= 3 and not letter.isupper():
                    wrong.add("셋째 폴")
            elif poll >= today and not (letter.isupper() or letter == ENDS[filled]):
                wrong.add("다음 날의 첫 본 조회를 지났다")
        if mine[-1].islower() and seen["done"][at] != filled:
            wrong.add("적힌 체결이 다르다")
        held = "".join("H" if letter.isupper() else "-" for letter in mine)
        told = any(HELD == t and number(at) in text for t, text in seen["told"])
        if "HHH" in _by_boot(held, seen["since"]) and not told:
            wrong.add("알리지 않았다")
        if when != LATE and "H" in held:
            wrong.add("자정의 앞의 주문을 보류했다")
    if "." in seen["unknown"] or len(seen["unknown"].split()) != len(lines):
        wrong.add("모르는 주문이 끝났다")
    if any(not order.startswith("ord-") for order in seen["traded"]):
        wrong.add("모르는 주문에 붙었다")
    return wrong


def _by_boot(held: str, since: list[int]) -> str:
    """다시 띄운 자리를 띄어 쓴 것."""
    return "".join(
        (" " if first == 1 else "") + letter
        for letter, first in zip(held, since, strict=True)
    )


WORLD_POLLS = [(w, p) for w in table.WORLDS for p in (0, 1, 2, 3, 5)]


@pytest.mark.parametrize(("world", "polls"), WORLD_POLLS)
async def test_an_order_after_the_korean_midnight_is_held_or_applied_in_every_world(
    tmp_path: Path, world: str, polls: int
) -> None:
    """실전의 전제만 선 실전의 어댑터다. 이어진 폴 셋에 없으면 셋째 폴에서 보류돼 있고,
    그 앞에 보이면 맞게 반영된다. 다음 날의 첫 본 조회를 그냥 지난 주문은 없다."""
    for cell, lines, seen in await _worlds(tmp_path, world, polls):
        assert (seen["is_paper"], seen["proofs"]) == (False, frozenset())
        assert _wrongs(lines, seen) == set(), (cell, lines)


async def test_a_day_of_few_polls_tells_nothing_and_applies_on_the_next(
    tmp_path: Path,
) -> None:
    """스펙의 한계다. 질의만 한국의 날짜로 거르면 그날의 폴이 셋이 안 될 때 보류도 그
    알림도 없이 다음 날의 첫 본 조회가 반영한다. 보류된 것은 새 주문이나 다시 띄움이
    있어야 풀린다."""
    spec = table.BEFORE.parents[2] / "docs/specs/broker-adapter/18-fill-recovery.md"
    said = " ".join(spec.read_text("utf-8").split())
    assert "그날 이어진 온전한 폴이 셋이 안 되면, 보류와 그 알림 없이 다음 날의" in said
    assert "다음 날에 다른 주문이 있어 본 조회가 돌거나 서버를 다시 띄우면 반영" in said
    ends = {}
    for name, polls, boot, after in (
        ("짧은 날", 2, table.QUIET, table.ALONE),
        ("긴 날", 3, table.QUIET, table.ALONE),
        ("긴 날, 새 주문", 3, table.QUIET, table.FOLLOWED),
        ("긴 날, 다시 띄움", 3, table.AFTER, table.ALONE),
    ):
        room = tmp_path / name
        room.mkdir()
        cell = f"{table.PREMISE} / {SPLIT} / {polls} / {boot} / {after}"
        seen = await table.premised(room, cell, LONE)
        told = any(title == HELD for title, _ in seen["told"])
        ends[name] = ("".join(seen["letters"]), told)
    assert ends == {
        "짧은 날": ("ooxxxxxxx", False),
        "긴 날": ("ooOOOOOOOO", True),
        "긴 날, 새 주문": ("ooOxxxxxxx", False),
        "긴 날, 다시 띄움": ("ooOOOOxxxx", True),
    }


@pytest.mark.parametrize("world", [w for w in table.WORLDS if w != SPLIT])
@pytest.mark.parametrize(
    ("boot", "after"), [(table.QUIET, table.FOLLOWED), (table.AFTER, table.ALONE)]
)
async def test_a_row_of_the_korean_date_stays_held_whatever_follows(
    tmp_path: Path, world: str, boot: str, after: str
) -> None:
    """스펙의 한계다. 행의 날짜가 한국의 것이면 새 주문도 다시 띄움도 풀지 못한다."""
    spec = table.BEFORE.parents[2] / "docs/specs/broker-adapter/18-fill-recovery.md"
    said = " ".join(spec.read_text("utf-8").split())
    assert "행의 날짜가 한국의 것이면 다른 주문이 있거나 다시 띄워도 풀리" in said
    for filled in (0, 4, 10):
        room = tmp_path / f"{filled}"
        room.mkdir()
        cell = f"{table.PREMISE} / {world} / 3 / {boot} / {after}"
        seen = await table.premised(room, cell, [(LATE, filled)])
        assert (seen["letters"][-1], seen["done"]) == ("O", [0.0]), filled


async def test_control_the_third_poll_is_wrong_without_the_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(FillReconcileScheduler, "_hold_unseen", nothing)
    for at, world in enumerate(table.WORLDS):
        room = tmp_path / f"{at}"
        room.mkdir()
        found = [
            _wrongs(*one[1:]) for one in await _worlds(room, world, 3, control=True)
        ]
        assert any("셋째 폴" in wrong for wrong in found), world


async def test_control_a_listed_date_ends_the_unknown_orders(tmp_path: Path) -> None:
    """공개 자료로 날짜의 근거를 목록에 올리지 않는 까닭이다."""
    for at, world in enumerate(table.WORLDS):
        room = tmp_path / f"{at}"
        room.mkdir()
        for _, lines, seen in await _worlds(room, world, 0, control=True, proved=True):
            assert "모르는 주문이 끝났다" in _wrongs(lines, seen)
