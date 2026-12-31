"""접수 여부를 모르는 매수의 예약은 그 주문을 끝낼 때까지 묶인다 (#3945 V3, V4).

표는 ``_reservation_table.py`` 이고, 고치기 전의 소스로 뜬 것과 칸마다 나란히 견준다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from ante.core import clock
from ante.eventbus.events import (
    OrderFailedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
)
from ante.treasury import Treasury
from tests.e2e.judges import judge_ledger
from tests.unit._reservation_table import (
    CELLS,
    CUT,
    DEAD,
    KINDS,
    LOST,
    UNKNOWN,
    UNSAVED,
    UNTRACKED,
    _copied,
    buy,
    table,
    unpacked,
)
from tests.unit._stop_limit_rig import ACCOUNT, BOT, COST, KST, Hands, signal, within
from tests.unit._unanswered_rig import DAY, OTHER, TITLE, World, world

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/reservation_table_before.json"
HELD = "이 주문의 예약은 끝이 정해질 때까지 묶입니다."
AT_LEAST = "매수의 예약은 적어도 끝이 정해질 때까지 묶입니다."
MONEY = ("reserved", "budget", "idle")
ALREADY_HELD = {"추적의 실패", DEAD}
"""고치기 전에도 끝낸 뒤까지 예약이 남던 제출의 끝. 추적의 실패는 되살리지 않는 주문의
것이다. 되살린 주문의 것은 ``test_revived_reservations.py`` 가 본다."""
RELEASE_FAILED = {UNSAVED}
"""실패의 처리의 해제가 저장에 실패한 제출의 끝. 고치기 전에는 풀지 못한 예약이 봇의
정지까지 남았고, 지금은 마지막 물음의 뒤 풀린다. 이 표에서 예약이 전보다
일찍 풀리는 칸은 이것뿐이다. 풀 차례마다의 실패는 ``test_release_turns.py`` 가 본다."""
FORGOTTEN = "다시 띄움"
"실패의 통보가 없던 주문은 여기서 끝낸 뒤에도 봇의 정지나 삭제까지 묶인다(대가)."


async def test_only_the_reservation_of_an_unknown_buy_is_freed_later(
    tmp_path: Path,
) -> None:
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    now = await table(tmp_path, CELLS, unrevived=UNKNOWN)
    assert now.keys() == before.keys()
    changed, left, early, unreserved = set(), set(), set(), 0
    for cell, seen in now.items():
        _, ending, fact, path = cell.split(" / ")
        old = before[cell]
        if ending not in UNKNOWN:
            assert seen == old, cell
            continue
        removed = path == "봇의 삭제"
        for was, at in zip(old, seen, strict=True):
            where = (cell, at["when"])
            if at["reserved"] < was["reserved"]:
                early.add((ending, path))
                assert at["record"] != ["모름"], where
            if "모름" in at["record"] and not removed:
                assert at["reserved"] == COST, where
        if [[a[n] for n in MONEY] for a in seen] != [
            [a[n] for n in MONEY] for a in old
        ]:
            changed.add((ending, path))
        if seen[-1]["reserved"]:
            left.add((ending, path, fact in ("부분 체결", "전량 체결")))
            assert seen[-1]["record"] == ["끝남"], cell
        else:
            assert seen[-1]["record"] == [], cell
        lost = seen[1]["reserved"] == 0
        unreserved += lost and fact != "접수되지 않음"
    paths = {cell.split(" / ")[3] for cell in CELLS}
    asked = UNKNOWN - ALREADY_HELD - RELEASE_FAILED
    assert unreserved == 0
    held_until_a_stop = ("온전한 목록", "끊긴 목록")
    assert early == {(e, p) for e in RELEASE_FAILED for p in held_until_a_stop}
    running = ("온전한 목록", "끊긴 목록", FORGOTTEN)
    assert left == {
        *((ending, p, False) for ending in ALREADY_HELD for p in running),
        *(
            (ending, p, True)
            for ending in UNKNOWN
            for p in (*running, "봇의 정지", "계좌의 정지")
        ),
    }
    assert changed == {
        *((ending, p) for ending in asked for p in paths),
        *(("추적의 실패", p) for p in ("봇의 정지", "계좌의 정지", FORGOTTEN)),
        *((DEAD, p) for p in ("봇의 정지", "계좌의 정지", FORGOTTEN)),
        *((UNSAVED, p) for p in (*running, "봇의 정지", "계좌의 정지")),
    }


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    manual = Hands(tmp_path / "clock").clock
    with clock.use_clock(manual):
        async with world(tmp_path / "ledger.db", manual) as made:
            yield made


# ── 통보의 앞에 모름이 된다 ──


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("ending", [*LOST, CUT, UNTRACKED])
async def test_a_buy_that_answers_the_notice_is_refused(
    at: World, ending: str, kind: str
) -> None:
    """실패나 접수의 통보를 받은 자리에서 낸 같은 봇의 같은 종목의 매수는 가드가 막는다.

    통보의 때에 매수의 관문이 읽는 까닭에도 그 주문이 있다."""
    desk = at.desk
    seen: list[object] = []

    async def again(event: OrderFailedEvent | OrderSubmittedEvent) -> None:
        if seen:
            return
        seen.append([d.kind.name for d in desk.tracker.doubts(ACCOUNT)])
        await desk.bus.publish(replace(asked[0], **fresh()))

    def fresh() -> dict[str, object]:
        made = OrderRequestEvent(account_id=ACCOUNT)
        return {"event_id": made.event_id, "timestamp": made.timestamp}

    asked: list[OrderRequestEvent] = []
    desk.bus.subscribe(OrderRequestEvent, asked.append, priority=1000)
    desk.bus.subscribe(OrderFailedEvent, again)
    desk.bus.subscribe(OrderSubmittedEvent, again)
    await buy(at, kind, ending, "체결 0")
    assert seen == [["UNANSWERED"]]
    assert len(asked) == 2
    [rejected] = desk.seen[OrderRejectedEvent]
    assert "Unrecovered buy guard" in rejected.reason
    assert len(desk.exchange.orders) == 1


async def test_a_buy_that_is_being_sent_does_not_refuse_the_next(at: World) -> None:
    """접수되는 주문은 보내는 동안에도 통보의 때에도 모름이 아니다."""
    seen: list[object] = []
    tracker = at.desk.tracker

    def look(_: object) -> None:
        seen.append((tracker.doubts(ACCOUNT), tracker.submissions.unknown(ACCOUNT)))

    at.desk.bus.subscribe(OrderSubmittedEvent, look)
    at.desk.bus.subscribe(OrderSubmittedEvent, look, priority=100)
    await buy(at, "limit", "성공", "체결 0")
    assert seen == [([], [])] * 2


# ── 묶인 동안의 대가 ──


async def test_another_buy_may_lack_the_budget_until_the_order_ends(at: World) -> None:
    """접수되지 않은 주문의 예약도 묶여, 그동안 같은 봇의 다른 매수가 거부된다."""
    await buy(at, "limit", "답 없음", "접수되지 않음")
    rest = at.desk.available()
    big = replace(signal("limit", quantity=(rest + COST / 2) // 1000), symbol=OTHER)
    await at.desk.give(big)
    [rejected] = at.desk.seen[OrderRejectedEvent]
    assert rejected.reason.startswith("insufficient_budget: need ")
    for freed in (0.0, COST):
        at.hands.clock.advance(DAY)
        await at.poll()
        assert at.desk.available() == rest + freed
    at.desk.forget()
    await at.desk.give(big)
    assert at.desk.seen[OrderRejectedEvent] == []


async def test_held_reservations_add_up_and_the_notices_have_the_amounts(
    at: World,
) -> None:
    """목록이 온전하지 않은 날이 이어지면 묶인 예약이 쌓인다. 이어지는 알림은 주문마다의
    금액을 싣는다."""
    free = at.desk.available()
    orders = []
    for symbol in ("000270", OTHER):
        at.exchange.refusals = [TimeoutError]
        orders += await at.desk.give(replace(signal("limit"), symbol=symbol))
        at.exchange.cut.add(clock.now(KST).strftime("%Y%m%d"))
        at.hands.clock.advance(DAY)
        await at.poll()
    assert at.desk.available() == pytest.approx(free - 2 * COST)
    told = [n.message for n in at.told if n.title == TITLE]
    assert all(any(order in text for text in told) for order in orders)
    assert told[-1].count(f"묶인 예약 {COST:,.0f}원") == 2
    budget = at.desk.treasury.get_budget(BOT)
    assert budget is not None and budget.reserved == pytest.approx(2 * COST)


# ── 공통 판정 ──


@pytest.mark.parametrize(
    ("ending", "stopped", "broken"),
    [
        ("답 없음", False, ("_release_expired_reservations", "reclaim")),
        (UNTRACKED, False, ("_release_expired_reservations", "reclaim")),
        ("답 없음", True, ("_release_expired_reservations",)),
        ("답 없음", False, ()),
    ],
    ids=["답 없음", "추적의 실패", "정지된 봇", "회수가 돈다"],
)
async def test_the_judge_finds_an_ended_order_that_was_not_freed(
    at: World,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    stopped: bool,
    broken: tuple[str, ...],
) -> None:
    """회수가 아무것도 풀지 않는 결함은 정상 종료한 장부에서 e2e의 R4가 찾는다."""

    async def nothing(*_: object) -> None:
        return None

    for name in broken:
        full = "reclaim_bot_reservations" if name == "reclaim" else name
        monkeypatch.setattr(Treasury, full, nothing)
    at.keep_unrevived()
    await buy(at, "limit", ending, "체결 0")
    if stopped:
        await at.desk.stop()
    at.exchange.close()
    at.hands.clock.advance(DAY)
    await at.poll()
    await at.desk.shut()
    found = [finding.rule for finding in judge_ledger(at.desk.path)]
    assert found == (["R4"] if broken else [])


# ── 끝낸 뒤에도 예약이 남은 주문 ──


async def _held_after_the_end(at: World, ending: str, fact: str = "부분 체결") -> None:
    """예약이 남은 채 마지막 물음까지 지난, 추적을 되살리지 않은 매수."""
    at.keep_unrevived()
    await buy(at, "limit", ending, fact)
    for _ in range(2):
        at.exchange.close()
        at.hands.clock.advance(DAY)
        await at.poll()
    [row] = at.desk.tracker.submissions.left(ACCOUNT)
    assert row.absent_at is not None
    assert list(at.desk.reserved().values()) == [COST]
    at.told.clear()
    at.exchange.asked.clear()


@pytest.mark.parametrize(
    ("fact", "words"),
    [("체결 0", "예약이 남아 있습니다"), ("부분 체결", "예약을 풀지 않았습니다")],
)
@pytest.mark.parametrize("ending", [UNTRACKED, DEAD])
async def test_a_row_that_stays_asks_nothing_more_and_is_told(
    at: World, ending: str, fact: str, words: str
) -> None:
    """마지막 물음의 뒤에는 그 날을 다시 묻지 않고, 6시간마다 알린다."""
    await _held_after_the_end(at, ending, fact)
    for _ in range(3 * 24):
        at.hands.clock.advance(DAY / 24)
        await at.poll()
    assert at.exchange.asked == []
    assert [n.title for n in at.told] == [TITLE] * 12
    assert all(words in n.message for n in at.told)
    assert list(at.desk.reserved().values()) == [COST]


async def test_the_days_are_asked_once_more_after_a_restart(at: World) -> None:
    """물음을 마쳤다는 기억은 메모리에만 있다. 다시 띄우면 그 날을 한 번 더 묻는다."""
    await _held_after_the_end(at, UNTRACKED)
    copied = _copied(at)
    at.hands.path = copied
    await at.reboot()
    for _ in range(5):
        at.hands.clock.advance(60.0)
        await at.poll()
    assert at.exchange.asked == [(at.sent_on, at.sent_on)]


@pytest.mark.parametrize("ending", [UNTRACKED, DEAD])
@pytest.mark.parametrize("how", ["정지", "삭제"])
async def test_a_stop_or_a_deletion_ends_the_row_and_the_reservation(
    at: World, how: str, ending: str
) -> None:
    await _held_after_the_end(at, ending)
    manager = at.desk.manager
    assert manager is not None
    if how == "정지":
        await at.desk.stop()
    else:
        await within(manager.remove_bot(BOT))
    assert at.desk.reserved() == {}
    await at.poll()
    assert at.desk.tracker.submissions.left(ACCOUNT) == []
    assert await at.desk.db.fetch_all("SELECT * FROM order_submissions") == []


async def test_a_row_is_not_dropped_before_its_reservation(at: World) -> None:
    """끝낸 뒤 회수가 이어서 실패하면 행도 남고, 회수한 다음 폴이 지운다."""
    at.reclaims = False
    await buy(at, "limit", "답 없음", "접수되지 않음")
    for _ in range(3):
        at.hands.clock.advance(DAY)
        await at.poll()
    assert len(at.desk.tracker.submissions.left(ACCOUNT)) == 1
    await at.desk.treasury._release_expired_reservations()
    assert at.desk.reserved() == {}
    await at.poll()
    assert at.desk.tracker.submissions.left(ACCOUNT) == []


async def test_the_notices_of_an_unknown_buy_say_that_its_reservation_is_held(
    at: World,
) -> None:
    await buy(at, "limit", "답 없음", "접수되지 않음")
    at.hands.clock.advance(6 * 3600.0)
    await at.poll()
    first, again = [n for n in at.told if n.title == TITLE]
    assert HELD in first.message and AT_LEAST in again.message


@pytest.mark.parametrize("ending", [UNTRACKED, DEAD])
async def test_the_notice_does_not_promise_a_release_at_the_end(
    at: World, ending: str
) -> None:
    """실패의 통보 없이 모르게 된 매수의 예약은 끝난 뒤에도 남는다."""
    at.keep_unrevived()
    await buy(at, "limit", ending, "체결 0")
    at.told.clear()
    at.hands.clock.advance(6 * 3600.0)
    await at.poll()
    [notice] = [n for n in at.told if n.title == TITLE]
    assert AT_LEAST in notice.message and HELD not in notice.message


async def test_the_notice_of_an_unknown_sell_does_not(at: World) -> None:
    await at.desk.hold()
    at.told.clear()
    at.exchange.refusals = [TimeoutError]
    await at.desk.give(signal("limit", "sell"))
    assert at.told and all("예약" not in n.message for n in at.told)
