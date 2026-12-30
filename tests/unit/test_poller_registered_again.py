"""폴러를 다시 등록해도 알림의 셈과 간격과 회복이 이어진다 (#4000, broker-adapter 17).

이력이 고장 난 채 기동하면 self-healing이 준비가 설 때까지 다시 등록하고, 등록마다 폴이
세 번 돈다. 실제 등록의 함수와 어댑터와 폴러이고 증권사의 HTTP와 시계만 가짜다.
"""

from __future__ import annotations

from typing import Any

import pytest

import ante.main as main_module
from ante.account.readiness import ReadinessFlag
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.eventbus.events import NotificationEvent
from tests.unit._read_deadline import BROKEN, CUT, LATE, LIMIT, REQUEST, polled
from tests.unit._read_deadline_busy import _failing
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import ACCOUNT, Hands, hands
from tests.unit._unfinished_rig import NOTICE, RECOVERED, bind, register, services
from tests.unit._unfit_rig import FREED, HELD, PRICE, READ, UNREAD, place

__all__ = ["hands"]

SIX_HOURS = 6 * 3600.0
TIMES = 5
TITLES = (UNREAD, READ, NOTICE, RECOVERED)
TOLD = {REQUEST: (UNREAD, READ), LATE: (UNREAD, READ), BROKEN: (UNREAD, READ)}
TOLD |= {CUT: (NOTICE, RECOVERED)}
"고장마다 이어지는 동안의 알림과 되살아난 때의 알림. 끊긴 목록은 목록의 알림이다."


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ante.broker.fill_scheduler.CATCH_UP_BACKOFF_BASE", 0.0)


async def _opened(hands: Hands) -> tuple[Revised, main_module.Services]:
    at = await revised(hands)
    bind(at.desk)
    await place(at, "limit")
    at.desk.forget()
    return at, services(at.desk)


def _counted(at: Revised) -> dict[str, int]:
    titles = at.desk.titles()
    return {title: titles.count(title) for title in TITLES if title in titles}


@pytest.mark.parametrize("end", TOLD)
async def test_registering_again_neither_repeats_nor_loses_a_notice(
    hands: Hands, end: str
) -> None:
    """이어지는 동안 6시간에 한 번, 되살아나면 회복이 한 번이다."""
    at, made = await _opened(hands)
    trouble, recovery = TOLD[end]
    with _failing(at.desk, end):
        for _ in range(TIMES):
            assert not await register(at.desk, made)
            hands.clock.advance(61.0)
        assert _counted(at) == {trouble: 1}
        hands.clock.advance(SIX_HOURS)
        for _ in range(TIMES):
            await register(at.desk, made)
        assert _counted(at) == {trouble: 2}
    hands.clock.advance(61.0)
    for _ in range(2):
        assert await register(at.desk, made)
    assert _counted(at) == {trouble: 2, recovery: 1}


async def test_the_real_recovery_registers_again_without_repeating(
    hands: Hands,
) -> None:
    """self-healing이 부르는 회복의 함수를 준비가 설 때까지 되풀이한다."""
    at, made = await _opened(hands)
    ready: Any = made.runtime_readiness

    async def recover() -> bool:
        try:
            await main_module._self_healing_recover_account(made, at.desk.account)
            return bool(ready.is_ready(ACCOUNT, ReadinessFlag.FILL_RECONCILE))
        finally:
            for poller in made.fill_schedulers.values():
                await poller.stop()

    pollers = set()
    with _failing(at.desk, REQUEST):
        for _ in range(TIMES):
            assert not await recover()
            pollers.add(id(made.fill_schedulers[ACCOUNT]))
            hands.clock.advance(61.0)
    assert await recover()
    assert _counted(at) == {UNREAD: 1, READ: 1}


async def test_a_hold_that_was_told_is_not_told_again(hands: Hands) -> None:
    at, made = await _opened(hands)
    row = next(iter(at.exchange.orders.values())).row
    at.exchange.fill(4.0, PRICE)
    row["tot_ccld_qty"] = ""
    for _ in range(2 * TIMES):
        assert await register(at.desk, made)
    titles = at.desk.titles
    assert (titles().count(HELD), titles().count(FREED)) == (1, 0)
    row["tot_ccld_qty"] = "4"
    assert await register(at.desk, made)
    assert (titles().count(HELD), titles().count(FREED)) == (1, 1)


async def test_the_memory_is_of_the_same_account_only(hands: Hands) -> None:
    """다른 계좌의 폴러가 알린 것은 이 계좌의 셈과 회복에 들지 않는다."""
    at, made = await _opened(hands)
    other = FillReconcileScheduler(
        broker=at.desk.broker,
        order_tracker=at.desk.tracker,
        fill_applier=at.desk.applier,
        account_id="other",
        eventbus=at.desk.bus,
    )
    made.fill_schedulers["other"] = other
    with _failing(at.desk, REQUEST):
        for _ in range(3):
            other._unfit.failed()
        await other._unfit.tell()
    assert await register(at.desk, made)
    assert _counted(at) == {UNREAD: 1}
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == UNREAD]
    assert "계좌 `other`" in told.message
    assert made.fill_schedulers[ACCOUNT]._unfit is not other._unfit


async def test_the_deadline_and_the_notice_go_on_together(hands: Hands) -> None:
    """기한은 추적기에, 알림의 기억은 폴러의 사이에 이어진다."""
    at, made = await _opened(hands)
    assert await register(at.desk, made)
    first = at.desk.poller = made.fill_schedulers[ACCOUNT]
    with _failing(at.desk, LATE):
        for _ in range(3):
            await polled(at.desk)
        hands.clock.advance(LIMIT + 1)
        await register(at.desk, made)
    assert made.fill_schedulers[ACCOUNT] is not first
    assert _counted(at) == {UNREAD: 1}
    kinds = [doubt.kind.name for doubt in at.desk.tracker.doubts(ACCOUNT)]
    assert kinds == ["UNREAD"]
