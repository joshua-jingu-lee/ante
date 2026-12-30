"""확인을 취소의 응답이 준 번호로 맺는다 (#3965, 스펙 api-gateway 「취소의 확인」).

버스, 추적기, 자금, 게이트웨이와 그 확인이 실제이고 증권사와 시계만 가짜다.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    CircuitOpenError,
)
from ante.eventbus.events import (
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from ante.gateway.cancel_confirm import CancelConfirm
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import ACCOUNT, BOT, SYMBOL
from tests.unit._confirm_rig import (
    LOT,
    UNSURE,
    Confirms,
    confirm_tasks,
    confirms,
    nothing,
    rows,
)

CANCELLED, FAILED = "cancelled", "failed"
UNSUPPORTED = "modify_partial_or_terminal_unsupported"


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Confirms]:
    async with confirms(tmp_path / "numbers.db") as made:
        yield made


def refusal() -> APIError:
    return APIError("이미 취소된 주문", error_code="40330000")


NUMBER, BLANK, ZEROS, SAME, REFUSED = "번호", "빈 글", "0뿐", "원주문과 같음", "거부"
UNCLEAR: dict[str, Exception] = {
    "일시 거부": APIError("초과", error_code="EGW00201", retryable=True),
    "코드 없는 거부": APIError("지난 날의 주문"),
    "접수 미상": APIError("모름", error_code=ORDER_OUTCOME_UNKNOWN),
    "시간 초과": TimeoutError(),
    "차단기": CircuitOpenError("열림"),
}
KINDS = (NUMBER, BLANK, ZEROS, SAME, REFUSED, *UNCLEAR)
GIVES_NUMBER = {NUMBER, SAME}


def reply(kind: str, turn: int, number: str) -> str | Exception:
    fixed: dict[str, str | Exception] = {
        NUMBER: f"90{turn}",
        BLANK: "",
        ZEROS: "000",
        SAME: number.lstrip("0"),
        REFUSED: refusal(),
    }
    return UNCLEAR[kind] if kind in UNCLEAR else fixed[kind]


@pytest.mark.parametrize("apart", [False, True], ids=["together", "apart"])
async def test_every_pair_of_replies_ends_each_request_once(
    desk: Confirms, apart: bool
) -> None:
    """두 취소의 응답의 꼴과 목록의 근거의 곱. ``apart`` 면 앞의 확인이 끝난 뒤 낸다.

    맡기는 것은 「보냈으나 모른다」의 응답과, 번호를 받은 취소가 있는 주문의 분명한
    거부다. 취소로 끝나는 것은 근거에 받은 번호가 있을 때뿐이다.
    """
    evidence = ("900", "0901", "777", None)
    for first, second, by in itertools.product(KINDS, KINDS, evidence):
        order_id, number = await desk.open()
        desk.ends.clear()
        desk.street.replies = [reply(first, 0, number), reply(second, 1, number)]
        shown = frozenset() if by is None else frozenset({by.lstrip("0")})
        listed = rows(number, cancelled_by=shown)
        desk.street.answers = [nothing, nothing] if apart else [listed] * 2
        given: set[str] = set()
        numbered, held, expected = False, 0, []
        for turn, kind in enumerate((first, second)):
            before = len(desk.ends)
            await desk.cancel(order_id)
            numbered |= kind in GIVES_NUMBER
            given |= {f"90{turn}"} if kind == NUMBER else set()
            handed = kind in (NUMBER, BLANK, ZEROS, SAME) or (
                kind == REFUSED and numbered
            )
            cell = (first, second, by, turn)
            assert len(desk.ends) - before == (not handed), cell
            held += handed
            expected += [] if handed else [FAILED]
            if apart and turn == 0:
                await desk.settle()
                expected += [FAILED] * held
                held = 0
                desk.street.answers = [listed] * 2
        await desk.settle()
        done = bool(held) and bool(given & shown)
        expected += [CANCELLED if done else FAILED] * held
        kinds = [kind for (_, kind), n in desk.ended().items() for _ in range(n)]
        assert sorted(kinds) == sorted(expected), cell
        assert await desk.status(order_id) == (CANCELLED if done else "open"), cell
        assert desk.reserved(order_id) == (0.0 if done else 1000.0), cell
    assert confirm_tasks() == []


async def test_a_refusal_is_told_as_unconfirmed_and_leaves_no_error(
    desk: Confirms, caplog: pytest.LogCaptureFixture
) -> None:
    order_id, _ = await desk.open()
    desk.street.replies = ["900", refusal()]
    await desk.cancel(order_id)
    await desk.cancel(order_id)
    await desk.settle()
    assert desk.ended() == {(order_id, FAILED): 2}
    assert all(e.error_message.startswith(UNSURE) for e in desk.ends)
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


async def test_a_number_belongs_to_its_own_order(desk: Confirms) -> None:
    first, second = await desk.open(), await desk.open()
    desk.street.replies = ["900", refusal(), "901"]
    await desk.cancel(first[0])
    await desk.cancel(second[0])
    assert desk.ended() == {(second[0], FAILED): 1}
    await desk.cancel(second[0])
    desk.street.answers = [rows(first[1], second[1], cancelled_by={"900"})] * 2
    await desk.settle()
    assert desk.ended() == {(first[0], CANCELLED): 1, (second[0], FAILED): 2}


async def test_the_numbers_are_gone_after_a_restart(desk: Confirms) -> None:
    """번호는 메모리에만 있다. 다시 띄운 뒤의 거부는 맡기지 않고 실패다."""
    order_id, _ = await desk.open()
    await desk.cancel(order_id)
    await desk.settle()
    again = CancelConfirm(desk.tracker, desk.gateway._get_broker)
    again._sleep = desk.naps.sleep
    desk.gateway._confirm = again
    desk.street.replies = [refusal()]
    await desk.cancel(order_id)
    assert desk.ended() == {(order_id, FAILED): 2}
    assert desk.task is None
    assert await desk.status(order_id) == "open"


@pytest.mark.parametrize("why", ["unknown_number", "closed"])
async def test_a_refusal_that_cannot_be_handed_over_fails(
    desk: Confirms, why: str
) -> None:
    order_id, _ = await desk.open()
    await desk.cancel(order_id)
    await desk.settle()
    if why == "closed":
        await desk.gateway.close()
    else:

        async def silent(_: float) -> Any:
            raise OSError("network")

        desk.street.ask_living_orders = silent
        await desk.tracker.begin_modify(order_id)
        desk.tracker.end_modify(order_id)
    desk.street.replies = [refusal()]
    await desk.cancel(order_id)
    assert desk.ended() == {(order_id, FAILED): 2}
    assert not desk.gateway._confirm.holds(order_id)


# ── 확인을 기다리는 동안의 정정 ──


class Modifies:
    """정정을 내고 그 끝과 증권사에 닿은 수를 본다."""

    def __init__(self, desk: Confirms) -> None:
        self.desk = desk
        self.sent: list[str] = []
        self.ends: list[Any] = []
        desk.street.modify_order = self._modify
        for kind in (OrderModifyExecutedEvent, OrderModifyRejectedEvent):
            desk.stack.bus.subscribe(kind, self.ends.append)

    async def _modify(self, order_id: str, **_: Any) -> str:
        self.sent.append(order_id)
        return "0000000500"

    async def ask(self, order_id: str) -> None:
        event = OrderModifyEvent(
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            order_id=order_id,
            symbol=SYMBOL,
            side="sell",
            quantity=LOT,
            price=110.0,
        )
        object.__setattr__(event, "_approved", True)
        await self.desk.gateway._on_order_modify(event)

    @property
    def reasons(self) -> list[str]:
        return [
            e.reason if isinstance(e, OrderModifyRejectedEvent) else ""
            for e in self.ends
        ]


async def test_an_order_waiting_for_the_confirm_is_not_modified(
    desk: Confirms,
) -> None:
    """맡고 있는 동안만이다. 확인하지 못함으로 끝난 뒤의 정정은 받는다."""
    modifies = Modifies(desk)
    waiting, other = await desk.open("sell"), await desk.open("sell")
    await desk.cancel(waiting[0])
    begun: list[str] = []
    begin = desk.tracker.begin_modify

    async def counted(order_id: str) -> Any:
        begun.append(order_id)
        return await begin(order_id)

    desk.tracker.begin_modify = counted  # type: ignore[method-assign]
    await modifies.ask(waiting[0])
    assert (modifies.reasons, modifies.sent, begun) == ([UNSUPPORTED], [], [])
    await modifies.ask(other[0])
    assert modifies.sent == [other[1]]
    await desk.settle()
    assert desk.ended() == {(waiting[0], FAILED): 1}
    await modifies.ask(waiting[0])
    assert modifies.reasons == [UNSUPPORTED, "", ""]
    assert modifies.sent == [other[1], waiting[1]]


async def test_a_cancel_handed_over_while_the_modify_waits_stops_it(
    desk: Confirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    """적은 뒤 보내기 앞에 취소가 맡겨지면 보내지 않고, 번호를 아는 채로 둔다."""
    modifies = Modifies(desk)
    order_id, number = await desk.open("sell")
    held, reached = asyncio.Event(), asyncio.Event()

    async def slow(*_: Any, **__: Any) -> None:
        reached.set()
        await held.wait()

    monkeypatch.setattr(desk.gateway, "_account_status_block", slow)
    going = asyncio.create_task(modifies.ask(order_id))
    try:
        await until(reached.is_set)
        await desk.cancel(order_id)
        assert desk.gateway._confirm.holds(order_id)
    finally:
        held.set()
        await asyncio.wait_for(going, 10.0)
    assert (modifies.reasons, modifies.sent) == ([UNSUPPORTED], [])
    record = await desk.tracker.get(order_id)
    assert record is not None and not record.number_unknown
    desk.street.answers = [rows(number, side="sell")]
    await desk.settle()
    assert desk.ended() == {(order_id, CANCELLED): 1}
