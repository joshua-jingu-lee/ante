"""까닭이 있는 주문만 묻는 이력의 조회는 실패를 차단기에 적지 않는다 (#3903, 18 6.2절).

이력의 주소만 고장 난 계좌다. 그 조회의 실패가 차단기에 적히면 매도와 매수도 막힌다.
전수 표는 ``_excuse_table.py`` 이고, 고치기 전의 소스로 뜬 것과 나란히 견준다.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest

from ante.account.readiness import ReadinessFlag
from ante.broker.circuit_breaker import CircuitState
from ante.broker.fill_scheduler import _FallbackVerifyEntry
from ante.broker.unfit_fills import UNSEEN, Excuse, excuse
from ante.core import clock
from ante.core.fill_report import UnfitFill
from ante.eventbus.events import NotificationEvent
from ante.trade.order_tracker import HeldFill
from tests.unit._excuse_table import (
    ALONE,
    CELLS,
    PAST,
    WITH_HELD,
    WITH_OPEN,
    table,
)
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    Hands,
    _Answer,
    hands,
    signal,
)
from tests.unit._unfinished_rig import NOTICE, register, services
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
    """실제 기동의 등록이 그 날을 읽어 표지를 다시 세운 뒤에 고장 난다."""
    await _nameless(at, hands)
    at.desk = await hands.reboot(start=True)
    made = services(at.desk)
    await register(at.desk, made)
    assert made.runtime_readiness is not None
    assert made.runtime_readiness.is_ready(ACCOUNT, ReadinessFlag.FILL_RECONCILE)
    at.desk.poller = made.fill_schedulers[ACCOUNT]


async def _nameless_beside_a_cancel(at: Revised, hands: Hands) -> None:
    """같은 날에 취소된 보통의 주문이 함께 있다. 그 날을 읽었으면 더 묻지 않는다."""
    await place(at, "limit", symbol="000100")
    await at.poll()
    await at.cancel()
    await _nameless(at, hands)


ARRANGED = [_unseen, _held, _nameless, _nameless_rebooted, _nameless_beside_a_cancel]


@pytest.mark.parametrize("arrange", ARRANGED)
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


@pytest.mark.parametrize("side", ["sell", "buy"])
@pytest.mark.parametrize("late", ["buy", "sell", "none"])
async def test_an_ordinary_order_of_yesterday_is_recorded(
    hands: Hands, late: str, side: str
) -> None:
    """서버가 켜진 채 날이 바뀐 보통의 주문의 조회는 실패를 적어 차단기가 열린다.

    그 차단기는 매수를 막고 매도는 지나가게 한다(#4010).
    """
    at = await revised(hands)
    await at.desk.hold()
    if late == "sell":
        await at.desk.give(signal("limit", side="sell", quantity=5.0))
    else:
        await place(at, "limit", symbol=LEFT)
    await at.poll()
    _break(at)
    if late != "none":
        at.exchange.fill(5.0, 900.0)
    hands.clock.advance(DAY)
    breaker = at.desk.broker.circuit_breaker
    await polled(at)
    assert breaker.failure_count == 3
    hands.clock.advance(60)
    await polled(at)
    assert breaker.state == CircuitState.OPEN
    placed = len(at.exchange.placed)
    await at.desk.give(signal("market", side=side))
    assert len(at.exchange.placed) == placed + (side == "sell")


async def test_a_boot_that_cannot_read_is_not_ready(hands: Hands) -> None:
    """기동 때 이력이 고장이면 표지가 없어도 준비가 서지 않아 주문이 나가지 않는다."""
    at = await revised(hands)
    await at.desk.hold()
    await _nameless(at, hands)
    at.desk = await hands.reboot(start=True)
    _break(at)
    made = services(at.desk)
    assert not await register(at.desk, made)
    placed = len(at.exchange.placed)
    await at.desk.give(signal("market", side="sell"))
    assert len(at.exchange.placed) == placed


@pytest.mark.parametrize("arrange", [_held, _nameless])
async def test_a_success_of_the_past_day_closes_a_half_open_breaker(
    hands: Hands, arrange: Any
) -> None:
    """성공은 다른 요청처럼 적는다."""
    at = await revised(hands)
    await arrange(at, hands)
    breaker = at.desk.broker.circuit_breaker
    for _ in range(5):
        breaker.record_failure()
    hands.clock.advance(61)
    assert breaker.state == CircuitState.HALF_OPEN
    await polled(at)
    assert (breaker.state, breaker.failure_count) == (CircuitState.CLOSED, 0)


BEFORE = Path(__file__).parents[1] / "fixtures" / "excuse_table_before.json"
HELD_STATES = (
    "보류가 걸림",
    "보류, 끊긴 폴 뒤",
    "보류, 다시 띄운 뒤",
    "보류, 이틀째",
    "보류된 채 취소됨",
    "부분 체결 뒤 보류",
    "앱 정정, 보류",
    "보류, 자정을 지나는 폴",
)
NAMELESS_STATES = (
    "번호 없는 체결의 날",
    "번호 없음, 두 번 읽음",
    "번호 없음, 끊긴 폴 뒤",
    "번호 없음, 두 번 읽고 끊긴 뒤",
    "번호 없음, 해석 오류 뒤",
)
SECOND_DAY = (
    "번호 없음, 이틀째",
    "번호 없음, 이틀째 끊긴 뒤",
    "번호 없음, 이틀째 다시 띄운 뒤",
)


def _past(states: tuple[str, ...], *mixes: str) -> set[str]:
    return {f"{state} / {mix} / {PAST}" for state in states for mix in mixes}


EXCUSED = dict.fromkeys(
    _past(HELD_STATES, ALONE, WITH_HELD) | _past(("다 체결됨",), WITH_HELD), HELD
) | dict.fromkeys(_past(NAMELESS_STATES, ALONE, WITH_HELD, WITH_OPEN), UNREAD)
"""고치기 전과 다른 칸과 그 칸의 알림. 고치기 전에는 막혔고 이제 주문이 나간다. 그 날의
조회를 끝없이 하므로 적으면 계속 막힌다."""
NEVER_ASKED = _past(("기동 뒤 못 본 날",), ALONE) | _past(
    SECOND_DAY, ALONE, WITH_HELD, WITH_OPEN
)
"고치기 전에는 묻지 않던 칸. 이제 묻지만 차단기와 주문은 같고 알림이 난다."


async def test_only_the_excused_questions_differ_from_before(
    tmp_path: Path, hands: Hands
) -> None:
    """까닭이 있는 칸 말고는, 막히던 매도가 이제 나가는 것만 다르다(#4010)."""
    before = json.loads(BEFORE.read_text())
    assert before.keys() == set(CELLS)
    differ, sold = {}, 0
    for cell, (now, titles) in (await table(tmp_path, hands)).items():
        if cell in EXCUSED or cell in NEVER_ASKED:
            assert now == {"counts": [0] * 5, "sell": 1, "buy": 1}, cell
        if cell in NEVER_ASKED:
            assert titles == {UNREAD}, cell
        if cell not in EXCUSED and before[cell]["sell"] == 0:
            assert now == {**before[cell], "sell": 1}, cell
            assert now["buy"] == 0, cell
            sold += 1
        elif now != before[cell]:
            differ[cell] = titles
            assert before[cell]["sell"] == before[cell]["buy"] == 0, cell
    assert differ == {cell: {title} for cell, title in EXCUSED.items()}
    assert sold


async def test_a_fallback_waiting_to_be_checked_is_not_excused(hands: Hands) -> None:
    """메우기의 확인이 함께 묻는 조회는 실패를 적는다."""
    at = await revised(hands)
    await _nameless(at, hands)
    record = await at.record()
    at.desk.poller._fallback_verify["9"] = _FallbackVerifyEntry(
        recorded=1.0, submitted_date=record.submitted_date
    )
    _break(at)
    await polled(at)
    assert at.desk.broker.circuit_breaker.failure_count == 3


async def test_the_excuse_is_what_the_order_has_now(hands: Hands) -> None:
    """까닭은 그 날을 묻는 그 주문의 지금의 보류나 멈춘 만료다."""
    at = await revised(hands)
    await place(at, "limit")
    record = await at.record()
    day, later = record.submitted_date, "99991231"
    held = HeldFill(record, UnfitFill("1", day, "까닭", False))
    unseen = HeldFill(record, UnfitFill("", day, UNSEEN, False))
    ended = replace(record, status="expired")
    other = replace(record, order_id="other")
    stopped = {record.order_id}
    for asked, holds, halted, today, answer in (
        (record, [held], set(), later, Excuse.HELD),
        (record, [held], set(), "", Excuse.HELD),
        (record, [held], stopped, day, None),
        (record, [unseen], set(), later, Excuse.UNSEEN),
        (record, [], stopped, later, Excuse.NAMELESS),
        (ended, [], stopped, later, None),
        (ended, [held], set(), later, Excuse.HELD),
        (other, [held], stopped, later, None),
        (record, [], set(), later, None),
    ):
        assert excuse(asked, day, holds, halted, today) is answer
    assert excuse(record, later, [held], set(), "99990101") is None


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
