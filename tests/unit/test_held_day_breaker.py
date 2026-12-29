"""지난 날만 묻는 이력의 조회가 실패해도 그 계좌의 주문은 나간다 (#3903, 스펙 18 6.2절).

이력의 주소만 고장 난 계좌다. 그 조회의 실패가 차단기에 적히면 매도와 매수도 막힌다.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, timedelta
from typing import Any

import pytest

from ante.broker.circuit_breaker import CircuitState
from ante.core import clock
from ante.eventbus.events import NotificationEvent
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import ACCOUNT, BOT, Hands, _Answer, hands, signal
from tests.unit._unfinished_rig import NOTICE
from tests.unit._unfit_rig import DAY, HELD, PRICE, UNREAD, place, polled
from tests.unit.test_kis_order_outcome_unknown import _status

__all__ = ["hands"]

POLLS = 5
LEFT = "000660"
"보유한 종목이 아닌 것의 주문."


def _break(at: Revised) -> list[str]:
    """이력의 주소만 500으로 답하게 하고, 나간 요청마다 한 줄을 적는다."""
    exchange, asked = at.exchange, list[str]()
    get = exchange.get

    def broken(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
        if not url.endswith("inquire-daily-ccld"):
            return get(url, headers, params)
        asked.append(params["INQR_STRT_DT"])
        return _Answer(exchange, _status(500, '{"rt_cd": "1"}'))

    exchange.get = broken  # type: ignore[method-assign]
    return asked


async def _unseen(at: Revised, hands: Hands) -> None:
    """보통의 취소된 주문. 다시 띄우면 감시의 창 밖이라 그 날을 따로 묻는다."""
    await place(at, "limit", symbol=LEFT)
    await at.poll()
    await at.cancel()
    hands.clock.advance(1.9 * DAY)
    at.desk = await hands.reboot(start=True)


async def _held(at: Revised, hands: Hands) -> None:
    """다시 띄우지 않은 지난 날의 보류."""
    row = await place(at, "limit", symbol=LEFT)
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    await at.poll()
    hands.clock.advance(DAY)


async def _nameless(at: Revised, hands: Hands) -> None:
    """번호 없는 체결로 만료가 멈춘 지난 날의 주문. 본 조회가 그 날을 묻는다."""
    row = await place(at, "limit", symbol=LEFT)
    at.exchange.fill(4.0, PRICE)
    row["odno"] = ""
    hands.clock.advance(DAY)
    await polled(at)
    assert (await at.record()).status == "open"


async def _nameless_rebooted(at: Revised, hands: Hands) -> None:
    await _nameless(at, hands)
    at.desk = await hands.reboot(start=True)


@pytest.mark.parametrize("arrange", [_unseen, _held, _nameless, _nameless_rebooted])
@pytest.mark.parametrize("side", ["sell", "buy"])
async def test_the_orders_leave_while_a_past_day_fails(
    hands: Hands, arrange: Any, side: str
) -> None:
    at = await revised(hands)
    await at.desk.hold()
    await arrange(at, hands)
    asked = _break(at)
    breaker = at.desk.broker.circuit_breaker
    for _ in range(POLLS):
        await polled(at)
        assert (breaker.state, breaker.failure_count) == (CircuitState.CLOSED, 0)
        hands.clock.advance(60)
    assert len(asked) == POLLS * 3, "폴마다 조회 하나, 재시도까지 세 번"
    placed = len(at.exchange.placed)
    await at.desk.give(signal("market", side=side))
    assert len(at.exchange.placed) == placed + 1


async def test_the_question_of_today_is_recorded(hands: Hands) -> None:
    """오늘의 주문이 있는 본 조회의 실패는 전처럼 차단기에 적힌다."""
    at = await revised(hands)
    await place(at, "limit")
    _break(at)
    for _ in range(2):
        await polled(at)
    assert at.desk.broker.circuit_breaker.state == CircuitState.OPEN


@pytest.mark.parametrize("arrange", [_unseen, _held, _nameless])
async def test_an_open_breaker_keeps_the_past_day_in(
    hands: Hands, arrange: Any
) -> None:
    """차단기는 본다. 다른 요청이 열어 두었으면 그동안 묻지 않는다."""
    at = await revised(hands)
    await arrange(at, hands)
    asked = _break(at)
    breaker = at.desk.broker.circuit_breaker
    for _ in range(5):
        breaker.record_failure()
    assert breaker.state == CircuitState.OPEN
    await polled(at)
    assert asked == [] and breaker.failure_count == 5
    hands.clock.advance(61)
    await polled(at)
    assert len(asked) == 3 and breaker.state == CircuitState.HALF_OPEN


async def test_the_notice_of_an_unseen_day_says_so(hands: Hands) -> None:
    """체결을 반영하지 못했다고 하지 않고, 보지 못한 날과 풀리지 않는 예약을 적는다."""
    at = await revised(hands)
    await _unseen(at, hands)
    [unseen] = at.desk.tracker.unlooked(ACCOUNT)
    get = at.exchange.get
    _break(at)
    for _ in range(3):
        await polled(at)
    titles = at.desk.titles()
    assert titles.count(UNREAD) == 1 and HELD not in titles and NOTICE not in titles
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == UNREAD]
    for part in (unseen.submitted_date, unseen.order_id, f"ante bot remove {BOT}"):
        assert part in told.message
    assert "반영되지 않았습니다" not in told.message
    at.exchange.get = get  # type: ignore[method-assign]
    await at.poll()
    assert at.desk.titles()[-1] == "체결 내역의 읽기 회복"


async def test_many_unseen_days_are_not_told_before_they_are_asked(
    hands: Hands,
) -> None:
    """폴마다 하루씩 물으므로 차례를 기다리는 날은 세지 않는다."""
    at = await revised(hands)
    now = clock.now(UTC)
    for i in range(6):
        order_id = f"old-{i}"
        await at.desk.tracker.open(
            order_id=order_id,
            account_id=ACCOUNT,
            bot_id=BOT,
            strategy_id="s1",
            broker_order_id=f"77{i}",
            symbol=LEFT,
            side="buy",
            order_type="limit",
            ordered_qty=10.0,
            submitted_date=(now - timedelta(days=i + 3)).strftime("%Y%m%d"),
        )
        await at.desk.tracker.mark_terminal(order_id, "expired")
    hands.clock.advance(1.9 * DAY)
    at.desk = await hands.reboot()
    for left in range(5, -1, -1):
        await at.poll()
        assert len(at.desk.tracker.held_fills(ACCOUNT)) == left
    assert at.desk.titles() == []
