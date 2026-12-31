"""체결 내역에 보이지 않는 주문의 보류와 풀림의 표 (#3966, 스펙 18 5.4절과 4.7절).

``_unseen_orders`` 의 칸을 지금의 소스로 돌려 고치기 전의 기록과 견준다. 다른 글자는
``CHANGED`` 의 닫힌 목록뿐이고, 보류의 자리는 여기 손으로 적은 규칙과 같다.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.broker import fill_scheduler
from ante.broker.base import BrokerAdapter
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from tests.conftest import ManualClock
from tests.unit import _unseen_orders as table
from tests.unit import test_unanswered_reminders as reminders
from tests.unit._unfit_rig import FREED, HELD
from tests.unit._unseen_orders import (
    CUT,
    DAY,
    FAILED,
    LISTED,
    LOST,
    OTHERS,
    PAPER,
    PLAIN,
    SCRIPTS,
    US,
    WHOLE,
    YESTERDAY,
    Till,
    counter,
    number,
)
from tests.unit.kis_overseas_orders import TODAY, fill_row

OLD = json.loads(table.BEFORE.read_text(encoding="utf-8"))
FIRST = number(0)
BUT_BOOKED = "이미 반영한 체결 말고는 보유에 반영되지 않았습니다"
CHANGED = {
    "oO": "이어서 없는 오늘의 주문을 보류한다",
    "pP": "체결을 일부 적은 주문이 이어서 없어 보류한다",
    "eO": "만료로 끝나던 지난 날의 주문을 보류한다",
    "xP": "만료로 끝나던 체결을 일부 적은 지난 날의 주문을 보류한다",
    "ex": "보류한 동안 보인 체결을 반영하고 만료한다",
    "xp": "보인 체결을 반영했고 만료는 다음 폴이다",
}
"고치기 전의 글자와 지금의 글자. 이 밖의 다름은 없다."


def _held_by_hand(script: str, mode: str, bad: int, *, past: bool) -> str:
    """폴마다 보류인가(``H``)를 스펙의 표에서 손으로 센 것. ``over`` 는 만료다.

    지난 날의 본 조회는 이웃한 주문들의 감시 때문에 늘 그 날부터 묻는다."""
    found, missed, held, over = "", 0, False, False
    for poll, mark in enumerate(script):
        shape = mode if poll == bad else WHOLE
        if not over and shape != FAILED:
            if mark == "v":
                missed, held = 0, False
                over = past and shape == WHOLE
            elif mark == "." and shape != CUT:
                missed += 1
                held = held or past or missed >= 3
        found += "H" if held else "-"
    return found


@pytest.mark.parametrize("cell", table.CELLS)
async def test_only_the_named_letters_differ_from_before(
    tmp_path: Path, cell: str
) -> None:
    now, before = await table.unseen(tmp_path, cell), OLD[cell]
    kind, age, trouble = cell.split(" / ")
    if kind in PLAIN:
        assert now == before
        return
    pairs = {
        old + new
        for olds, news in zip(before["letters"], now["letters"], strict=True)
        for old, new in zip(olds, news, strict=True)
        if old != new
    }
    assert pairs <= CHANGED.keys()
    mode, _, bad = trouble.rpartition(" ")
    past = age == "지난 날의 주문"
    for at, script in enumerate(SCRIPTS):
        seen = "".join("H" if x[at].isupper() else "-" for x in now["letters"][:5])
        expected = _held_by_hand(script, mode, int(bad), past=past)
        assert seen == expected, script
    turned = now["letters"][5:7]
    late = [s.endswith(".") and not (past and "x" in one) for s, one in _each(now)]
    for letters in turned:
        assert [letter.isupper() for letter in letters] == late
    assert set(now["letters"][-1]) == {"x"}
    assert now["bought"] == {"1": len(SCRIPTS)}


def _each(now: dict[str, Any]) -> list[tuple[str, str]]:
    """글마다의 주문이 폴 다섯 동안 지난 글자."""
    return [
        (script, "".join(letters[at] for letters in now["letters"][:5]))
        for at, script in enumerate(SCRIPTS)
    ]


async def test_three_is_the_least_that_forgives_two_late_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """값마다 행이 폴 하나나 둘 늦은 주문의 거짓 보류의 수와, 끝내 없는 주문을 보류한
    폴의 차례의 가장 늦은 것. 온전하지 않은 폴은 하나까지 섞는다."""
    troubles = [(WHOLE, 0)] + [
        (mode, at) for mode in (CUT, FAILED, OTHERS) for at in range(4)
    ]
    found = {}
    for value in (2, 3, 4, 5):
        monkeypatch.setattr(fill_scheduler, "UNSEEN_POLLS", value)
        firsts = []
        for at, (mode, bad) in enumerate(troubles):
            room = tmp_path / f"{value}-{at}"
            room.mkdir()
            firsts.append(await table.lagged(room, mode, bad))
        wrong = sum(first[lag] is not None for first in firsts for lag in (1, 2))
        found[value] = (wrong, max(first[-1] or 0 for first in firsts))
    assert found == {2: (9, 3), 3: (0, 4), 4: (0, 5), 5: (0, 6)}


@pytest.mark.parametrize("cell", table.HOLD_CELLS)
async def test_only_the_row_of_the_order_frees_a_hold_of_any_reason(
    tmp_path: Path, cell: str
) -> None:
    """어느 까닭의 보류도 그 주문의 행만 푼다. 체결이 있다고 본 것은 체결이 있는 행만
    푼다. 남의 맞지 않는 주문이 남은 날에도 풀리고, 만료는 온전한 폴만 한다."""
    now = await table.overlapped(tmp_path, cell)
    _, kind, age, mode = cell.split(" / ")
    if kind in PLAIN:
        assert now == OLD[cell]
        return
    ends = age == "지난 날의 주문" and mode == WHOLE
    for at, (reason, rows) in enumerate(table.HOLDS):
        expected = "O"
        if rows == table.FILLED:
            expected = "x" if ends else "p"
        elif rows == table.OURS and not table.REASONS[reason]:
            expected = "e" if ends else "o"
        assert [one[at] for one in now] == [expected] * 3, (reason, rows)


# ── 날짜의 기준이 한국인 세계 ───────────────────────────────────────────────


@pytest.mark.parametrize("cell", table.WORLD_CELLS)
async def test_no_fill_is_lost_unseen_when_the_day_is_the_korean_one(
    tmp_path: Path, cell: str
) -> None:
    """번호가 다시 쓰이지 않으면 모르는 체결은 모두 보류되고 끝난 주문에는 없다.
    값이 모두 같거나 수량만 작은 남의 행이 있는 줄은 고치기 전과 같다(스펙의 한계).
    다음 날에 새 주문이 있어 본 조회가 그 날을 묻지 않아도 같다."""
    now, before = await table.korean(tmp_path, cell), OLD[cell]
    for at, (when, filled, (whose, theirs)) in enumerate(table.LINES):
        letter, done = now["letters"][at], now["done"][at]
        if whose == table.SAME and when.endswith("뒤"):
            assert (letter, done) == (before["letters"][at], before["done"][at])
        elif whose == table.LESS and theirs and when.endswith("뒤"):
            assert (letter, done) == (before["letters"][at], before["done"][at])
        elif when.endswith("뒤"):
            assert letter.isupper() and done == 0
        else:
            assert (letter, done) == ({0: "e", 4: "x", 10: "f"}[filled], filled)
    assert before["unknown"] == " ".join(f"lost-{at}." for at, _ in enumerate(LOST))
    assert now["unknown"] == before["unknown"].replace(".", "?")


# ── 접수 여부를 모르는 주문의 끝 ────────────────────────────────────────────


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Till]:
    async with counter(tmp_path / "one.db", US) as made:
        yield made


UNKNOWN = "주문 접수 여부 미상"
NOT_FOUND = "접수 여부를 모르던 주문을 내역에서 찾지 못해 끝냄"


@pytest.mark.parametrize("kind", [*LISTED, *PLAIN])
@pytest.mark.parametrize("shown", [False, True])
async def test_an_unknown_order_ends_only_where_the_day_is_proved(
    tmp_path: Path, kind: str, shown: bool
) -> None:
    """근거가 없으면 그 날을 묻지도 끝내지도 않고 여섯 시간마다 알린다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        await desk.lose("lost", 10.0)
        if shown:
            desk.orders.rows.append(fill_row(FIRST, 10, 4))
        await desk.go()
        await desk.go(DAY)
        ends = kind not in (US, PAPER)
        assert await desk.unknown() == ("lost." if ends else "lost?")
        assert (NOT_FOUND in desk.titles()) is (ends and not shown)
        asked = len(desk.orders.asked)
        desk.alerts.clear()
        for _ in range(3):
            await desk.go(6 * 60 * 60.0)
        assert desk.titles().count(UNKNOWN) == (0 if ends else 3)
        assert all("내역으로 끝내지 않습니다" in n.message for n in desk.alerts)
        assert ends or len(desk.orders.asked) == asked


