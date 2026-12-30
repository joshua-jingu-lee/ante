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
from ante.broker.registry import BROKER_REGISTRY
from ante.core import clock
from ante.eventbus.events import (
    OrderModifyEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from ante.gateway.cancel_confirm import CancelConfirm
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit._budget_overlap_rig import ACCOUNT, BOT, SYMBOL
from tests.unit._confirm_rig import (
    LOT,
    NOW,
    UNSURE,
    Confirms,
    confirm_tasks,
    confirms,
    nothing,
    rows,
)
from tests.unit.kis_overseas_orders import Orders, pages_of
from tests.unit.kis_overseas_wire import Reply

CANCELLED, FAILED = "cancelled", "failed"
UNSUPPORTED = "modify_partial_or_terminal_unsupported"


@pytest.fixture
async def desk(tmp_path: Path) -> AsyncIterator[Confirms]:
    async with confirms(tmp_path / "numbers.db") as made:
        yield made


def said(code: Any, status: int = 200, **cells: Any) -> Reply:
    """결과 코드가 거부인 응답."""
    body = {"rt_cd": "1", "msg_cd": code, "msg1": "사유", **cells}
    return Reply.of(body, status=status)


REFUSALS = {
    "등록되지 않은 코드": said("40330000"),
    "등록되지 않은 다른 코드": said("APBK9999"),
    "등록된 코드": said("APBK0919"),
    "코드가 빈 글": said(""),
    "400과 코드": said("40330000", 400),
}
FAILURES = {
    "한도": said("EGW00201"),
    "429": Reply(status=429, chunks=(b"{}",)),
    "일시의 코드": said("APBK0600"),
    "토큰의 한도": said("EGW00133"),
    "토큰의 만료": said("EGW00123"),
    "직전 거래를 확인하라는 코드": said("EGW00301"),
    "5xx와 코드": said("40330000", 500),
    "5xx": Reply(status=503, chunks=(b"",)),
    "3xx": said("40330000", 302),
    "408": said("40330000", 408),
    "코드가 없는 400": Reply(status=400, chunks=(b"{}",)),
    "결과 코드가 없음": Reply.of({"msg_cd": "40330000"}),
    "주문번호가 실림": said("40330000", output={"ODNO": "0000000009"}),
    "읽지 못한 200": Reply(chunks=(b"<html>",)),
    "객체가 아닌 200": Reply.of([1]),
    "시간 초과": Reply(error=TimeoutError()),
    "연결 오류": Reply(error=OSError("끊김")),
}
"응답의 꼴. 위는 증권사의 분명한 거부이고 아래는 거부로 읽지 않는 실패다."


async def raised(reply: Reply) -> Exception:
    """실제 해외 어댑터의 요청이 그 응답에서 올린 오류."""
    orders = Orders(pages_of([]))
    orders.failure = reply
    with clock.use_clock(ManualClock(NOW)):
        with pytest.raises(Exception) as caught:  # noqa: B017, PT011
            await orders.adapter.cancel_ends("20261228")
    return caught.value


@pytest.fixture(scope="module")
def refused() -> Exception:
    return asyncio.run(raised(REFUSALS["등록되지 않은 코드"]))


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


def reply(kind: str, turn: int, number: str, refused: Exception) -> str | Exception:
    fixed: dict[str, str | Exception] = {
        NUMBER: f"90{turn}",
        BLANK: "",
        ZEROS: "000",
        SAME: number.lstrip("0"),
        REFUSED: refused,
    }
    return UNCLEAR[kind] if kind in UNCLEAR else fixed[kind]


@pytest.mark.parametrize("apart", [False, True], ids=["together", "apart"])
async def test_every_pair_of_replies_ends_each_request_once(
    desk: Confirms, refused: Exception, apart: bool
) -> None:
    """두 취소의 응답의 꼴과 목록의 근거의 곱. ``apart`` 면 앞의 확인이 끝난 뒤 낸다.

    맡기는 것은 「보냈으나 모른다」의 응답과, 번호를 받은 취소가 있는 주문의 분명한
    거부다. 취소로 끝나는 것은 근거에 받은 번호가 있을 때뿐이다.
    """
    evidence = ("900", "0901", "777", None)
    for first, second, by in itertools.product(KINDS, KINDS, evidence):
        order_id, number = await desk.open()
        desk.ends.clear()
        desk.street.replies = [
            reply(first, 0, number, refused),
            reply(second, 1, number, refused),
        ]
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


async def test_only_a_clear_refusal_is_handed_over(desk: Confirms) -> None:
    """응답의 꼴마다 실제 어댑터가 올린 오류다. 앞의 취소가 번호를 받았고 그 확인은
    끝났다.

    거부로 읽지 않는 실패는 맡기지 않는다: 곧바로 실패로 끝나고, 「보냄」으로 셀
    것과 새 물음이 남지 않는다. 번호를 받지 못한 주문이면 거부도 그렇다.
    """
    for name, given in {**REFUSALS, **FAILURES}.items():
        for numbered, listed in itertools.product((True, False), repeat=2):
            order_id, number = await desk.open()
            desk.street.answers = []
            desk.street.replies = ["900" if numbered else ""]
            await desk.cancel(order_id)
            await desk.settle()
            desk.ends.clear()
            asked = len(desk.street.asked)
            error = await raised(given)
            assert desk.gateway._confirm.holds(order_id) is False
            desk.street.replies = [error]
            by = {"900"} if listed else set()
            desk.street.answers = [rows(number, cancelled_by=by)] * 2
            await desk.cancel(order_id)
            handed = name in REFUSALS and numbered
            cell = (name, numbered, listed)
            assert desk.gateway._confirm.holds(order_id) is handed, cell
            assert len(desk.ends) == (not handed), cell
            await desk.settle()
            kind = CANCELLED if handed and listed else FAILED
            assert desk.ended() == {(order_id, kind): 1}, cell
            assert (len(desk.street.asked) > asked) is handed, cell
            assert await desk.status(order_id) == (
                CANCELLED if kind == CANCELLED else "open"
            ), cell


async def test_only_the_adapter_that_uses_the_proofs_reads_a_refusal() -> None:
    """목록을 쓰지 않는 타입은 어느 오류도 거부라 하지 않아 이 갈래에 닿지 않는다."""
    errors = {n: await raised(r) for n, r in {**REFUSALS, **FAILURES}.items()}
    for kind in BROKER_REGISTRY.values():
        adapter = object.__new__(kind)
        told = {name for name, e in errors.items() if adapter.refuses_cancel(e)}
        uses = kind.history_proofs is not None
        assert told == (set(REFUSALS) if uses else set())


async def test_a_refusal_is_told_as_unconfirmed_and_leaves_no_error(
    desk: Confirms, refused: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    order_id, _ = await desk.open()
    desk.street.replies = ["900", refused]
    await desk.cancel(order_id)
    await desk.cancel(order_id)
    await desk.settle()
    assert desk.ended() == {(order_id, FAILED): 2}
    assert all(e.error_message.startswith(UNSURE) for e in desk.ends)
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


async def test_a_number_belongs_to_its_own_order(
    desk: Confirms, refused: Exception
) -> None:
    first, second = await desk.open(), await desk.open()
    desk.street.replies = ["900", refused, "901"]
    await desk.cancel(first[0])
    await desk.cancel(second[0])
    assert desk.ended() == {(second[0], FAILED): 1}
    await desk.cancel(second[0])
    desk.street.answers = [rows(first[1], second[1], cancelled_by={"900"})] * 2
    await desk.settle()
    assert desk.ended() == {(first[0], CANCELLED): 1, (second[0], FAILED): 2}


async def test_the_numbers_are_gone_after_a_restart(
    desk: Confirms, refused: Exception
) -> None:
    """번호는 메모리에만 있다. 다시 띄운 뒤의 거부는 맡기지 않고 실패다."""
    order_id, _ = await desk.open()
    await desk.cancel(order_id)
    await desk.settle()
    again = CancelConfirm(desk.tracker, desk.gateway._get_broker)
    again._sleep = desk.naps.sleep
    desk.gateway._confirm = again
    desk.street.replies = [refused]
    await desk.cancel(order_id)
    assert desk.ended() == {(order_id, FAILED): 2}
    assert desk.task is None
    assert await desk.status(order_id) == "open"


@pytest.mark.parametrize("why", ["unknown_number", "closed"])
async def test_a_refusal_that_cannot_be_handed_over_fails(
    desk: Confirms, refused: Exception, why: str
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
    desk.street.replies = [refused]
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
