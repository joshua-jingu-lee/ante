"""끝까지 오지 않은 보유의 받은 행의 대사를 고치기 전의 두 소스와 견준다 (#3958).

받은 종목은 #3933의 앞과, 받지 못한 종목은 #3933의 뒤와 같다. 다른 칸은 이름 붙은
대가뿐이고 그 수까지 잠근다. 글자의 뜻은 ``_received_rows_table`` 에 있다.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from ante.core import clock
from tests.unit._received_rows_fills import (
    FILLED,
    OUTSIDE,
    OWN,
    PATHS,
    Seen,
    row,
)
from tests.unit._received_rows_table import (
    BOTS,
    CHANGES,
    HELD,
    HISTORIES,
    ORDERS,
    WHOLE,
    Bench,
    cell,
    rows,
    world,
)
from tests.unit._stop_limit_rig import Hands
from tests.unit._unfinished_rig import (
    KEY_NOT_TEXT,
    LAST_PAGE,
    NEXT_KEY_NOT_TEXT,
    NO_KEYS,
    UNSAID,
)
from tests.unit.received_rows_before import (
    FILLS_AFTER,
    FILLS_BEFORE,
    VERDICTS_AFTER,
    VERDICTS_BEFORE,
)

RESTS = "자기 매도가 남아 쉰다"
PAST_SELL = "지난 날의 매도로 설명된다"
NEXT_DAY = "날이 바뀐 뒤 아직 답을 받지 못한 폴"
UNREAD = "마지막 이력을 다 반영하지 못해 쉰다"
APPLIED = ("whole", "paper")
"마지막으로 물은 이력이 끝까지 온 때."
CUT_SEEN = ("cut", "cut_failed", "paper")
"끊긴 목록을 받아 만료가 쉬는데, 그 폴이 #3933의 앞에는 만료시켰던 때."


def excused(
    order: str, history: str, bots: str, change: str, before: str, shape: str
) -> tuple[str, str] | None:
    """이름 붙은 대가의 칸이면 그 이름과 지금의 글자."""
    if bots == "two":
        return None
    if order.startswith("buy") and history == "cut_day":
        now = {"+2": "B" if bots == "running" else "b", "new2": "u", "new7": "u"}
        return (NEXT_DAY, now[change]) if change in now else None
    if not order.startswith("sell") or change not in ("-3", "-7", "zero"):
        return None
    explained = change == "-3" and order in ("sell", "sell_past")
    if explained and before != "s" and history in CUT_SEEN:
        return PAST_SELL, "s"
    if shape != WHOLE and history not in APPLIED and not (explained and before == "s"):
        return RESTS, "r"
    return None


def unread(order: str, history: str, change: str, letter: str) -> bool:
    """고치던 차이를 마지막 이력 때문에 쉬는 칸인가 (#4000). 줄이는 예외가 앞이다."""
    ours = order != "none" and (order.startswith("buy") or not change.startswith("new"))
    asked = history not in ("never", *APPLIED)
    return ours and asked and letter in "BbPpLl"


async def _differences(tmp_path: Path, shape: str) -> Counter[str]:
    """#3933의 앞과 다른 칸의 이름마다의 수. 이름 밖의 다름은 실패다."""
    named: Counter[str] = Counter()
    for (order, history), before in VERDICTS_BEFORE.items():
        found = await rows(tmp_path, order, history, shape)
        expected = []
        for bots, line in zip(BOTS, before.split(), strict=True):
            for change, letter in zip(CHANGES, line, strict=True):
                excuse = excused(order, history, bots, change, letter, shape)
                if excuse is not None:
                    named[excuse[0]] += excuse[1] != letter
                now = letter if excuse is None else excuse[1]
                if unread(order, history, change, now):
                    named[UNREAD] += 1
                    now = "n"
                expected.append(now)
        assert found.replace(" ", "") == "".join(expected), (order, history)
    return named


def test_the_frozen_tables_cover_the_grid() -> None:
    assert list(VERDICTS_BEFORE) == [(o, h) for o in ORDERS for h in HISTORIES]
    assert list(FILLS_BEFORE) == [(o, p) for o in OWN for p in PATHS]


async def test_a_received_symbol_is_reconciled_like_a_whole_list(
    tmp_path: Path,
) -> None:
    """1,344칸. 다른 칸은 대가와, 마지막 이력으로 새로 쉬는 것뿐이다(#4000)."""
    assert await _differences(tmp_path, NO_KEYS) == {
        RESTS: 120,
        PAST_SELL: 6,
        NEXT_DAY: 12,
        UNREAD: 180,
    }


async def test_with_whole_holdings_only_the_past_buys_go_back(tmp_path: Path) -> None:
    """보유가 온전한 대사는 마지막 이력으로 새로 쉬는 것을 빼면 지난 날의 매수에서만
    #3933의 뒤와 다르고 그 앞과 같다."""
    assert await _differences(tmp_path, WHOLE) == {
        PAST_SELL: 6,
        NEXT_DAY: 12,
        UNREAD: 280,
    }
    changed = set()
    for (order, history), after in VERDICTS_AFTER.items():
        now = await rows(tmp_path, order, history, WHOLE)
        for old, new in zip(after.split(), now.split(), strict=True):
            for change, was, letter in zip(CHANGES, old, new, strict=True):
                rests = unread(order, history, change, was) and letter == "n"
                if was != letter and not rests:
                    changed.add((order, history))
    assert changed == {
        ("buy", "cut_day"),
        *(("buy_past", history) for history in (*CUT_SEEN, "cut_day")),
    }


@pytest.mark.parametrize("shape", [LAST_PAGE, *UNSAID, NEXT_KEY_NOT_TEXT])
async def test_every_cut_reads_the_received_rows_the_same(
    tmp_path: Path, shape: str
) -> None:
    for order in ("none", "buy", "sell_cancelled"):
        for history in ("whole", "cut"):
            same = await rows(tmp_path, order, history, NO_KEYS)
            assert await rows(tmp_path, order, history, shape) == same


@asynccontextmanager
async def _world(path: Path, order: str, history: str) -> AsyncIterator[Bench]:
    made = Hands(path / f"{order}-{history}-w.db")
    with clock.use_clock(made.clock):
        try:
            yield await world(made, order, history)
        finally:
            for desk in made.opened:
                await desk.shut()


async def test_a_broken_key_and_a_symbol_that_did_not_come_judge_nothing(
    tmp_path: Path,
) -> None:
    """받지 못한 종목은 판정도 알림도 0이고, 키가 깨진 응답은 받은 종목도 0이다."""
    judged = 0
    for order in ORDERS:
        for history in HISTORIES:
            async with _world(tmp_path, order, history) as ready:
                for bots in BOTS:
                    for change in CHANGES:
                        for shape, hidden in ((NO_KEYS, True), (KEY_NOT_TEXT, False)):
                            found = await cell(
                                ready, change, bots, shape, hidden=hidden
                            )
                            assert found == (".", [])
                            judged += 1
    assert judged == len(VERDICTS_BEFORE) * len(BOTS) * len(CHANGES) * 2


async def test_the_words_are_the_ones_of_a_whole_list(tmp_path: Path) -> None:
    """판정이 같은 칸은 이벤트와 알림의 글까지 온전한 대사와 같다."""
    same = 0
    for order in ORDERS:
        for history in ("whole", "cut", "never"):
            async with _world(tmp_path, order, history) as ready:
                for bots in BOTS:
                    for change in CHANGES:
                        whole = await cell(ready, change, bots, WHOLE)
                        received = await cell(ready, change, bots, NO_KEYS)
                        if whole[0] == received[0]:
                            assert whole == received
                            same += 1
                        else:
                            assert received[0] == "r"
    assert same == 7 * 3 * 24 - 40


# ── 대사의 뒤에 드는 체결 ──

LATE_SELL = "이력이 하루 넘게 끊겼던 날을 읽은 뒤에 든 매도"
LATE_BUY = "이력이 하루 넘게 끊겼던 날을 읽은 뒤에 든 매수"
RESTED = {
    (own, path): " ".join([f"{read if path == 'seen' else HELD:g}:{read:g}"] * 5)
    for own in OWN
    for read in [HELD - FILLED if own.startswith("sell") else HELD + FILLED]
    for path in PATHS
    if path != "between" and (path != "never" or own.endswith("_old"))
}
"""이력이 하루 넘게 끊겨 못 읽은 채 감시의 창을 지난 주문과, 마지막으로 물은 이력을 다
반영하지 못한 때(#4000). 고치던 대사가 쉰다. 체결은 한 번만 들고, 밖의 거래는 다음
대사에 든다."""


@pytest.mark.parametrize("own", OWN)
async def test_a_fill_that_comes_after_the_reconcile(tmp_path: Path, own: str) -> None:
    """받은 행의 대사 뒤에 자기 체결이 들어도 #3933의 앞보다도 실제보다도 적지 않다.

    이력을 다 반영하지 못했으면 고치지 않아 체결이 한 번만 든다(``RESTED``). 이력을
    물은 적이 없으면 매도가 남은 종목은 줄이지 않는다. 온전한 이력의 뒤(폴의 사이)는
    온전한 대사와 같다. 어느 칸이든 다음 대사가 실제 수량으로 맞춘다.
    """
    selling = own.startswith("sell")
    under, worse, over, kept = dict.fromkeys(PATHS, 0), 0, 0, False
    for path in PATHS:
        found = await row(tmp_path, own, path, NO_KEYS)
        before = _numbers(FILLS_BEFORE[own, path])
        after = _numbers(FILLS_AFTER[own, path])
        numbers = [(s.first, s.filled) for s in found]
        if (own, path) in RESTED:
            assert numbers == _numbers(RESTED[own, path])
            kept |= numbers != after
            untouched = HELD + (-FILLED if selling else FILLED)
            assert all(cell_.filled == untouched for cell_ in found)
            assert all(cell_.last == cell_.actual for cell_ in found)
            continue
        if path == "between":
            assert numbers == after
        elif not selling and own != "buy_old":
            assert numbers == before
        for cell_, (_, filled_before), outside in zip(
            found, before, OUTSIDE, strict=True
        ):
            untouched = HELD + (-FILLED if selling else FILLED)
            assert cell_.last == settled(cell_)
            assert abs(cell_.filled - cell_.actual) <= max(FILLED, abs(outside))
            short = min(filled_before, cell_.actual) - cell_.filled
            assert short <= FILLED
            under[path] += short > 0
            if cell_.filled < min(untouched, cell_.actual):
                worse += path != "between"
            if own == "buy_old":
                over += cell_.filled > max(filled_before, cell_.actual)
            if selling and path != "between":
                started = untouched if path == "seen" else HELD
                assert cell_.first >= started
    late = {"between": 4} if own == "sell_old" else {}
    assert +Counter(under) == late, LATE_SELL
    assert worse == 0 and kept
    assert (over > 0) is (own == "buy_old"), LATE_BUY


@pytest.mark.parametrize("own", OWN)
async def test_whole_holdings_with_a_cut_history_keep_the_known_limit(
    tmp_path: Path, own: str
) -> None:
    """보유가 온전하면 이중 가산의 창은 온전한 이력의 뒤와 물은 적이 없는 때뿐이다."""
    for path in PATHS:
        found = await row(tmp_path, own, path, WHOLE)
        line = RESTED.get((own, path)) or FILLS_AFTER[own, path]
        assert [(s.first, s.filled) for s in found] == _numbers(line)
        assert all(s.last == settled(s) for s in found)


def settled(seen: Seen) -> float:
    """다음 대사의 뒤의 장부. 장부가 0이 된 종목은 미귀속 보유라 고치지 않는다."""
    return seen.actual if seen.filled else 0.0


def _numbers(line: str) -> list[tuple[float, float]]:
    return [
        (float(first), float(filled))
        for first, _, filled in (part.partition(":") for part in line.split())
    ]
