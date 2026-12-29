"""차단기가 열리고 닫힌 것이 계좌의 이름으로 알려진다 (#3951, 스펙 17의 2와 3)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ante.broker.exceptions import APIError
from ante.eventbus import EventBus
from ante.eventbus.events import CircuitBreakerEvent, NotificationEvent
from tests.conftest import ManualClock
from tests.unit._async_test_utils import until
from tests.unit._breaker_matrix import AnyWire, ready
from tests.unit._kis_wire import ACCEPTED, refused

OPEN, SHUT = "서킷 브레이커 차단", "서킷 브레이커 복구"
HOURS = 3600.0


class Seat:
    """버스에 묶인 어댑터 하나와 그 알림."""

    def __init__(self, account_id: str, bus: EventBus) -> None:
        self.wire = AnyWire(TimeoutError)
        self.made = ready(self.wire, **{"retry.max_retries_order": 0})
        self.made.bind_account(account_id, bus)
        self.breaker = self.made.circuit_breaker

    async def send(self, answer: Any, times: int = 1) -> None:
        self.wire.script = [answer]
        for _ in range(times):
            try:
                await self.made.cancel_order("777")
            except APIError:
                pass
        await self.told()

    async def told(self) -> None:
        teller = self.breaker._teller
        await until(lambda: teller is None or teller.done(), "차단기의 알림")

    async def reopen(self, manual: ManualClock, after: float = 60.0) -> None:
        manual.advance(after)
        await self.send(TimeoutError)
        assert self.breaker._state == "open"


class Heard:
    def __init__(self) -> None:
        self.bus = EventBus()
        self.notices: list[NotificationEvent] = []
        self.states: list[str] = []
        self.bus.subscribe(NotificationEvent, self.notices.append)
        self.bus.subscribe(
            CircuitBreakerEvent, lambda e: self.states.append(e.new_state)
        )

    def titles(self) -> list[str]:
        return [n.title for n in self.notices]


@pytest.fixture
def heard() -> Heard:
    return Heard()


async def test_opening_and_closing_are_told_with_the_account(
    heard: Heard, manual_clock: ManualClock
) -> None:
    seat = Seat("acct-1", heard.bus)
    await seat.send(TimeoutError, 5)
    [opened] = heard.notices
    assert (opened.level, opened.title, opened.category) == ("error", OPEN, "broker")
    assert opened.message.startswith("계좌 `acct-1` · 브로커 `kis`\nclosed → *open*")
    manual_clock.advance(60.0)
    await seat.send(ACCEPTED)
    closed = heard.notices[-1]
    assert (closed.level, closed.title) == ("info", SHUT)
    assert closed.message.startswith(
        "계좌 `acct-1` · 브로커 `kis`\nhalf_open → *closed*"
    )
    assert heard.states == ["open", "half_open", "closed"]


async def test_reopening_is_told_every_six_hours(
    heard: Heard, manual_clock: ManualClock
) -> None:
    """다시 열릴 때마다가 아니라 마지막 알림에서 6시간이 지나야 다시 온다."""
    seat = Seat("acct-1", heard.bus)
    await seat.send(TimeoutError, 5)
    for _ in range(10):
        await seat.reopen(manual_clock)
    assert heard.titles() == [OPEN]
    await seat.reopen(manual_clock, 6 * HOURS)
    assert heard.titles() == [OPEN, OPEN]
    manual_clock.advance(7 * HOURS)
    await seat.send(ACCEPTED)
    assert heard.titles() == [OPEN, OPEN, SHUT]


async def test_each_new_opening_is_told_in_pairs(
    heard: Heard, manual_clock: ManualClock
) -> None:
    seat = Seat("acct-1", heard.bus)
    for _ in range(3):
        await seat.send(TimeoutError, 5)
        manual_clock.advance(60.0)
        await seat.send(ACCEPTED)
    assert heard.titles() == [OPEN, SHUT] * 3


async def test_a_refused_trial_delays_the_recovery_notice(
    heard: Heard, manual_clock: ManualClock
) -> None:
    seat = Seat("acct-1", heard.bus)
    await seat.send(TimeoutError, 5)
    manual_clock.advance(60.0)
    await seat.send(refused("ZZZZ0001"), 3)
    assert heard.titles() == [OPEN]
    await seat.send(ACCEPTED)
    assert heard.titles() == [OPEN, SHUT]


async def test_a_failed_publish_is_told_at_the_next_opening(
    heard: Heard, manual_clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """발행이 던지면 요청은 그대로이고, 알린 것으로 적지 않아 다음 열림에서 낸다."""
    seat = Seat("acct-1", heard.bus)
    publish, broken = heard.bus.publish, [True]

    async def failing(event: Any) -> None:
        if broken[0] and isinstance(event, NotificationEvent):
            raise RuntimeError("fake")
        await publish(event)

    heard.bus.publish = failing  # type: ignore[method-assign]
    await seat.send(TimeoutError, 5)
    assert heard.titles() == []
    assert "acct-1" in caplog.text
    broken[0] = False
    await seat.reopen(manual_clock)
    assert heard.titles() == [OPEN]
    # 알리지 못한 차단은 닫혀도 조용하다
    broken[0] = True
    manual_clock.advance(60.0)
    await seat.send(ACCEPTED)
    await seat.send(TimeoutError, 5)
    broken[0] = False
    manual_clock.advance(60.0)
    await seat.send(ACCEPTED)
    assert heard.titles() == [OPEN]


async def test_a_failed_repeat_does_not_silence_the_recovery(
    heard: Heard, manual_clock: ManualClock
) -> None:
    """6시간 뒤의 다시 알림이 실패해도 앞서 알린 차단의 복구는 알린다."""
    seat = Seat("acct-1", heard.bus)
    await seat.send(TimeoutError, 5)
    publish = heard.bus.publish

    async def failing(event: Any) -> None:
        if isinstance(event, NotificationEvent):
            raise RuntimeError("fake")
        await publish(event)

    heard.bus.publish = failing  # type: ignore[method-assign]
    await seat.reopen(manual_clock, 6 * HOURS)
    heard.bus.publish = publish  # type: ignore[method-assign]
    manual_clock.advance(60.0)
    await seat.send(ACCEPTED)
    assert heard.titles() == [OPEN, SHUT]


@pytest.mark.parametrize("end", [RuntimeError, asyncio.CancelledError])
async def test_a_broken_event_does_not_lose_the_notice(
    heard: Heard, end: type[BaseException]
) -> None:
    """상태의 이벤트의 발행이 예외나 구독자의 취소로 끝나도 알림은 난다."""
    publish = heard.bus.publish

    async def failing(event: Any) -> None:
        if isinstance(event, CircuitBreakerEvent):
            raise end("fake")
        await publish(event)

    heard.bus.publish = failing  # type: ignore[method-assign]
    await Seat("acct-1", heard.bus).send(TimeoutError, 5)
    assert heard.titles() == [OPEN]


async def test_the_teller_passes_on_a_cancel_from_outside(heard: Heard) -> None:
    """알림의 태스크를 밖에서 끊으면 삼키지 않고 끝난다. 뒤의 것을 내지 않는다."""
    entered = asyncio.Event()

    async def held(_: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    heard.bus.subscribe(CircuitBreakerEvent, held, priority=1000)
    seat = Seat("acct-1", heard.bus)
    for _ in range(5):
        with pytest.raises(APIError):
            await seat.made.cancel_order("777")
    await until(entered.is_set, "알림의 시작")
    teller = seat.breaker._teller
    assert teller is not None
    teller.cancel()
    await until(teller.done, "알림의 태스크의 끝", seconds=5.0)
    assert teller.cancelled()
    assert heard.titles() == []


async def test_a_slow_notice_does_not_hold_a_request(heard: Heard) -> None:
    """알림이 멈춰 있어도 요청은 제 답으로 끝나고, 그 뒤의 것이 차례로 난다."""
    gate = asyncio.Event()

    async def held(_: Any) -> None:
        await gate.wait()

    heard.bus.subscribe(CircuitBreakerEvent, held, priority=1000)
    seat = Seat("acct-1", heard.bus)
    for _ in range(5):
        with pytest.raises(APIError, match="타임아웃"):
            await seat.made.cancel_order("777")
    assert heard.titles() == []
    gate.set()
    await seat.told()
    assert (heard.states, heard.titles()) == (["open"], [OPEN])


async def test_a_neighbour_account_is_not_touched(heard: Heard) -> None:
    """같은 앱 키를 쓰는 계좌 둘 가운데 하나가 열려도 다른 하나의 요청이 나간다."""
    one, other = Seat("acct-1", heard.bus), Seat("acct-2", heard.bus)
    assert one.made.app_key == other.made.app_key
    await one.send(TimeoutError, 5)
    other.wire.script = [ACCEPTED]
    assert await other.made.cancel_order("777") is True
    assert other.breaker._state == "closed"
    assert [n.message.split("`")[1] for n in heard.notices] == ["acct-1"]


async def test_a_new_adapter_forgets_what_was_told(
    heard: Heard, manual_clock: ManualClock
) -> None:
    await Seat("acct-1", heard.bus).send(TimeoutError, 5)
    again = Seat("acct-1", heard.bus)
    await again.send(ACCEPTED)
    assert heard.titles() == [OPEN]


async def test_without_a_bus_only_the_log_is_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    made = ready(AnyWire(TimeoutError), **{"retry.max_retries_order": 0})
    for _ in range(5):
        with pytest.raises(APIError):
            await made.cancel_order("777")
    assert made.circuit_breaker._state == "open"
    assert made.circuit_breaker._teller is None
    assert "closed → open" in caplog.text