async def test_the_last_question_of_an_ended_order_is_still_asked(desk: Till) -> None:
    """이미 끝낸 주문은 다음 날에 한 번 더 묻고 지운다. 그 날의 모르는 주문은 남는다."""
    for name in ("ended", "lost"):
        await desk.lose(name, 10.0)
    desk.orders.rows = [fill_row(FIRST, 10, 4), fill_row(number(1), 10, 0)]
    await desk.tracker.submissions.end(["ended"], "2026-12-28T17:00:00+00:00")
    await desk.go(DAY)
    assert await desk.unknown() == "lost?"
    assert NOT_FOUND not in desk.titles()


# ── 한 칸씩 ─────────────────────────────────────────────────────────────────


async def test_the_polls_whose_answer_dropped_this_order_are_not_counted(
    desk: Till,
) -> None:
    """맞지 않아 뺀 것이 이 주문이면 세지 않고, 남의 것이면 센다."""
    await desk.limit(FIRST)
    desk.orders.rows = [fill_row(FIRST, 10, 4)]
    desk.orders.broken = {FIRST}
    for _ in range(4):
        await desk.go()
    assert await desk.letters() == "o"
    desk.orders.hidden = {FIRST}
    desk.orders.mode = OTHERS
    seen = []
    for _ in range(3):
        await desk.go()
        seen.append(await desk.letters())
    assert seen == ["o", "o", "O"]


