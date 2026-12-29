"""정정의 답을 모르거나 번호를 찾지 못한 주문 (#3946, 스펙 18 6.5절과 api-gateway).

모르면 증권사에 묻고, 그래도 모르면 취소됨으로 적지 않는다. 정정은 다시 보내지 않는다.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest

from ante.broker.models import LivingAnswer, LivingOrder
from ante.eventbus.events import (
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    OrderModifyExecutedEvent,
    OrderModifyRejectedEvent,
)
from tests.unit._async_test_utils import until
from tests.unit._leftover_rig import retries, rounds
from tests.unit._revised_rig import (
    PRICE,
    Applied,
    Raw,
    Revised,
    fresh,
    lost,
    now,
    revised,
)
from tests.unit._stop_limit_rig import COST, NO, Hands, hands, ok, within
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

UNKNOWN = "modify_outcome_unknown"
NOT_FOUND = "정정한 주문의 번호를 모름 — 직접 확인 필요"
STILL = "멈춘 봇의 주문을 다시 취소하는 중 — 직접 확인 필요"
FAILED = "주문 취소 실패"
DAY = 24 * 60 * 60.0
type Answers = Callable[[], list[Any]]

REFUSED: dict[str, Answers] = {
    "coded": lambda: [NO],
    "bare-400": lambda: [_status(400, "")] * 4,
    "bare-429": lambda: [_status(429, "")] * 4,
}
"신규 주문의 판정으로 접수 여부를 아는 거부."
LOST: dict[str, Callable[[], Any]] = {
    "timeout": lost,
    "cut": lambda: ConnectionResetError(),
    "bare-500": _status(500, ""),
    "garbled": _status(200, "<html>"),
    "no-number": ok(),
    "no-result-code": _status(200, json.dumps({"output": {"ODNO": "7"}})),
}
"신규 주문의 판정으로 접수 여부를 모르는 답."


def _number(at: Revised) -> str:
    return next(reversed(at.exchange.orders))


async def _lose(at: Revised, *, applied: bool, answer: Any = lost) -> str:
    """매수 하나를 내고 정정의 답을 잃는다. 증권사에 살아 있는 번호를 준다."""
    await at.submit()
    at.exchange.revisions = [Applied(answer) if applied else answer]
    await at.modify()
    assert (await at.record()).number_unknown
    return _number(at)


# ── 정정의 끝 ──


async def test_a_clear_refusal_leaves_the_order_as_it_was(
    tmp_path: Path, hands: Hands
) -> None:
    """코드가 없는 거부도 같다. 뒤의 취소는 고치기 전처럼 취소로 끝난다."""
    for paper in (False, True):
        for name, answers in REFUSED.items():
            async with fresh(tmp_path / f"{name}-{paper}.db", hands) as at:
                at.desk.broker.is_paper = paper
                first = await at.submit()
                at.exchange.revisions = answers()
                await at.modify()
                at.exchange.revisions = []
                [end] = at.of(OrderModifyRejectedEvent)
                assert end.reason != UNKNOWN, name
                assert await at.numbers() == [], name
                await at.cancel()
                assert at.exchange.cancelled_numbers == [first], name
                assert (await at.record()).status == "cancelled", name
                assert at.exchange.asked == 0, name


async def test_an_unknown_answer_is_not_sent_again(
    tmp_path: Path, hands: Hands
) -> None:
    for applied in (True, False):
        for name, answer in LOST.items():
            async with fresh(tmp_path / f"{name}-{applied}.db", hands) as at:
                living = await _lose(at, applied=applied, answer=answer)
                assert len(at.exchange.revise_bodies) == 1, name
                [end] = at.of(OrderModifyRejectedEvent)
                assert (end.reason, at.of(OrderModifyExecutedEvent)) == (UNKNOWN, [])
                assert at.desk.broker.circuit_breaker.failure_count <= 1, name
                assert (await at.record()).status == "open", name
                assert at.desk.reserved() == {at.order_id: COST}, name
                # 물어서 찾은 번호로 취소되고, 전략에 정정의 통보가 다시 가지 않는다
                await at.cancel()
                assert at.exchange.cancelled_numbers == [living], (name, applied)
                assert (await at.record()).status == "cancelled", (name, applied)
                assert at.of(OrderCancelFailedEvent) == []
                assert at.exchange.asked == 1
                assert at.of(OrderModifyExecutedEvent) == []


async def test_a_modify_cut_while_it_is_sent_is_unknown(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    at.exchange.gate.clear()
    at.desk.script.modifies = [(at.order_id, PRICE)]
    at.desk.script.step.set()
    await until(lambda: at.exchange.waiting == 1, "정정의 호출")
    cleanup = asyncio.ensure_future(at.desk.stop())
    await until(lambda: at.of(OrderModifyRejectedEvent) != [], "정정의 끝")
    assert at.of(OrderModifyRejectedEvent)[0].reason == "modify_interrupted"
    at.exchange.gate.set()
    done = await within(cleanup)
    assert done.cancelled == 1
    assert (await at.record()).status == "cancelled"
    assert len(at.exchange.revise_bodies) == 1


async def test_a_modify_that_never_left_keeps_the_number(hands: Hands) -> None:
    """증권사의 호출 앞에서 끝난 정정은 모름을 남기지 않는다."""
    at = await revised(hands)
    first = await at.submit()
    gateway: Any = at.desk.gateway

    async def broken(_: str) -> Any:
        raise ConnectionError("어댑터의 가짜 실패")

    real, gateway._get_broker = gateway._get_broker, broken
    await at.modify()
    gateway._get_broker = real
    [end] = at.of(OrderModifyRejectedEvent)
    assert end.reason == "어댑터의 가짜 실패"

    async def wordless(_: str) -> Any:
        raise TimeoutError

    # 글이 없는 예외도 거부다
    gateway._get_broker = wordless
    await at.modify()
    gateway._get_broker = real
    assert at.of(OrderModifyRejectedEvent)[1].reason == "TimeoutError"
    assert at.of(OrderModifyExecutedEvent) == []
    assert await at.numbers() == []
    assert not at.desk.tracker.current(await at.record()).number_unknown

    async def cut(*_: Any, **__: Any) -> Any:
        raise asyncio.CancelledError

    gateway._account_status_block = cut
    event = at.desk.script
    event.modifies = [(at.order_id, PRICE)]
    event.step.set()
    await until(lambda: len(at.of(OrderModifyRejectedEvent)) == 3, "정정의 끝")
    await until(lambda: at.desk.gateway._modifies == {}, "정정의 닫기")
    assert await at.numbers() == []
    assert at.exchange.revise_bodies == []
    assert first == _number(at)


async def test_nothing_leaves_when_the_record_cannot_be_saved(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    db = at.desk.db
    await db.execute(
        "CREATE TRIGGER stop BEFORE INSERT ON order_broker_numbers"
        " BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    await at.modify()
    [end] = at.of(OrderModifyRejectedEvent)
    assert "full" in end.reason
    assert at.exchange.revise_bodies == []
    await at.cancel()
    assert at.exchange.cancelled_numbers == [first]
    assert (await at.record()).status == "cancelled"


async def test_a_number_that_cannot_be_saved_is_asked_for(hands: Hands) -> None:
    """증권사가 받은 정정은 번호를 적지 못해도 성공으로 끝난다."""
    at = await revised(hands)
    await at.submit()
    await at.desk.db.execute(
        "CREATE TRIGGER stop BEFORE UPDATE ON order_broker_numbers"
        " BEGIN SELECT RAISE(ABORT, 'full'); END"
    )
    await at.modify()
    assert len(at.of(OrderModifyExecutedEvent)) == 1
    assert (await at.record()).number_unknown
    await at.desk.db.execute("DROP TRIGGER stop")
    await at.cancel()
    assert at.exchange.cancelled_numbers == [_number(at)]
    assert (await at.record()).status == "cancelled"


async def test_a_number_of_another_order_is_not_taken(hands: Hands) -> None:
    at = await revised(hands)
    first = await at.submit()
    mine = at.order_id
    other = await at.submit()
    at.order_id = mine
    at.exchange.revisions = [ok(ODNO=other)]
    await at.modify()
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (True, first)


async def test_a_number_used_on_the_day_of_the_order_is_not_taken_later(
    hands: Hands,
) -> None:
    """날이 바뀐 뒤에 온 정정의 답이 제출한 날의 다른 주문의 번호다."""
    at = await revised(hands)
    first = await at.submit()
    mine = at.order_id
    other = await at.submit()
    at.order_id = mine
    tracker = at.desk.tracker
    assert await tracker.begin_modify(mine) == first
    hands.clock.advance(DAY)
    assert not await tracker.finish_modify(mine, other)
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (True, first)


async def test_an_unknown_order_is_not_revised_again_until_found(
    hands: Hands,
) -> None:
    at = await revised(hands)
    living = await _lose(at, applied=True)
    at.exchange.asks = [_status(500, "")]
    await at.modify(PRICE - 10)
    assert [e.reason for e in at.of(OrderModifyRejectedEvent)] == [UNKNOWN] * 2
    assert len(at.exchange.revise_bodies) == 1
    hands.clock.advance(61.0)
    await at.modify(PRICE - 20)
    # 찾은 번호의 조직번호를 모르므로 정정은 막히고 번호는 안다
    assert at.of(OrderModifyRejectedEvent)[-1].reason == "modify_orgno_unavailable"
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, living)


# ── 조회의 답 ──


async def test_a_poll_finds_the_new_number_at_once(hands: Hands) -> None:
    at = await revised(hands)
    living = await _lose(at, applied=True)
    await at.poll()
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, living)
    await at.poll()
    assert at.exchange.asked == 1
    assert NOT_FOUND not in at.desk.titles()


async def test_an_old_number_is_believed_after_two_polls(hands: Hands) -> None:
    at = await revised(hands)
    first = await _lose(at, applied=False)
    await at.poll()
    assert (await at.record()).number_unknown
    # 그 사이에 뒤늦게 들어간 정정이 보이면 새 번호다
    late = at.exchange.revise(first)
    await at.poll()
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, late)

    again = await at.submit()
    at.exchange.revisions = [lost]
    await at.modify()
    await at.poll()
    await at.poll()
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, again)
    assert NOT_FOUND not in at.desk.titles()


async def test_a_cancel_does_not_settle_an_old_number(hands: Hands) -> None:
    """취소의 앞의 물음은 폴로 세지 않는다. 두 번 물어도 모름은 남는다."""
    at = await revised(hands)
    first = await _lose(at, applied=False)
    at.exchange.cancels = [NO, NO]
    await at.poll()
    hands.clock.advance(11.0)
    for _ in range(2):
        await at.cancel()
        hands.clock.advance(11.0)
    assert at.exchange.asked == 3
    assert at.exchange.cancelled_numbers == [first, first]
    assert (await at.record()).number_unknown


class _UnlistedError(Exception):
    """이 저장소가 이름으로 모르는 예외."""


SILENT: dict[str, Callable[[], Any]] = {
    "disconnected": lambda: aiohttp.ServerDisconnectedError(),
    "payload": lambda: aiohttp.ClientPayloadError("x"),
    "unlisted": lambda: _UnlistedError("x"),
    "5xx": _status(500, ""),
    "timeout": lost,
    "no-rows": _status(200, json.dumps({"rt_cd": "0", "output": []})),
    "no-quantity": _status(
        200, json.dumps({"rt_cd": "0", "output": [{"odno": "9", "orgn_odno": ""}]})
    ),
    "unfinished": _status(200, json.dumps({"rt_cd": "0"})),
}


async def test_an_unanswered_question_never_ends_the_order(
    tmp_path: Path, hands: Hands
) -> None:
    """찾지 못하면 마지막으로 아는 번호로 보내고, 성공의 답도 취소로 적지 않는다."""
    for name, answer in SILENT.items():
        async with fresh(tmp_path / f"{name}.db", hands) as at:
            await _lose(at, applied=True)
            first = next(iter(at.exchange.orders))
            at.exchange.stale_cancels = True
            at.exchange.asks = [answer] * 9
            failures = at.desk.broker.circuit_breaker.failure_count
            await at.cancel()
            assert at.exchange.cancelled_numbers == [first], name
            assert (await at.record()).status == "open", name
            assert at.desk.reserved() == {at.order_id: COST}, name
            [failed] = at.of(OrderCancelFailedEvent)
            assert "살아 있는 번호를 모르는" in failed.error_message, name
            assert at.desk.broker.circuit_breaker.failure_count <= failures, name
            for _ in range(3):
                await at.poll()
            assert at.desk.titles().count(NOT_FOUND) == 1, name
            assert (await at.record()).number_unknown, name


async def test_two_living_numbers_are_unknown(hands: Hands) -> None:
    """앱에서 일부만 정정해 둘이 함께 산다. 취소됨으로 적지 않는다."""
    at = await revised(hands)
    await at.submit()
    at.exchange.revisions = [lost]
    await at.modify()
    first = next(iter(at.exchange.orders))
    at.exchange.revise(first, part=4.0)
    await at.cancel()
    assert at.exchange.cancelled_numbers == [first]
    assert (await at.record()).status == "open"
    assert any(o.open for o in at.exchange.orders.values())


async def test_an_open_breaker_is_not_asked(hands: Hands) -> None:
    at = await revised(hands)
    await _lose(at, applied=True)
    breaker = at.desk.broker.circuit_breaker
    for _ in range(5):
        breaker.record_failure()
    since = at.desk.tracker.unknown_since(at.order_id)
    answer = await at.desk.broker.ask_living_orders(since)
    assert (answer.orders, at.exchange.asked) == (None, 0)


async def test_an_answer_is_shared_and_kept_for_its_time(hands: Hands) -> None:
    at = await revised(hands)
    await _lose(at, applied=True)
    broker, exchange = at.desk.broker, at.exchange
    since = at.desk.tracker.unknown_since(at.order_id)
    exchange.gate.clear()
    waiters = [asyncio.ensure_future(broker.ask_living_orders(since)) for _ in "abc"]
    await until(lambda: exchange.waiting == 1, "조회")
    # 정정보다 앞서 묻기 시작한 답은 쓰지 않는다
    hands.clock.advance(1.0)
    newer = asyncio.ensure_future(broker.ask_living_orders(since + 1.0))
    await until(lambda: exchange.waiting == 2, "새 조회")
    exchange.gate.set()
    answers = [await within(w) for w in waiters]
    assert len({id(a) for a in answers}) == 1
    assert (await within(newer)).asked_at > answers[0].asked_at
    assert exchange.asked == 2
    hands.clock.advance(9.0)
    await broker.ask_living_orders(since)
    assert exchange.asked == 2
    hands.clock.advance(2.0)
    exchange.asks = [_status(500, "")]
    await broker.ask_living_orders(since)
    hands.clock.advance(59.0)
    await broker.ask_living_orders(since)
    assert exchange.asked == 3
    await broker.ask_living_orders(since, fresh=True)
    assert exchange.asked == 4


async def test_a_question_past_its_deadline_is_not_waited_for_again(
    hands: Hands, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("ante.broker.base.LIVING_DEADLINE_SECONDS", 0.01)
    at = await revised(hands)
    await _lose(at, applied=True)
    since = at.desk.tracker.unknown_since(at.order_id)
    at.exchange.gate.clear()
    first = await within(at.desk.broker.ask_living_orders(since))
    hands.clock.advance(1.0)
    second = await within(at.desk.broker.ask_living_orders(since))
    assert (first.orders, second.orders, at.exchange.asked) == (None, None, 1)
    at.exchange.gate.set()


# ── 겹치는 때 ──


async def test_a_cancel_before_the_modify_leaves_is_a_cancel(hands: Hands) -> None:
    """적기만 하고 아직 넘기지 않은 정정은 취소를 모름으로 만들지 않는다."""
    at = await revised(hands)
    first = await at.submit()
    gateway: Any = at.desk.gateway
    held, seen = asyncio.Event(), asyncio.Event()
    real = gateway._account_status_block

    async def slow(*args: Any, **kwargs: Any) -> Any:
        seen.set()
        await held.wait()
        return await real(*args, **kwargs)

    gateway._account_status_block = slow
    at.desk.script.modifies = [(at.order_id, PRICE)]
    at.desk.script.step.set()
    try:
        await within(seen.wait())
        assert (await at.record()).number_unknown
        await within(gateway.cancel_order(at.order_id, account_id="acc"))
        assert at.exchange.cancelled_numbers == [first]
        assert at.exchange.asked == 0
    finally:
        held.set()
    await until(lambda: at.of(OrderModifyRejectedEvent) != [], "정정의 끝")
    assert await at.numbers() == []


async def test_a_cancel_while_the_modify_is_sent_is_never_wrong(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    at.exchange.gate.clear()
    at.desk.script.modifies = [(at.order_id, PRICE)]
    at.desk.script.step.set()
    await until(lambda: at.exchange.waiting == 1, "정정의 호출")
    at.exchange.stale_cancels = True
    cancel = asyncio.ensure_future(
        at.desk.gateway.cancel_order(at.order_id, account_id="acc")
    )
    await until(lambda: at.exchange.waiting == 2, "조회")
    at.exchange.gate.set()
    done = await asyncio.gather(within(cancel), return_exceptions=True)
    sent = at.exchange.cancelled_numbers[-1]
    # 답이 먼저 적혔으면 새 번호로 나가 성공하고, 아니면 모르는 채의 성공이라 실패다
    if done == [True]:
        assert sent == (await at.record()).broker_order_id == _number(at)
    else:
        assert "번호를 모르는" in str(done[0])


async def test_a_poll_that_attached_the_number_meets_the_answer(hands: Hands) -> None:
    """폴이 원주문번호로 먼저 붙인 번호를 정정의 답이 만난다."""
    at = await revised(hands)
    await at.submit()
    tracker = at.desk.tracker
    number = await tracker.begin_modify(at.order_id)
    assert number is not None
    living = at.exchange.revise(number)
    assert living is not None
    at.exchange.fill(4.0, odno=living)
    await at.poll()
    assert [r["broker_order_id"] for r in await at.numbers()] == [number, None, living]
    assert await tracker.finish_modify(at.order_id, living)
    tracker.end_modify(at.order_id)
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, living)
    assert record.recorded_filled_qty == at.filled == 4.0


async def test_the_answer_of_an_attached_number_settles_it(hands: Hands) -> None:
    """조회가 이미 붙은 번호를 살아 있다고 답하면 모름의 행만 지운다."""
    at = await revised(hands)
    living = await _lose(at, applied=True)
    at.exchange.fill(4.0, odno=living)
    at.exchange.asks = [_status(500, "")]
    await at.poll()
    assert (await at.record()).number_unknown
    await at.poll()
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (False, living)
    assert None not in [r["broker_order_id"] for r in await at.numbers()]


# ── 끝내 모르는 주문 ──


async def test_the_paper_account_cannot_find_the_number(
    tmp_path: Path, hands: Hands
) -> None:
    """모의투자의 대가: 취소됐어도 다음 날까지 열린 채이고 알림은 쏟아지지 않는다."""
    for applied in (False, True):
        async with fresh(tmp_path / f"{applied}.db", hands) as at:
            broker = at.desk.broker
            broker.is_paper = True
            broker.get_positions = AsyncMock(return_value=[])
            await _lose(at, applied=applied)
            again = retries(at.desk)
            cleanup = await at.desk.stop()
            assert (cleanup.cancelled, cleanup.order_failed) == (0, 1)
            await rounds(at.desk, hands, 31)
            assert at.exchange.asked == 0
            assert len(again) == 30
            assert at.desk.titles().count(STILL) == 1
            assert at.desk.titles().count(FAILED) == 1
            assert (await at.record()).status == "open"
            assert at.desk.reserved() == {at.order_id: COST}
            living = [o for o in at.exchange.orders.values() if o.open]
            assert len(living) == applied
            at.exchange.close()
            hands.clock.advance(DAY)
            await at.poll()
            assert (await at.record()).status == "expired"


async def test_an_order_left_unknown_keeps_the_budget_of_a_deleted_bot(
    hands: Hands,
) -> None:
    at = await revised(hands)
    await _lose(at, applied=True)
    at.exchange.stale_cancels = True
    at.exchange.asks = [_status(500, "")] * 9
    manager = at.desk.manager
    assert manager is not None
    with pytest.raises(Exception, match="bot-a"):
        await within(manager.delete_bot("bot-a"))
        raise AssertionError("bot-a가 지워졌다")
    assert at.desk.treasury.get_budget("bot-a") is not None
    assert (await at.record()).status == "open"


# ── 멈춘 봇의 남은 주문 (#3957) ──


async def test_the_next_round_cancels_the_living_number(hands: Hands) -> None:
    at = await revised(hands)
    await at.submit()
    await at.modify()
    living = _number(at)
    at.exchange.cancels = [NO] * 4
    cleanup = await at.desk.stop()
    assert cleanup.order_failed == 1
    at.exchange.sent.clear()
    at.exchange.cancels.clear()
    await rounds(at.desk, hands, 2)
    assert at.exchange.cancelled_numbers == [living]
    assert (await at.record()).status == "cancelled"
    assert at.exchange.asked == 0


async def test_a_round_asks_first_and_the_next_one_goes_on(hands: Hands) -> None:
    at = await revised(hands)
    living = await _lose(at, applied=True)
    first = next(iter(at.exchange.orders))
    at.exchange.stale_cancels = True
    at.exchange.asks = [_status(500, "")] * 2
    await at.desk.stop()
    at.exchange.sent.clear()
    seen: list[str] = []
    at.desk.bus.subscribe(
        OrderCancelledEvent, lambda e: seen.append(e.order_id), priority=0
    )
    await rounds(at.desk, hands, 2)
    # 물었지만 모른다: 옛 번호로 보내고 취소됨으로 적지 않는다
    assert (at.exchange.asked, at.exchange.cancelled_numbers) == (2, [first])
    assert ((await at.record()).status, seen) == ("open", [])
    await rounds(at.desk, hands, 1)
    assert at.exchange.asked == 3
    assert at.exchange.cancelled_numbers == [first, living]
    assert ((await at.record()).status, seen) == ("cancelled", [at.order_id])


async def test_a_round_sends_the_known_numbers_first(hands: Hands) -> None:
    at = await revised(hands)
    await _lose(at, applied=True)
    known = await at.submit()
    at.exchange.cancels = [NO] * 2
    at.exchange.asks = [_status(500, "")] * 9
    await at.desk.stop()
    assert at.exchange.cancelled_numbers[0] == known
    at.exchange.sent.clear()
    await rounds(at.desk, hands, 2)
    assert at.exchange.cancelled_numbers[0] == known


def _row(record: Any) -> Raw:
    return {"number": record.broker_order_id, "unknown": record.number_unknown}


async def test_a_restart_keeps_what_is_not_known(hands: Hands) -> None:
    at = await revised(hands)
    living = await _lose(at, applied=True)
    before = _row(await at.record())
    order_id = at.order_id
    again = Revised(await hands.reboot(start=True), at.exchange)
    again.order_id = order_id
    assert _row(await again.record()) == before
    assert again.desk.tracker.current(await again.record()).number_unknown
    await again.cancel()
    assert at.exchange.cancelled_numbers == [living]
    assert (await again.record()).status == "cancelled"


async def test_a_past_day_order_is_not_asked_about(hands: Hands) -> None:
    at = await revised(hands)
    await _lose(at, applied=True)
    hands.clock.advance(DAY)
    await at.cancel()
    assert (at.exchange.asked, at.exchange.cancel_bodies) == (0, [])
    assert "지난 날의" in at.of(OrderCancelFailedEvent)[0].error_message


async def test_any_failure_of_the_question_is_an_unknown_answer(hands: Hands) -> None:
    at = await revised(hands)
    await _lose(at, applied=True)
    for answer in SILENT.values():
        at.exchange.asks = [answer]
        since = at.desk.tracker.unknown_since(at.order_id)
        said = await at.desk.broker.ask_living_orders(since, fresh=True)
        assert not said.orders
        hands.clock.advance(61.0)


async def test_the_notice_waits_for_a_poll_that_can_tell(hands: Hands) -> None:
    """둘째 폴에서 답을 적거나 알리지 못해도 알림은 뒤의 폴에서 한 번 난다."""
    at = await revised(hands)
    await _lose(at, applied=True)
    at.exchange.asks = [_status(500, "")] * 9
    tracker: Any = at.desk.tracker
    settle, calls = tracker.settle_numbers, 0

    async def broken(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise _UnlistedError("DB")
        return await settle(*args, **kwargs)

    tracker.settle_numbers = broken
    poller: Any = at.desk.poller
    tell, told = poller._tell_unknown, 0

    async def unheard(record: Any) -> None:
        nonlocal told
        told += 1
        if told == 1:
            raise _UnlistedError("알림")
        await tell(record)

    poller._tell_unknown = unheard
    for _ in range(4):
        await at.poll()
    assert (calls, told) == (4, 2)
    assert at.desk.titles().count(NOT_FOUND) == 1


async def test_a_past_day_order_does_not_take_a_number_of_today(hands: Hands) -> None:
    """어제의 모르는 주문이 오늘의 답을 가져가지 않는다."""
    at = await revised(hands)
    first = await _lose(at, applied=False)
    yesterday = at.order_id
    at.exchange.close()
    hands.clock.advance(DAY)
    living = LivingOrder("새 번호", first, 10.0)
    answer = LivingAnswer([living], hands.clock.monotonic())
    for polled in (False, True):
        alive = await at.desk.tracker.settle_numbers("acc", answer, polled=polled)
        assert alive == {}
    at.order_id = yesterday
    record = await at.record()
    assert (record.number_unknown, record.broker_order_id) == (True, first)


async def test_an_answer_begun_while_sending_is_not_used(hands: Hands) -> None:
    """정정을 보내는 동안 묻기 시작한 답은 보내기를 마친 뒤에도 쓰지 않는다."""
    at = await revised(hands)
    await at.submit()
    tracker = at.desk.tracker
    number = await tracker.begin_modify(at.order_id)
    assert number is not None
    hands.clock.advance(1.0)
    during = LivingAnswer([LivingOrder("틀린 번호", number, 1.0)], now())
    hands.clock.advance(1.0)
    tracker.end_modify(at.order_id)
    await tracker.settle_numbers("acc", during, polled=True)
    assert (await at.record()).number_unknown
    after = LivingAnswer([LivingOrder("맞는 번호", number, 1.0)], now())
    await tracker.settle_numbers("acc", after, polled=True)
    assert (await at.record()).broker_order_id == "맞는 번호"


async def test_the_memory_of_an_ended_order_is_dropped(
    tmp_path: Path, hands: Hands
) -> None:
    """끝난 주문의 물음의 기억이 남지 않는다. 끝나는 길마다 본다."""
    for how in ("filled", "cancelled", "expired", "attached"):
        async with fresh(tmp_path / f"{how}.db", hands) as at:
            living = await _lose(at, applied=how != "expired")
            tracker = at.desk.tracker
            assert len(tracker._unknown_since) == 1, how
            if how == "cancelled":
                await at.cancel()
            elif how == "expired":
                await at.poll()
                assert len(tracker._old_answers) == 1
                at.exchange.close()
                hands.clock.advance(DAY)
                await at.poll()
            else:
                if how == "attached":
                    at.exchange.asks = [_status(500, "")]
                at.exchange.fill(10.0, odno=living)
                await at.poll()
            expected = "filled" if how == "attached" else how
            assert (await at.record()).status == expected, how
            kept = (tracker._unknown_since, tracker._old_answers, tracker._modifying)
            assert [len(k) for k in kept] == [0, 0, 0], how
