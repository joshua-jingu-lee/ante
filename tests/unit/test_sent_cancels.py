"""보낸 취소를 정지와 삭제가 세는 법과 그 때를 고치기 전과 나란히 견준다 (#3965).

스펙: ``docs/specs/bot/03-design-decisions.md`` 「정지 때의 미체결 주문」과
「남은 주문의 다시 취소」. 성공이 곧 취소인 어댑터와, 받은 취소를 「보냈으나 모른다」로
올리는 어댑터를 같은 때에 돌린다. 뒤의 것을 쓰는 제품의 어댑터는 아직 없다.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import CancelUnconfirmedError
from ante.eventbus.events import OrderCancelFailedEvent, OrderCancelledEvent
from ante.gateway.cancel_confirm import CancelConfirm
from tests.unit._async_test_utils import until
from tests.unit._confirm_rig import Confirms, confirms, rows
from tests.unit._leftover_rig import relisted, rounds
from tests.unit._sent_cancels import (
    AGAIN,
    ANSWERS,
    DELETE,
    DONE,
    HALTED_AGAIN,
    KILL,
    LATER,
    OPEN,
    SHUT,
    SIZES,
    STOP,
    STRATEGY,
    SUSPEND,
    UNOPENED,
    WAITING_TITLE,
    WAYS,
    Sent,
    SentCell,
    domestic,
    limits,
    sent_cell,
    way,
)
from tests.unit._stop_limit_rig import Hands, hands, signal

__all__ = ["hands"]

BEFORE = Path(__file__).parents[1] / "fixtures" / "sent_cancels_before.json"
CONFIRMED = (DONE, LATER)
"확인이 끝내 취소됨으로 끝나는 목록."
LINE = "취소를 보내고 확인을 기다림"
UNFINISHED = "봇 정리 미완 — 직접 확인 필요"
REFUSED_LONG = pytest.mark.deadline_fact(
    "step", "거부가 되풀이되는 처음의 취소들이 단계의 기한을 넘는 칸이 있다"
)


def firsts(seen: Sent) -> list[float]:
    return [times[0] for times in seen.times]


def titles(seen: Sent) -> list[str]:
    return [title for _, title, _ in seen.notices]


def told(seen: Sent, title: str) -> list[tuple[float, str]]:
    return [(at, message) for at, name, message in seen.notices if name == title]


@REFUSED_LONG
async def test_an_adapter_whose_yes_is_the_end_sees_nothing_new(tmp_path: Path) -> None:
    """이벤트의 열, 어댑터의 부름, 셈, 정리의 JSON, 양보의 수가 글자까지 같다."""
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    after = await domestic(tmp_path)
    assert after.keys() == before.keys()
    assert [cell for cell in before if after[cell] != before[cell]] == []


@REFUSED_LONG
@pytest.mark.parametrize("bots", [1, 3])
@pytest.mark.parametrize("how", WAYS)
async def test_no_cancel_leaves_later_than_with_a_plain_yes(
    tmp_path: Path, how: str, bots: int
) -> None:
    """주문의 수와 목록의 꼴의 곱. 취소의 출구가 양보한 수도 늘지 않는다."""
    count = itertools.count()
    for size in SIZES:
        orders = limits(size, bots)
        sure = await way(tmp_path / f"{next(count)}.db", how, orders, sure=True)
        for answer in ANSWERS:
            cell = (how, size, answer)
            seen = await way(
                tmp_path / f"{next(count)}.db", how, orders, sure=False, answer=answer
            )
            for mine, theirs in zip(seen.times, sure.times, strict=True):
                assert len(mine) >= len(theirs), cell
                assert all(a <= b for a, b in zip(mine, theirs, strict=False)), cell
            pairs = zip(seen.yields, sure.yields, strict=False)
            assert all(a <= b for a, b in pairs), cell
            assert seen.repeated == [], cell
            done = "cancelled" if answer in CONFIRMED else "open"
            assert set(seen.orders) == {done}, cell
            if how in (SUSPEND, KILL):
                assert seen.returned["정지의 발행"] == 0.0, cell
            if how != AGAIN:
                assert set(seen.requests.values()) == {1}, cell
            if how == STOP:
                assert seen.returned == sure.returned, cell


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("size", [1, 3])
async def test_a_stop_counts_what_it_sent_and_calls_nothing_unfinished(
    tmp_path: Path, answer: str, size: int
) -> None:
    seen = await way(tmp_path / "a.db", STOP, limits(size), sure=False, answer=answer)
    [payload] = seen.payloads
    assert payload == {
        "cancelled": 0,
        "failed": 0,
        "lookup_failed": False,
        "incomplete": 0,
        "steps_failed": 0,
        "awaiting_confirmation": size,
    }
    assert UNFINISHED not in titles(seen)
    [(_, message)] = told(seen, "봇 중지")
    assert message.splitlines()[1:] == [
        "미체결 주문 취소: 0건 (실패 0건)",
        f"{LINE}: {size}건",
    ]


@pytest.mark.parametrize("how", [SUSPEND, KILL])
async def test_an_account_halt_tells_what_it_sent(tmp_path: Path, how: str) -> None:
    seen = await way(tmp_path / "a.db", how, limits(3), sure=False)
    [(_, message)] = told(seen, "계좌 정지 — 주문 정리 결과")
    assert message.splitlines()[1:] == [
        "미체결 주문 취소: 0건 (실패 0건)",
        f"{LINE}: 3건",
    ]


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("at", [0.0, 0.2, 0.6])
@pytest.mark.parametrize("how", [SUSPEND, KILL])
async def test_an_account_halt_after_a_stop_sends_nothing_twice(
    tmp_path: Path, how: str, at: float, answer: str
) -> None:
    """정지의 도중과 뒤, 확인이 끝나기 앞에 계좌의 정리가 이어진다."""
    plan = [(0.0, STOP, 0), (at, how, 0)]
    seen = await sent_cell(
        tmp_path / "a.db", plan, limits(3), sure=False, answer=answer
    )
    assert set(seen.requests.values()) == {1}
    assert seen.repeated == []
    [(_, message)] = told(seen, "계좌 정지 — 주문 정리 결과")
    assert f"{LINE}: 3건" in message


@pytest.mark.parametrize("size", SIZES)
async def test_a_delete_waits_once_for_the_answers(tmp_path: Path, size: int) -> None:
    """확인되면 끝나고, 아니면 예산의 환수의 앞에서 멈추고 알린다."""
    for number, answer in enumerate(ANSWERS):
        seen = await way(
            tmp_path / f"{number}.db", DELETE, limits(size), sure=False, answer=answer
        )
        last = max(firsts(seen))
        waited = seen.returned["delete 0"] - last
        [reply] = seen.replies
        if answer in CONFIRMED:
            [payload] = seen.payloads
            assert payload["cancelled"] == size, answer
            assert "awaiting_confirmation" not in payload
            assert seen.reserved == 0.0
            assert UNFINISHED not in titles(seen)
        else:
            assert "삭제가 끝나지 않은 봇입니다" in reply, answer
            assert seen.reserved > 0.0
            [(_, message)] = told(seen, UNFINISHED)
            assert f"(실패 {size}건" in message
            assert "삭제가 멈춤 — 다시 삭제하세요" in message
        assert 1.0 <= waited <= 4.0, (answer, waited)


def busy(cell: SentCell) -> None:
    """그 계좌에 나가 있는 취소가 끝나지 않아 확인이 묻지 못한다."""
    confirm: Any = cell.desk.gateway._confirm
    held = confirm.underway(cell.bots[0].config.account_id)
    held.__enter__()
    cell.kept.append(held)


def counting(left: list[int]) -> Callable[[SentCell], None]:
    """확인이 묻지 못하게 하고, 부름마다 돌아온 뒤 남은 기다림의 태스크를 센다."""

    def arrange(cell: SentCell) -> None:
        busy(cell)
        play = cell._one

        async def one(at: float, how: str, number: int) -> None:
            await play(at, how, number)
            await cell._until(cell.now() + 0.1)
            names = [str(task.get_coro()) for task in asyncio.all_tasks()]
            left.append(sum("CancelConfirm.ended" in name for name in names))

        cell._one = one  # type: ignore[method-assign]

    return arrange


async def test_a_delete_waits_no_longer_than_its_limit(tmp_path: Path) -> None:
    left: list[int] = []
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, DELETE, 0)],
        limits(3),
        sure=False,
        arrange=counting(left),
    )
    assert left == [0]
    assert seen.returned["delete 0"] == pytest.approx(0.3 + 15.0, abs=0.2)
    [(_, message)] = told(seen, UNFINISHED)
    assert "확인을 기다림 3건" in message
    assert "삭제가 멈춤 — 다시 삭제하세요" in message
    assert set(seen.requests.values()) == {1}


STEP_ROWS = {
    0: (55.0, 1, "실패 0, 미완 0, 기다림 1"),
    1: (62.4, 2, "실패 1, 미완 0, 기다림 1"),
    2: (69.0, 3, "실패 2, 미완 0, 기다림 1"),
    3: (69.0, 4, "실패 3, 미완 0, 기다림 1"),
    4: (69.7, 5, "실패 4, 미완 0, 기다림 1"),
}
"""앞에서 거부된 취소의 수마다 (삭제가 돌아온 때, 고치기 전의 실패의 수, 알림의 셈).