@pytest.mark.parametrize("kind", LISTED)
async def test_the_poll_that_began_before_the_order_is_not_counted(
    tmp_path: Path, kind: str
) -> None:
    """물은 뒤 답의 앞에 적힌 주문은 그 폴에서 세지 않는다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        await desk.limit(number(1))
        real: Any = desk.broker.get_order_history

        async def placed_meanwhile(**given: str) -> Any:
            answer = await real(**given)
            await desk.limit(FIRST)
            return answer

        desk.broker.get_order_history = placed_meanwhile
        await desk.go()
        desk.broker.get_order_history = real
        seen = []
        for _ in range(3):
            await desk.go()
            seen.append(await desk.letters())
        assert seen == ["oo", "oO", "OO"]


async def test_an_order_that_ended_while_asked_is_not_held(desk: Till) -> None:
    """물은 뒤 답의 앞에 취소된 주문에는 보류를 걸지 않는다."""
    order_id = await desk.limit(FIRST)
    for _ in range(2):
        await desk.go()
    real: Any = desk.broker.get_order_history

    async def ended_meanwhile(**given: str) -> Any:
        answer = await real(**given)
        await desk.tracker.mark_terminal(order_id, "cancelled")
        return answer

    desk.broker.get_order_history = ended_meanwhile
    await desk.go()
    assert await desk.letters() == "c"


@pytest.mark.parametrize("day", [TODAY, YESTERDAY])
async def test_an_order_whose_living_number_is_unknown(desk: Till, day: str) -> None:
    """오늘의 것은 보류하지 않고, 지난 날의 것은 아는 번호의 행이 없으면 보류한다."""
    order_id = await desk.limit(FIRST, day)
    await desk.tracker.begin_modify(order_id)
    desk.tracker.end_modify(order_id)
    for _ in range(4):
        await desk.go()
    assert await desk.letters() == ("o" if day == TODAY else "O")


async def test_the_old_row_of_an_order_revised_in_the_app_counts_as_shown(
    desk: Till,
) -> None:
    """앱에서 정정한 옛 번호의 행이 있으면 보인 것이고, 그 행도 없으면 보류한다."""
    await desk.limit(FIRST)
    moved = fill_row(number(1), 10, 0, orgn_odno=FIRST)
    desk.orders.rows = [fill_row(FIRST, 10, 0, 0), moved]
    for _ in range(4):
        await desk.go()
    assert await desk.letters() == "o"
    desk.orders.hidden = {FIRST}
    for _ in range(3):
        await desk.go()
    assert await desk.letters() == "O"


async def test_the_row_of_another_order_with_the_number_does_not_free(
    desk: Till,
) -> None:
    """번호와 날짜가 같아도 값이 다른 체결 0의 행은 보인 것이 아니고 풀지도 않는다."""
    await desk.limit(FIRST)
    for other in ({"pdno": "MSFT"}, {"sll_buy_dvsn_cd": "01"}, {"ft_ord_qty": "9"}):
        desk.orders.rows = [fill_row(FIRST, 10, 0, **other)]
        for _ in range(4):
            await desk.go()
        assert await desk.letters() == "O", other
    desk.orders.rows = [fill_row(FIRST, 10, 0)]
    await desk.go()
    assert await desk.letters() == "o"


@pytest.mark.parametrize(("filled", "today", "after"), [(4, "P", "x"), (0, "O", "O")])
async def test_our_row_of_a_smaller_quantity_is_held_for_the_day(
    desk: Till, filled: int, today: str, after: str
) -> None:
    """주문 수량만 적은 우리 행은 체결을 반영하고도 보류한다. 다음 날에 체결이 있으면
    풀려 만료되고 없으면 남는다(스펙의 한계)."""
    await desk.limit(FIRST)
    desk.orders.rows = [fill_row(FIRST, 7, filled)]
    for _ in range(4):
        await desk.go()
    assert await desk.letters() == today
    await desk.go()
    [told] = [n for n in desk.alerts if n.title == HELD]
    assert BUT_BOOKED in told.message
    await desk.go(DAY)
    assert await desk.letters() == after
    assert await desk.bought() == ([4.0] if filled else [])


async def test_a_poller_registered_again_keeps_the_count(desk: Till) -> None:
    await desk.limit(FIRST)
    for _ in range(2):
        await desk.go()
    desk.scheduler = desk.new_scheduler(previous=desk.scheduler)
    await desk.go()
    assert await desk.letters() == "O"


async def test_the_hold_is_told_and_its_end_is_told_once(desk: Till) -> None:
    """보류가 폴 셋을 이어 가면 알리고 여섯 시간마다 다시, 풀리면 한 번 알린다."""
    await desk.limit(FIRST)
    told = []
    for _ in range(6):
        await desk.go()
        told.append(desk.titles().count(HELD))
    assert told == [0, 0, 0, 0, 1, 1]
    assert "값이 같은 행이 없다" in desk.alerts[0].message
    assert BUT_BOOKED in desk.alerts[0].message
    assert desk.alerts[0].level == "error"
    await desk.go(6 * 60 * 60.0)
    assert desk.titles() == [HELD, HELD]
    desk.orders.rows = [fill_row(FIRST, 10, 4)]
    for _ in range(2):
        await desk.go()
    assert desk.titles() == [HELD, HELD, FREED]
    assert await desk.bought() == [4.0]


@pytest.mark.parametrize("cell", table.BACKFILLS)
async def test_the_holdings_fill_nothing_where_the_list_is_used(
    tmp_path: Path, cell: str
) -> None:
    """목록을 쓰는 타입의 모의투자는 잔고를 묻지 않고, 내역에 보인 체결만 한 번 적는다.
    국내의 모의투자는 고치기 전과 같다."""
    now, before = await table.backfilled(tmp_path, cell), OLD[cell]
    _, kind, story, _, later = cell.split(" / ")
    if kind == table.HOME_PAPER:
        assert now == before
        return
    assert now["asked"] == 0
    assert all(booked in (0.0, true) for booked, true in now["booked"])
    if story == table.LATE_ROW:
        seen = int(later) < 9
        assert before["booked"] == [[10.0, 10.0]]
        assert now["booked"] == [[10.0 if seen else 0.0, 10.0]]
        assert now["letters"][-1] == ("f" if seen else "O")
        assert (HELD in now["told"]) is (int(later) >= 4)


async def test_the_polls_that_hold_ask_no_more_than_before(desk: Till) -> None:
    """오늘의 주문을 세고 보류하는 폴의 요청은 하나다."""
    await desk.limit(FIRST)
    for _ in range(3):
        await desk.go()
    assert await desk.letters() == "O"
    assert len(desk.orders.asked) == 3


def test_the_product_holds_with_no_proof_and_the_others_never_do() -> None:
    """목록을 쓰는 타입은 해외 하나이고 그 값은 비었다. 나머지는 쓰지 않는다."""
    uses = {n: k.history_proofs for n, k in BROKER_REGISTRY.items()}
    assert {n for n, given in uses.items() if given is not None} == {"kis-overseas"}
    assert uses["kis-overseas"] == frozenset()
    assert BrokerAdapter.history_proofs is None


# ── 다음 날에 새 주문이 있음 ────────────────────────────────────────────────


@pytest.mark.parametrize("polls", [0, 3])
@pytest.mark.parametrize("other", [{"pdno": "MSFT"}, {"ft_ord_qty": "12"}])
async def test_a_later_day_row_does_not_let_another_order_free_the_hold(
    desk: Till, polls: int, other: dict[str, str]
) -> None:
    """뒤의 날의 우리 행이 보류의 까닭을 바꿔도, 값이 다른 남의 행이 풀지 못한다."""
    await desk.limit(FIRST)
    desk.orders.rows = [
        fill_row(FIRST, 10, 4, ord_dt=table.NEXT),
        fill_row(FIRST, 10, 0, **other),
    ]
    for _ in range(polls):
        await desk.go()
    desk.clock.advance(DAY)
    await desk.follow()
    for _ in range(5):
        await desk.go()
    assert await desk.letters() == "Oo"
    assert FREED not in desk.titles()


async def test_the_row_seen_beside_a_mismatched_order_is_applied(desk: Till) -> None:
    """남의 맞지 않는 주문이 남아 있어도 보류한 지난 날의 주문의 날을 묻는다."""
    await desk.limit(FIRST, YESTERDAY)
    await desk.limit(number(1))
    desk.orders.rows = [fill_row(number(1), 10, 0)]
    desk.orders.mode = OTHERS
    await desk.go()
    assert await desk.letters() == "Oo"
    desk.orders.rows.append(fill_row(FIRST, 10, 4, ord_dt=YESTERDAY))
    await desk.go()
    assert await desk.letters() == "po"
    assert await desk.bought() == [4.0]


async def test_the_day_asked_beside_a_mismatched_order_expires_nothing(
    desk: Till,
) -> None:
    """맞지 않아 빠진 우리 주문이 있으면, 다른 날의 답이 온전해도 만료하지 않는다."""
    await desk.limit(FIRST, "20261226")
    await desk.limit(number(1), YESTERDAY)
    desk.orders.rows = [fill_row(number(1), 10, 4, ord_dt=YESTERDAY)]
    desk.orders.broken = {number(1)}
    for _ in range(3):
        await desk.go()
    assert await desk.letters() == "Oo"
    desk.orders.broken = set()
    await desk.go()
    assert await desk.letters() == "Ox"


async def test_a_hold_of_another_reason_keeps_its_reason(desk: Till) -> None:
    """체결이 있다고 본 보류는 보이지 않는 폴이 이어져도 그 까닭 그대로다."""
    await desk.limit(FIRST)
    desk.orders.rows = [fill_row(FIRST, 10, 4, pdno="MSFT")]
    await desk.go()
    desk.orders.rows = []
    for _ in range(4):
        await desk.go()
    [held] = desk.tracker.held_fills(table.ACCT)
    assert (held.unfit.reason, held.unfit.filled) == ("종목이 주문과 다르다", True)


@pytest.mark.parametrize("polls", [1, 2])
async def test_a_past_order_is_told_even_when_rebooted_every_poll(
    desk: Till, polls: int
) -> None:
    """폴 한두 번마다 다시 띄우면 그날은 보류가 서지 않는다. 지난 날의 것은 보류하는
    폴에서 바로 알린다."""
    await desk.limit(FIRST)
    for _ in range(4):
        for _ in range(polls):
            await desk.go()
        await desk.reboot()
    assert (await desk.letters(), desk.titles()) == ("o", [])
    desk.clock.advance(DAY)
    await desk.go()
    assert (await desk.letters(), desk.titles()) == ("O", [HELD])


@pytest.mark.parametrize("filled", [0, 4])
async def test_an_order_revised_in_the_app_without_its_old_row_stays_held(
    desk: Till, filled: int
) -> None:
    """앱에서 정정됐고 옛 번호의 행이 없으면 일부 체결을 반영해도 다음 날에도 보류다."""
    await desk.limit(FIRST)
    for _ in range(3):
        await desk.go()
    desk.orders.rows = [fill_row(number(1), 10, filled, orgn_odno=FIRST)]
    for _ in range(2):
        await desk.go()
    await desk.go(DAY)
    for _ in range(2):
        await desk.go()
    assert await desk.letters() == ("P" if filled else "O")
    assert await desk.bought() == ([4.0] if filled else [])
    told = [n.message for n in desk.alerts if n.title == HELD]
    assert told and all(BUT_BOOKED in text for text in told)


async def test_an_order_we_cancelled_is_not_held(desk: Till) -> None:
    """취소로 끝난 주문은 보이지 않아도 보류하지 않는다."""
    order_id = await desk.limit(FIRST)
    await desk.tracker.mark_terminal(order_id, "cancelled")
    for _ in range(5):
        await desk.go()
    await desk.go(DAY)
    assert (await desk.letters(), desk.titles()) == ("c", [])


@pytest.mark.parametrize("kind", [US, PAPER])
async def test_the_hold_is_made_before_the_history_is_called_applied(
    tmp_path: Path, kind: str
) -> None:
    """이력을 다 반영했다고 적는 때에 보이지 않는 주문의 보류가 이미 서 있다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        order_id = await desk.limit(FIRST)
        tracker: Any = desk.tracker
        real, seen = tracker.history_applied, []

        def applied(*given: Any) -> None:
            seen.append([h.record.order_id for h in tracker.held_fills(table.ACCT)])
            real(*given)

        tracker.history_applied = applied
        for _ in range(3):
            await desk.go()
        assert seen == [[], [], [order_id]]


