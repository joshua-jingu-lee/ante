"""접수의 시각: 적기와 재기와 꺼진 스위치, 켰을 때의 두 자리 (#3966, 스펙 09).

``_order_time_table`` 의 칸을 지금의 소스로 돌려 고치기 전의 기록과 견준다. 꺼진
스위치에서 다른 것은 재기의 로그 한 줄뿐이다. 켠 스위치는 시험에서만 켠다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ante.broker.kis_overseas import KISOverseasAdapter, same_minute
from ante.broker.kis_response import KISOrderOutput
from tests.unit import _order_time_table as table
from tests.unit._order_time_table import (
    BESIDE,
    BOOT,
    BOTH,
    CELLS,
    FAR,
    GAPS,
    HOUR,
    LATE,
    MINE,
    NO_ANSWER,
    OURS,
    SPLIT,
    STAY,
    THEIRS,
    brief,
    cancel,
    place,
    stamp,
)
from tests.unit._unfinished_rig import NOTICE
from tests.unit._unseen_orders import DAY, PAPER, US, YESTERDAY, counter
from tests.unit.kis_overseas_adapter_kit import overseas
from tests.unit.kis_overseas_orders import fill_row

OLD = json.loads(table.BEFORE.read_text(encoding="utf-8"))
SAID = "접수의 시각: "
SWITCH = "time_switch"
WRONG = "접수의 시각이 다르다"
SPEC = (
    Path(__file__).parents[2] / "docs/specs/broker-adapter/09-kis-overseas-adapter.md"
)

# ── 견줌의 함수 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("one", "other", "want"),
    [
        *[(stamp(0), stamp(h * HOUR), True) for h in (0, 9, -9, 13, -13, 14, -14)],
        *[(stamp(0), stamp(9 * HOUR + s), True) for s in (60, -60, 1)],
        *[(stamp(0), stamp(9 * HOUR + s), False) for s in (61, -61, 1800)],
        ("095930", "100030", True),
        ("095930", "100031", False),
        ("235959", "000059", True),
        ("235959", "000100", False),
        *[
            (stamp(0), bad, None)
            for bad in ("", "12345", "1234567", "12:345", " 12345")
        ],
        (stamp(0), "\uff11\uff12\uff13\uff14\uff15\uff16", None),
        ("", "", None),
    ],
)
def test_only_the_minutes_and_seconds_are_compared(
    one: str, other: str, want: bool | None
) -> None:
    assert same_minute(one, other) is want
    assert same_minute(other, one) is want


@pytest.mark.parametrize("raw", [None, 234030, ["234030"], ""])
def test_a_time_that_is_not_a_text_is_blank(raw: object) -> None:
    body = {"output": {"ODNO": MINE, "ORD_TMD": raw}}
    assert KISOrderOutput.from_body(body).order_time == ""
    assert KISOrderOutput.from_body({"output": []}).order_time == ""


# ── 꺼진 스위치 (R6) ────────────────────────────────────────────────────────


def _measured(world: str, boot: str) -> str:
    """재기의 로그의 답. 재지 않는 칸이면 빈 글이다. 손으로 적은 규칙이다."""
    if boot == BOOT or world.startswith((f"{THEIRS} 수량", f"{THEIRS} 종목")):
        return ""
    if world == NO_ANSWER or "빈 시각" in world:
        return "모름"
    if world.startswith(THEIRS) or "61초" in world or "30분" in world:
        return "다르다"
    return "맞는다"


@pytest.mark.parametrize("kind", [US, PAPER])
@pytest.mark.parametrize("boot", [STAY, BOOT, LATE])
async def test_only_the_line_of_the_measure_differs_from_before(
    tmp_path: Path, kind: str, boot: str
) -> None:
    cells = [c for c in CELLS if c.startswith(f"{kind} /") and c.endswith(f"/ {boot}")]
    assert len(cells) == len(table.WORLDS) == 54
    for cell, seen in (await table.table(tmp_path, cells)).items():
        assert brief(seen, without=SAID) == OLD[cell], cell
        lines = [line for line in seen["log"] if SAID in line]
        want = _measured(cell.split(" / ")[1], boot)
        assert [line.rsplit(" ", 1)[1] for line in lines if want] == [want] * bool(want)
        assert len(lines) == bool(want), cell


def test_the_switch_is_off_and_never_on_for_paper() -> None:
    assert KISOverseasAdapter.time_switch is False
    for is_paper in (False, True):
        made, _ = overseas(is_paper=is_paper)
        assert made.splits_by_time is False
        made.time_switch = True
        assert made.splits_by_time is not is_paper


# ── 켠 스위치 (R6-2) ────────────────────────────────────────────────────────


@pytest.mark.parametrize("filled", [4, 10])
async def test_a_row_of_another_time_is_not_ours(tmp_path: Path, filled: int) -> None:
    """값이 모두 같은 다른 주문의 체결은 붙지 않고 맞지 않는 주문으로 알려지며, 우리
    주문의 취소는 남은 수량을 싣는다. 끄면 붙는다."""
    for switch in (True, False):
        async with counter(tmp_path / f"{switch}.db", US) as desk:
            desk.broker.time_switch = switch
            await place(desk, stamp(0))
            desk.orders.rows = [fill_row(MINE, 10, filled, ord_tmd=stamp(FAR))]
            for _ in range(3):
                await desk.go()
            assert await desk.bought() == ([] if switch else [float(filled)])
            assert desk.titles() == ([NOTICE] if switch else [])
            assert (await desk.letters() == "o") is switch
            left = {4: "6", 10: "OrderNotFoundError"}[filled]
            assert await cancel(desk) == ("10" if switch else left)


LESS = {f"{THEIRS} 수량이 적은 {filled}" for filled in (4, 10)}
"켜면 붙지 않는 대신 보류도 서지 않는 세계."
OPENS = {(world, 2) for world in LESS}
"켠 스위치가 매수를 고치기 전보다 늦게 막는 (세계, 폴). 한 폴 늦게 온 칸뿐이다."


def _turns(world: str) -> bool:
    """켜면 달라지는 세계인가. 손으로 적은 규칙이다."""
    ours = world.startswith((f"{OURS} 61초", f"{OURS} 30분"))
    late = world in {f"{BOTH} 값이 같은 10", f"{SPLIT} 4", f"{SPLIT} 10"}
    return ours or late or world.startswith(f"{THEIRS} 값이 같은") or world in LESS


@pytest.mark.parametrize("kind", [US, PAPER])
@pytest.mark.parametrize("boot", [STAY, BOOT, LATE])
async def test_the_switch_only_shuts(tmp_path: Path, kind: str, boot: str) -> None:
    """켠 것을 끈 것과 견준다. 반영과 끝이 이른 폴은 없고, 매수가 늦게 막히는 폴은
    정확히 ``OPENS`` 의 둘이다. 두 시각이 시간의 단위로 다르면 끈 것과 같다.

    켠 스위치의 약한 칸은 표의 둘과, 되살린 주문이 행을 못 본 채 하루를 넘기는 때다.
    넷째 이름의 테스트는 둘 다를 닫은 뒤에 쓴다. 이 목록이 비는 것만으로는 모자라다.
    ``REVEALS`` 의 끝의 이름이고, 그것이 없는 동안 실전이 열리지 않는다."""
    assert len(OPENS) == 2
    cells = [c for c in CELLS if c.startswith(f"{kind} /") and c.endswith(f"/ {boot}")]
    off = await table.table(tmp_path, cells)
    on = await table.table(tmp_path, cells, SWITCH)
    opens = set()
    for cell in cells:
        world, was, now = cell.split(" / ")[1], off[cell], on[cell]
        turned = kind == US and boot != BOOT and _turns(world)
        assert (was != now) is turned, cell
        for poll, (a, b) in enumerate(zip(was["letters"], now["letters"], strict=True)):
            assert b.lower() not in "fex" or a.lower() in "fex", (cell, poll)
            assert b.lower() != "p" or a.lower() != "o", (cell, poll)
            if was["refused"][poll] and not now["refused"][poll]:
                opens.add((world, poll))
        assert sum(now["bought"]) <= sum(was["bought"]), cell
        if turned:
            assert set(now["letters"][: table.POLLS]) == {"o"}, cell
            assert now["cancel"] == "10", cell
            assert any(NOTICE in one for one in now["alerts"]), cell
            assert WRONG in now["pending"] or world.startswith((BOTH, SPLIT)), cell
    assert opens == (OPENS if (kind, boot) == (US, LATE) else set())


@pytest.mark.parametrize("both", [False, True])
async def test_the_first_poll_of_the_next_day_reads_as_before(
    tmp_path: Path, both: bool
) -> None:
    """시각이 어긋나 빠졌던 우리 행은 하루가 바뀐 뒤에 한 번만 반영되고 주문이 끝난다.
    두 행이 함께 보이면 하나도 반영되지 않는다."""
    async with counter(tmp_path / "one.db", US) as desk:
        desk.broker.time_switch = True
        await place(desk, stamp(0))
        rows = [fill_row(MINE, 10, 10, ord_tmd=stamp(1800))]
        rows += [fill_row(MINE, 10, 10, ord_tmd=stamp(FAR))] * both
        desk.orders.rows = rows
        for _ in range(3):
            await desk.go()
        assert (await desk.letters(), await desk.bought()) == ("o", [])
        await desk.go(DAY)
        for _ in range(3):
            assert await desk.letters() == ("o" if both else "f")
            assert await desk.bought() == ([] if both else [10.0])
            await desk.go()


async def test_a_row_of_another_day_is_not_compared(tmp_path: Path) -> None:
    """앞선 날의 같은 번호의 행은 시각이 달라도 빠지지 않고 재지 않는다."""
    async with counter(tmp_path / "one.db", US) as desk:
        desk.broker.time_switch = True
        await place(desk, stamp(0))
        old = fill_row(MINE, 10, 10, ord_dt=YESTERDAY, ord_tmd=stamp(FAR))
        desk.orders.rows = [old]
        found = await desk.broker.get_order_history(YESTERDAY, YESTERDAY)
        assert [row["filled_quantity"] for row in found] == [10.0]
        assert desk.broker._known_today()[MINE.lstrip("0")].timed is False
        desk.orders.rows = [old, fill_row(MINE, 10, 4, ord_tmd=stamp(0))]
        await desk.go()
        assert (await desk.letters(), await desk.bought()) == ("p", [4.0])


async def test_a_row_that_cannot_be_counted_is_left_to_its_own_flaw(
    tmp_path: Path,
) -> None:
    async with counter(tmp_path / "one.db", US) as desk:
        desk.broker.time_switch = True
        await place(desk, stamp(0))
        for quantity in ("Infinity", "-1"):
            row = fill_row(MINE, 10, 0, ord_tmd=stamp(FAR), ft_ord_qty=quantity)
            desk.orders.rows = [row, fill_row(BESIDE, 10, 0)]
            said = await table.pending(desk)
            assert "음수이거나 유한하지 않은 수가 있다" in said
            assert WRONG not in said


def test_the_spec_says_what_is_compared() -> None:
    said = SPEC.read_text(encoding="utf-8")
    assert "한 시간을 도는 차이가 60초까지면 맞고 넘으면 다르다" in said
    assert "지금은 꺼져 있고 모의투자에서는 켜지지 않는다" in said
    assert "매수가 꺼진 때보다 늦게, 읽은 폴의 기한이 지나서야 막히는 때가 있다" in said
    assert "되살린 주문이 행을 못 본 채 하루를 넘기는 때다" in said
    assert GAPS["61초"] == 61