삭제는 40초에 시작하고 단계의 기한은 70초다. 거부 하나가 7.4초를 쓴다. 고치기 전의
미완은 모두 0이다. 넷이면 남은 기한이 셈의 여유보다 짧아 기다리지 않는다."""


def counted(seen: Sent) -> tuple[int, int, int, int]:
    """마지막 「봇 정리 미완」의 (취소, 실패, 미완, 확인을 기다림)."""
    message = told(seen, UNFINISHED)[-1][1]
    found = []
    for word in ("주문 취소: ", "실패 ", "미완 ", "확인을 기다림 "):
        _, _, rest = message.partition(word)
        found.append(int(rest.split("건")[0]) if rest else 0)
    return found[0], found[1], found[2], found[3]


async def late_delete(
    path: Path, refused: int, *, sent: int = 1, read: float = 0.0, ends: bool = False
) -> tuple[Sent, list[int]]:
    """확인이 묻지 못하는 삭제. ``read`` 는 기다린 뒤 추적을 한 번 읽는 데 드는 때다.

    ``ends`` 면 기다리는 동안 보낸 것의 첫째가 다른 길로 취소된다.
    """
    left: list[int] = []

    def arrange(cell: SentCell) -> None:
        tracker, play = cell.desk.tracker, cell._one
        get = tracker.get

        async def slow(order_id: str) -> Any:
            if read and 69.0 <= cell.now() < 70.9:
                await cell.sleeps.sleep(read)
            return await get(order_id)

        async def watch() -> None:
            await cell._until(40.0)
            busy(cell)
            tracker.get = slow  # type: ignore[method-assign]
            if ends:
                await cell._until(66.0)
                await tracker.mark_terminal(cell.ids[refused], "cancelled")
            await cell._until(71.0)
            manager = cell.desk.manager
            assert manager is not None
            left.append(len(manager._executors[cell.bots[0].bot_id].orphans))

        async def one(at: float, how: str, number: int) -> None:
            if how == DELETE:
                await asyncio.gather(watch(), play(at, how, number))
                return
            await play(at, how, number)

        cell._one = one  # type: ignore[method-assign]

    seen = await sent_cell(
        path,
        [(0.0, STOP, 0), (40.0, DELETE, 0)],
        [("L", "refused", 0)] * refused + limits(sent),
        sure=False,
        answer=UNOPENED,
        horizon=80.0,
        back=1000.0,
        arrange=arrange,
    )
    return seen, left


@pytest.mark.parametrize("refused", STEP_ROWS)
async def test_a_delete_waits_no_longer_than_its_step(
    tmp_path: Path, refused: int
) -> None:
    """앞의 취소들이 단계의 기한을 먼저 썼으면 남은 만큼만 기다리고, 셈은 남는다."""
    back, before, shown = STEP_ROWS[refused]
    seen, left = await late_delete(tmp_path / "a.db", refused)
    cancelled, failed, incomplete, waiting = counted(seen)
    assert f"실패 {failed}, 미완 {incomplete}, 기다림 {waiting}" == shown
    assert (cancelled, failed + waiting) == (0, before)
    assert seen.returned["delete 0"] == pytest.approx(back, abs=0.25)
    assert "삭제가 멈춤 — 다시 삭제하세요" in told(seen, UNFINISHED)[-1][1]
    assert left == [0]


async def test_what_ended_during_the_wait_is_counted_as_it_ended(
    tmp_path: Path,
) -> None:
    seen, _ = await late_delete(tmp_path / "a.db", 3, sent=2, ends=True)
    assert counted(seen) == (1, 3, 0, 1)


@pytest.mark.parametrize("read", [0.4, 0.9])
async def test_a_slow_read_after_the_wait_keeps_the_count(
    tmp_path: Path, read: float
) -> None:
    seen, left = await late_delete(tmp_path / "a.db", 3, read=read)
    assert counted(seen) == (0, 3, 0, 1)
    assert left == [0]


@pytest.mark.deadline_fact("step", "셈을 읽는 데 여유보다 오래 걸리면 미완이다")
async def test_a_read_longer_than_its_margin_is_unfinished(tmp_path: Path) -> None:
    seen, _ = await late_delete(tmp_path / "a.db", 3, read=1.5)
    assert counted(seen) == (0, 0, 1, 0)


async def test_a_handed_cancel_stays_when_the_first_is_waiting(
    tmp_path: Path,
) -> None:
    """나가 있던 다시 취소가 「보냄」으로 끝나면 계좌의 정지가 맡긴 취소를 내지 않는다.

    그 취소는 정지가 만난 것이라 다음 회차가 다시 보낸다. 확인하지 못해도 「주문 취소
    실패」는 처음의 정지의 것뿐이고 뒤의 회차가 알린다.
    """
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0), (120.05, SUSPEND, 0)],
        [("L", "refused", 0)],
        sure=False,
        answer=OPEN,
        horizon=290.0,
        back=50.0,
    )
    [(_, swept)] = told(seen, "계좌 정지 — 주문 정리 결과")
    assert "취소하지 않고 남긴 열린 주문: 1건" in swept
    assert [t for t in seen.times[0] if 100.0 < t < 200.0] == [120.0, 180.0]
    assert [at < 10.0 for at, _ in told(seen, "주문 취소 실패")] == [True]
    [(at, _)] = told(seen, WAITING_TITLE)
    assert 180.0 <= at < 242.0
    assert seen.repeated == []


@pytest.mark.parametrize("other", [STOP, SUSPEND, KILL, STRATEGY, DELETE])
@pytest.mark.parametrize("at", [0.0, 0.1, 0.8, 2.0])
async def test_the_wait_of_a_delete_delays_no_other_halt(
    tmp_path: Path, other: str, at: float
) -> None:
    """첫 봇의 삭제가 상한까지 기다리는 동안 다른 봇의 정지와 계좌의 정지가 온다."""
    plan = [(0.0, DELETE, 0), (at, other, 1)]
    orders = limits(9, 3)
    sure = await sent_cell(tmp_path / "a.db", plan, orders, sure=True)
    seen = await sent_cell(tmp_path / "b.db", plan, orders, sure=False, arrange=busy)
    assert seen.returned["delete 0"] > 15.0
    hit = [n for n, times in enumerate(sure.times) if times]
    assert [n for n, times in enumerate(seen.times) if times] == hit
    assert all(seen.times[n][0] <= sure.times[n][0] for n in hit)
    assert seen.repeated == []
    if other in (SUSPEND, KILL):
        assert seen.returned["정지의 발행"] == at
    if other in (STOP, STRATEGY):
        assert seen.returned[f"{other} 1"] <= sure.returned[f"{other} 1"]


async def test_another_bot_waits_at_most_one_more_round_for_a_delete(
    tmp_path: Path,
) -> None:
    """받아들인 대가: 삭제가 기다리는 동안 그 계좌의 다시 취소가 비킨다."""
    orders = [("L", "refused", 1), ("L", "ok", 0)]
    at = {}
    for name, plan in {
        "혼자": [(0.0, STOP, 1)],
        "겹침": [(0.0, STOP, 1), (119.0, DELETE, 0)],
    }.items():
        seen = await sent_cell(
            tmp_path / f"{len(at)}.db",
            plan,
            orders,
            sure=False,
            answer=OPEN,
            horizon=200.0,
            back=50.0,
            arrange=busy,
        )
        at[name] = min(t for t in seen.times[0] if t > 60.0)
    assert at == {"혼자": 120.0, "겹침": 180.0}


async def test_a_strategy_cancel_always_leaves(tmp_path: Path) -> None:
    """확인을 기다리는 주문이어도 전략의 취소는 나가고, 뒤의 정지는 다시 내지 않는다."""
    plan = [(0.0, STRATEGY, 0), (0.6, STRATEGY, 0), (1.2, STOP, 0)]
    seen = await sent_cell(tmp_path / "a.db", plan, limits(3), sure=False, answer=OPEN)
    assert [len(times) for times in seen.times] == [2, 2, 2]
    assert seen.repeated == []
    assert seen.payloads[0]["awaiting_confirmation"] == 3


@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("size", [1, 3])
async def test_what_is_never_confirmed_is_told_as_left(
    tmp_path: Path, size: int, answer: str
) -> None:
    """정지의 취소가 확인되지 않았으면 첫 다시 취소의 회차가 알린다."""
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0)],
        limits(size),
        sure=False,
        answer=answer,
        horizon=290.0,
    )
    left = told(seen, WAITING_TITLE)
    lost = told(seen, "주문 취소 실패")
    if answer in CONFIRMED:
        assert left == lost == []
        return
    assert len(lost) == size
    assert all(at < 10.0 for at, _ in lost)
    [(at, message)] = left
    assert 120.0 <= at < 122.0
    assert f"취소되지 않은 주문 {size}건" in message
    again = [[t for t in times if t > 60.0] for times in seen.times]
    assert all(len(times) == 3 for times in again)


@pytest.mark.parametrize("answer", ANSWERS)
async def test_only_waiting_is_not_told_as_left(tmp_path: Path, answer: str) -> None:
    """처음 보낸 다시 취소의 회차는 알리지 않고, 확인하지 못한 다음 회차가 알린다."""
    seen = await way(tmp_path / "a.db", AGAIN, limits(1), sure=False, answer=answer)
    times = [at for at, _ in told(seen, WAITING_TITLE)]
    if answer in CONFIRMED:
        assert times == []
        [(_, message)] = told(seen, "멈춘 봇의 남은 주문 정리 끝")
        assert "취소 1건, 이미 끝남 0건, 그만둠 0건" in message
    else:
        assert times == [pytest.approx(180.1, abs=0.2)]


@pytest.mark.parametrize("at", HALTED_AGAIN)
@pytest.mark.parametrize("how", [SUSPEND, KILL])
async def test_an_account_halt_makes_what_is_left_told_again(
    tmp_path: Path, how: str, at: float
) -> None:
    """이미 「남음」을 알린 봇이어도 계좌의 정지 뒤의 다시 취소가 한 번 더 알린다.

    회차의 도중에 온 정지면 그 회차는 앞의 것으로 치고 그 뒤의 회차가 알린다. 정지가
    확인을 기다리는 것을 만났으면 바로 다음 회차다.
    """
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0), (at, how, 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=430.0,
    )
    *first, again = (when for when, _ in told(seen, WAITING_TITLE))
    assert first == [pytest.approx(120.1, abs=0.2)]
    assert at + 59.0 <= again <= at + 121.0
    assert seen.repeated == []


@pytest.mark.parametrize("how", [STOP, DELETE, SUSPEND, KILL])
async def test_a_cancel_that_was_not_taken_waits_for_the_next_round(
    tmp_path: Path, how: str
) -> None:
    """받아들인 대가: 앞의 취소가 먹지 않았어도 정지는 다시 보내지 않고 다음 회차다."""
    seen = await sent_cell(
        tmp_path / "a.db",
        [(0.0, STRATEGY, 0), (1.5, how, 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=170.0,
    )
    assert seen.times == [[0.0, 60.0, 120.0]]
    assert seen.orders == ["open"]
    assert len(told(seen, WAITING_TITLE)) == 1


async def test_a_round_passes_by_an_order_still_waiting(tmp_path: Path) -> None:
    """확인이 다음 회차까지 끝나지 않으면 그 주문의 다시 취소는 그 뒤의 회차다."""
    plan, orders = [(0.0, STOP, 0)], limits(1)
    calm = await sent_cell(
        tmp_path / "a.db", plan, orders, sure=False, answer=OPEN, horizon=250.0
    )
    seen = await sent_cell(
        tmp_path / "b.db",
        plan,
        orders,
        sure=False,
        answer=OPEN,
        horizon=250.0,
        arrange=busy,
    )
    assert calm.times == [[0.0, 120.0, 180.0, 240.0]]
    assert seen.times == [[0.0, 120.0, 240.0]]


async def test_a_waiting_order_is_remembered_for_the_last_word(tmp_path: Path) -> None:
    """목록에서 빠진 봇의 주문도 기다리는 동안 종료가 셀 것에 든다."""
    kept: list[int] = []

    def arrange(cell: SentCell) -> None:
        tell = cell.works._tell
        manager: Any = cell.desk.manager

        async def noted(account_id: str, asked: set[str]) -> None:
            get, manager.get_bot = manager.get_bot, lambda _: None
            try:
                if manager._confirm.holds(cell.ids[0]):
                    kept.append(cell.works.unlisted_orders().count(cell.ids[0]))
            finally:
                manager.get_bot = get
            await tell(account_id, asked)

        cell.works._tell = noted  # type: ignore[method-assign]

    await sent_cell(
        tmp_path / "a.db",
        [(0.0, STOP, 0)],
        limits(1),
        sure=False,
        answer=OPEN,
        horizon=130.0,
        arrange=arrange,
    )
    assert kept == [1]


async def test_the_memory_starts_over_after_a_restart(hands: Hands) -> None:
    """다시 띄운 뒤 첫 다시 취소는 알리지 않고, 그 확인이 끝난 다음 회차가 알린다."""
    gate = asyncio.Event()

    def unsure(desk: Any) -> None:
        cancel = desk.broker.cancel_order
        taken = desk.exchange._cancel

        def alive(body: Any) -> Any:
            made = taken(body)
            desk.exchange.orders[body["ORGN_ODNO"]].open = True
            return made

        async def ordered(order_id: str, **more: Any) -> bool:
            assert await cancel(order_id, **more)
            raise CancelUnconfirmedError("주문 전송 완료")

        async def nap(seconds: float) -> None:
            await gate.wait()
            clock_.advance(seconds)

        clock_ = hands.clock
        desk.exchange._cancel = alive
        desk.broker.cancel_order = ordered
        desk.gateway._confirm._sleep = nap
        desk.manager.set_cancel_confirm(desk.gateway._confirm)

    async def ended(desk: Any) -> None:
        gate.set()
        line = desk.gateway._confirm._lines
        await until(lambda: all(x.task.done() for x in line.values()), "확인의 끝")
        gate.clear()

    desk = await hands.boot()
    unsure(desk)
    try:
        [order] = await desk.give(signal("limit"))
        assert (await desk.stop()).awaiting_confirmation == 1
        await ended(desk)
        desk = await relisted(hands)
        unsure(desk)
        assert not desk.manager.confirm_failed(order)
        await rounds(desk, hands, 2)
        assert WAITING_TITLE not in desk.titles()
        await ended(desk)
        await rounds(desk, hands, 1)
        assert WAITING_TITLE in desk.titles()
        assert await desk.status(order) == "open"
    finally:
        gate.set()
        await desk.gateway.close()


@pytest.mark.deadline_fact("step", "종료가 삭제의 기다림을 끊는다")
async def test_a_shutdown_cuts_the_wait_of_a_delete(tmp_path: Path) -> None:
    """종료는 삭제의 기다림에 상한보다 오래 붙들리지 않고, 남은 주문을 알린다."""
    left: list[int] = []
    plan = [(0.0, DELETE, 0), (1.0, SHUT, 0)]
    seen = await sent_cell(
        tmp_path / "a.db", plan, limits(3), sure=False, arrange=counting(left)
    )
    assert seen.returned["shut 0"] <= 11.5
    assert seen.orders == ["open"] * 3
    assert left == [0, 0]
    assert any(title.startswith("서버를 끄는데") for title in titles(seen))


# ── 확인의 것 ──


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Confirms]:
    async with confirms(tmp_path / "confirm.db") as made:
        yield made


@pytest.mark.parametrize("done", [True, False])
async def test_a_wait_covers_an_end_still_being_told(
    desk: Confirms, done: bool
) -> None:
    """끝을 내는 동안은 더 맡고 있지 않지만, 기다림은 그 발행까지다."""
    confirm: CancelConfirm = desk.gateway._confirm
    order_id, number = await desk.open()
    other, _ = await desk.open()
    desk.street.answers = [rows(number, cancelled=done), rows(number, cancelled=done)]
    held, reached = asyncio.Event(), asyncio.Event()
    kind = "취소됨" if done else "실패"

    async def slow(event: Any) -> None:
        reached.set()
        await held.wait()

    wanted = OrderCancelledEvent if done else OrderCancelFailedEvent
    desk.stack.bus.subscribe(wanted, slow, priority=-5)
    try:
        assert not confirm.holds(order_id)
        await asyncio.wait_for(confirm.ended([order_id, other]), 1.0)
        await desk.cancel(order_id)
        assert confirm.holds(order_id)
        assert not confirm.holds(other)
        await asyncio.wait_for(confirm.ended([other]), 1.0)
        waiting = asyncio.ensure_future(confirm.ended([order_id]))
        while not reached.is_set():
            await until(lambda: reached.is_set() or bool(desk.naps.parked))
            if not reached.is_set():
                desk.naps.wake()
        assert not confirm.holds(order_id), kind
        late = asyncio.ensure_future(confirm.ended([order_id]))
        await asyncio.sleep(0.01)
        assert not waiting.done()
        assert not late.done()
        held.set()
        await asyncio.wait_for(asyncio.gather(waiting, late), 5.0)
        assert (order_id in confirm.ever_unconfirmed) is not done
    finally:
        held.set()