async def test_a_past_order_one_poll_late_is_told_and_freed_and_told_every_boot(
    desk: Till,
) -> None:
    """지난 날의 주문은 행이 폴 하나만 늦어도 보류와 회복의 알림이 한 쌍 난다. 그대로
    보이지 않으면 다시 띄울 때마다 주문마다 다시 알린다."""
    await desk.limit(FIRST, YESTERDAY)
    await desk.limit(number(1), YESTERDAY)
    await desk.go()
    assert desk.titles() == [HELD, HELD]
    desk.orders.rows = [fill_row(FIRST, 10, 0, ord_dt=YESTERDAY)]
    for _ in range(2):
        await desk.go()
    assert (await desk.letters(), desk.titles()) == ("eO", [HELD, HELD, FREED])
    desk.alerts.clear()
    for _ in range(3):
        await desk.reboot()
        await desk.go()
    assert desk.titles() == [HELD] * 3


@pytest.mark.parametrize("kind", [US, table.HOME_PAPER])
async def test_the_grouped_reminder_says_whether_the_orders_end_themselves(
    tmp_path: Path, kind: str
) -> None:
    """이어지는 알림은 봇의 주문을 묶고, 근거가 없는 계좌면 끝내지 않는다고 적는다.
    다른 계좌의 묶은 글은 그대로다."""
    async with counter(tmp_path / "one.db", kind) as desk:
        for at in range(3):
            await desk.lose(f"lost-{at}", 10.0 + at)
        for _ in range(2):
            desk.alerts.clear()
            await desk.go(7 * 60 * 60.0)
            [told] = [n for n in desk.alerts if n.title == UNKNOWN]
            assert all(f"`lost-{at}`" in told.message for at in range(3))
            assert ("내역으로 끝내지 않습니다. 끝내려면" in told.message) is (
                kind == US
            )
            assert ("내역으로 끝내고, 내역으로 가를 수 없으면" in told.message) is (
                kind != US
            )


@pytest.mark.parametrize("count", [1, 10, 25])
async def test_the_longer_reminder_still_fits_in_a_message(count: int) -> None:
    """근거가 없는 계좌의 글로도 열 주문까지 한 전송에 들고 빠지는 주문이 없다."""
    with clock.use_clock(ManualClock(reminders.TEN)):
        orders = [reminders._order(at, "b" * 30) for at in range(count)]
        line = reminders.Line(orders, "USD")
        line.orders._dated = lambda: False
        told = await line.poll()
        assert line.carried() == Counter(o.order_id for o in orders)
        assert all("내역으로 끝내지 않습니다" in n.message for n in told)
        longest = max(map(reminders._sent_length, told))
        assert longest <= reminders.TELEGRAM_LIMIT
        assert len(told) == -(-count // reminders.TOLD_AT_ONCE)
