"""여는 조건이 서지 않으면 취소를 확인하지 않는다 (#3965, 스펙 broker-adapter/09).

조건은 넷이다: 날짜의 기준이 현지다, 같은 현지 날짜에 번호가 다시 쓰이지 않는다, 완료된
취소의 번호에는 산 수량이 없고 앱에서 정정한 옛 번호에 보낸 취소는 완료로 적히지 않는다,
완료된 취소가 보일 때 원주문의 행의 체결은 마지막 값이다. 모두 선 세계와 하나만 어긴
세계의 전수를 나란히 세어 저마다 지키는 것을 보인다. 세계는 ``_cancel_worlds`` 가 만들고
답은 실제 해외 어댑터의 물음이 만든다.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ante.broker.base import HistoryProof
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.core import clock
from ante.gateway.cancel_confirm import doubt
from tests.conftest import ManualClock
from tests.unit import _cancel_worlds as worlds
from tests.unit import test_kis_overseas_end as ends
from tests.unit._budget_overlap_rig import ACCOUNT, BOT
from tests.unit._confirm_rig import LOT, UNSURE, Confirms, confirms, rows
from tests.unit.test_cancel_doubt import ORDER, answer

WRONG = ("산 주문", "전량 체결", "체결을 모름", "번호 없이 적힘")
PROTECTED = {
    worlds.KEPT: set(),
    worlds.DATE: {"산 주문", "전량 체결", "체결을 모름"},
    worlds.NUMBER: {"산 주문", "전량 체결", "체결을 모름"},
    worlds.ALIVE: {"산 주문"},
    worlds.OLD: {"산 주문", "체결을 모름"},
    worlds.LATE: {"전량 체결", "체결을 모름"},
}
"""세계마다 취소로 잘못 적히는 것. 모두 선 세계에는 없고, 받은 번호가 없으면 어디에도
없다."""


@pytest.fixture(autouse=True)
def raw(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    same = SimpleNamespace(from_row=lambda cells: cells)
    monkeypatch.setattr(ends, "KISOverseasOrderRow", same)
    with clock.use_clock(ManualClock(datetime(2026, 12, 28, 18, 0, tzinfo=UTC))):
        yield


async def test_each_condition_keeps_what_the_opened_world_never_does() -> None:
    """모두 선 세계의 틀린 칸은 0이다. 하나만 어긴 세계마다 틀린 칸이 있다."""
    tally = await worlds.walk()
    assert {name: count["칸"] for name, count in tally.items()} == {
        worlds.KEPT: 1_927_800,
        worlds.DATE: 1_927_800,
        worlds.NUMBER: 477_360,
        worlds.ALIVE: 34_020,
        worlds.OLD: 1_088_640,
        worlds.LATE: 272_160,
    }
    assert tally[worlds.KEPT]["취소로 적힘"] == 840
    seen = {name: {w for w in WRONG if count[w]} for name, count in tally.items()}
    assert seen == PROTECTED


DAY, NEXT = "20261228", "20261229"
OURS, OTHERS = ends.CANCEL, "0000000055"


async def _ends(order: Any, *others: Any, filled: float = 0.0) -> bool:
    """그 행들의 답에서 우리 주문을 취소로 끝났다고 하는지. ``None`` 은 없는 행이다.

    우리 취소의 번호는 ``OURS`` 다."""
    shown = [cells for cells in (order, *others) if cells is not None]
    tracked = replace(ORDER, recorded_filled_qty=filled)
    return doubt(tracked, await answer(shown), [OURS]) == ""


def _others(**cells: Any) -> Any:
    """남이 낸 완료된 취소의 행. 이 번호를 가리킨다."""
    given = {"rvse_cncl_dvsn": "02", "orgn_odno": ends.ORDER, "ord_dt": DAY, **cells}
    return ends.row(OTHERS, **given)


@pytest.mark.parametrize("filled", [0, 3])
async def test_a_cancel_of_another_never_ends_this_order(filled: int) -> None:
    """같은 번호의 다른 주문의 취소, 앱의 취소와 일부 취소는 근거가 아니다. 우리 취소의
    행이면 근거다."""
    order = ends.row(ends.ORDER, ord_dt=DAY, left=0, filled=filled)
    change = ends.change(ord_dt=DAY)
    assert not await _ends(order, _others(), filled=filled)
    assert not await _ends(order, _others(), change, filled=filled)
    assert not await _ends(order, _others(), _others(ord_dt=NEXT), filled=filled)
    assert not await _ends(order, ends.cancel(ord_dt=NEXT), filled=filled)
    assert await _ends(order, ends.cancel(ord_dt=DAY), filled=filled)
    assert await _ends(order, _others(), ends.cancel(ord_dt=DAY), filled=filled)


async def test_a_pair_of_numbers_used_again_can_still_be_read_as_ours() -> None:
    """같은 현지 날짜에 주문과 취소의 번호가 함께 다시 쓰이면 가르지 못한다. 그래서 여는
    조건이다."""
    again = ends.row(ends.ORDER, ord_dt=DAY)
    assert await _ends(None, again, ends.cancel(ord_dt=DAY))
    assert not await _ends(None, again, _others())


async def test_a_done_cancel_of_a_revised_number_can_hide_the_new_one() -> None:
    """옛 번호에 보낸 취소가 완료로 적히면, 정정의 행이 보이기 전에는 새 번호를 모른다.
    그래서 여는 조건이다."""
    old, sent = ends.row(ends.ORDER, ord_dt=DAY), ends.cancel(ord_dt=DAY)
    assert await _ends(old, sent)
    assert not await _ends(old, sent, ends.change(ord_dt=DAY))


@pytest.fixture
async def unknown(tmp_path: Path) -> AsyncIterator[Confirms]:
    async with confirms(tmp_path / "unknown.db", opened=False) as made:
        yield made


async def test_an_adapter_without_proofs_is_never_asked(unknown: Confirms) -> None:
    """여는 조건이 서지 않으면 묻지 않고 확인하지 못함으로 끝내며 예약을 둔다."""
    opened = [await unknown.open() for _ in range(3)]
    unknown.street.answers = [rows(*(number for _, number in opened))] * 2
    for order_id, _ in opened:
        await unknown.cancel(order_id)
    await unknown.settle()
    assert unknown.street.asked == []
    assert unknown.ended() == {(order_id, "failed"): 1 for order_id, _ in opened}
    why = "확인을 여는 조건이 아직 서지 않았거나 추적이나 목록을 읽지 못했다"
    assert {e.error_message for e in unknown.ends} == {f"{UNSURE}: {why}"}
    for order_id, _ in opened:
        assert await unknown.status(order_id) == "open"
        assert unknown.reserved(order_id) == 1000.0


async def test_an_adapter_without_proofs_still_follows_an_order_that_ended(
    unknown: Confirms,
) -> None:
    order_id, _ = await unknown.open()
    await unknown.cancel(order_id)
    await unknown.tracker.mark_terminal(order_id, "cancelled")
    await unknown.settle()
    assert unknown.street.asked == []
    assert unknown.ended() == {(order_id, "cancelled"): 1}


FOUR = frozenset(
    {
        HistoryProof.LOCAL_DATE,
        HistoryProof.NUMBER_ONCE,
        HistoryProof.CANCEL_DONE,
        HistoryProof.FILLS_FINAL,
    }
)
SUBSETS: list[Any] = [
    None,
    *(
        frozenset(some)
        for size in range(len(FOUR) + 1)
        for some in itertools.combinations(FOUR, size)
    ),
]


@pytest.mark.parametrize("paper", [False, True], ids=["live", "paper"])
async def test_only_a_live_adapter_with_every_proof_is_asked(
    unknown: Confirms, paper: bool
) -> None:
    """근거가 하나라도 없거나 목록을 쓰지 않거나 모의투자면 묻지 않는다."""
    unknown.street.is_paper = paper
    for proofs in SUBSETS:
        unknown.street.history_proofs = proofs
        order_id, number = await unknown.open()
        unknown.street.asked.clear()
        unknown.street.answers = [rows(number)]
        await unknown.cancel(order_id)
        await unknown.settle()
        whole = proofs == FOUR and not paper
        assert len(unknown.street.asked) == whole, proofs
        kind = "cancelled" if whole else "failed"
        assert unknown.ended()[(order_id, kind)] == 1


LATE_FILLS = {"일부": (0.0, 4.0), "전량": (8.0, LOT)}
"끝낼 때 보인 체결과 뒤에 보인 마지막 값."


@pytest.mark.parametrize("name", LATE_FILLS)
@pytest.mark.parametrize("proved", [False, True], ids=["closed", "opened"])
async def test_a_fill_seen_after_the_cancel_is_still_recorded(
    unknown: Confirms, name: str, proved: bool
) -> None:
    """끝난 행의 체결의 칸만 늦다. 근거가 없으면 취소로 끝내지 않는다.

    근거가 섰다고 하고 열면 취소로 끝나고 예약이 풀린다. 뒤의 폴이 체결을 반영해
    자금과 포지션은 맞지만 주문의 상태는 취소로 남는다. 그래서 여는 조건이다.
    """
    shown, final = LATE_FILLS[name]
    desk, street = unknown, unknown.street
    street.history_proofs = FOUR if proved else FOUR - {HistoryProof.FILLS_FINAL}
    order_id, number = await desk.open()
    if shown:
        await desk.stack.fill(number, shown, 100.0)
        await desk.stack.publisher.catch_up_once()
    before = desk.reserved(order_id)
    street.answers = [rows(number, filled_quantity=shown)] * 2
    await desk.cancel(order_id)
    await desk.settle()
    ended = await desk.status(order_id)
    assert (ended == "cancelled") is proved
    assert desk.reserved(order_id) == (0.0 if proved else before)

    async def history(**_: Any) -> list[dict[str, Any]]:
        [row] = rows(number, filled_quantity=final)(street) or []
        cells = {"price": 100.0, "status": "filled", "exchange": "KRX"}
        return [{**row, **cells}]

    street.get_order_history = history
    poller = FillReconcileScheduler(
        broker=street,
        order_tracker=desk.tracker,
        fill_applier=desk.stack.applier,
        account_id=ACCOUNT,
    )
    await poller.catch_up_once()
    await desk.stack.publisher.catch_up_once()
    record = await desk.tracker.get(order_id)
    assert record is not None and record.recorded_filled_qty == final
    open_ended = "filled" if final == LOT else "partially_filled"
    assert record.status == ("cancelled" if proved else open_ended)
    [held] = await desk.stack.positions.get_positions(BOT)
    assert held.quantity == final
    assert desk.stack.problems() == []
