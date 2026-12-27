"""실전의 잔고 동기화가 이어서 실패하면 알리고, 온전히 돌아오면 회복을 알린다 (#3955).

실제 동기화 루프를 띄우고 루프의 쉼만 손으로 놓는다. 시계는 가짜다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

import ante.treasury.treasury as treasury_module
from ante.eventbus.events import NotificationEvent
from tests.unit._exposure_rig import (
    INTERVAL,
    NO_BALANCE,
    NO_BUYABLE,
    NO_HOLDINGS,
    UNFINISHED,
    WHOLE,
    faults,
    judge,
    opened,
    show,
    use_rule,
)
from tests.unit._stop_limit_rig import ACCOUNT, Desk
from tests.unit._unfinished_rig import NOTICE, bind

FAILING = "잔고 동기화가 이어서 실패 — 직접 확인 필요"
RECOVERED = "잔고 동기화 회복"
SIX_HOURS = 6 * 3600


class Loop:
    """실제 루프 하나. ``turn`` 은 쉼을 끝내고 다음 동기화가 끝날 때까지 간다."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.treasury: Any = desk.treasury
        self.outcome = WHOLE
        self._resting, self._go = asyncio.Event(), asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        """제품이 부르는 asyncio의 나머지는 그대로다."""
        return getattr(asyncio, name)

    async def sleep(self, seconds: float) -> None:
        self._resting.set()
        await self._go.wait()
        self._go.clear()

    async def _rest(self) -> None:
        await asyncio.wait_for(self._resting.wait(), 10)

    async def start(self, outcome: str, mode: str = "live") -> None:
        """루프를 띄우고 첫 동기화가 끝나 쉴 때까지 기다린다."""
        real = type(self.treasury)._do_sync

        async def scripted(broker: Any, positions: Any) -> None:
            with faults(self.desk, self.outcome):
                await real(self.treasury, broker, positions)

        self.treasury._do_sync = scripted
        self.outcome = outcome
        self._resting.clear()
        self.treasury.start_sync(
            self.desk.broker, self.desk.positions, INTERVAL, trading_mode=mode
        )
        await self._rest()

    async def turn(self, outcome: str, seconds: float = INTERVAL) -> None:
        self.outcome = outcome
        self.desk.hand.advance(seconds)  # type: ignore[attr-defined]
        self._resting.clear()
        self._go.set()
        await self._rest()

    def told(self) -> list[str]:
        """지금까지 나간 알림의 제목. 읽으면 비운다."""
        seen = self.desk.seen[NotificationEvent]
        titles = [e.title for e in seen]
        self.last = seen[-1] if seen else None
        seen.clear()
        return titles


@pytest.fixture
async def loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Loop]:
    async with opened(tmp_path / "ledger.db") as desk:
        await show(desk, 4, 1000.0, 10.0, 10_000_000.0)
        made = Loop(desk)
        monkeypatch.setattr(treasury_module, "asyncio", made)
        try:
            yield made
        finally:
            await desk.treasury.stop_sync()


async def test_it_tells_after_two_intervals_and_recovers_once(loop: Loop) -> None:
    await loop.start(WHOLE)
    for _ in range(2):
        await loop.turn(NO_HOLDINGS)
        assert loop.told() == []
    await loop.turn(NO_BUYABLE)
    assert loop.told() == [FAILING]
    notice = loop.last
    assert notice is not None and notice.level == "error"
    for text in (f"`{ACCOUNT}`", "2026-12-29T01:00:00+00:00", "매수가 거부됩니다"):
        assert text in notice.message
    await loop.turn(NO_BALANCE)
    assert loop.told() == []
    await loop.turn(NO_BALANCE, SIX_HOURS)
    assert loop.told() == [FAILING]
    await loop.turn(WHOLE)
    assert loop.told() == [RECOVERED]
    assert loop.last is not None and loop.last.level == "info"
    await loop.turn(WHOLE)
    assert loop.told() == []


async def test_a_new_failure_after_a_recovery_is_told_within_six_hours(
    loop: Loop,
) -> None:
    await loop.start(WHOLE)
    for outcome in (NO_HOLDINGS, NO_HOLDINGS, NO_HOLDINGS, WHOLE):
        await loop.turn(outcome)
    assert loop.told() == [FAILING, RECOVERED]
    for _ in range(3):
        await loop.turn(NO_HOLDINGS)
    assert loop.told() == [FAILING]


async def test_short_failures_say_nothing(loop: Loop) -> None:
    """알리지 않았으면 회복도 없다."""
    await loop.start(WHOLE)
    for outcome in (NO_HOLDINGS, NO_BALANCE, WHOLE, NO_HOLDINGS, WHOLE):
        await loop.turn(outcome)
    assert loop.told() == []


async def test_a_fresh_start_is_measured_from_the_loop(loop: Loop) -> None:
    """띄우자마자의 실패는 알리지 않고, 온전한 동기화가 없었다고 적는다."""
    await loop.start(NO_BALANCE)
    await loop.turn(NO_BALANCE)
    await loop.turn(NO_BALANCE)
    assert loop.told() == []
    await loop.turn(NO_BALANCE, 1)
    assert loop.told() == [FAILING]
    assert loop.last is not None and "서버를 띄운 뒤 없음" in loop.last.message


async def test_a_restarted_loop_waits_again_but_the_buys_do_not(loop: Loop) -> None:
    """옛 짝이 있는 채 루프를 다시 띄운 뒤의 첫 실패는 알리지 않는다."""
    use_rule(loop.desk.engine, "account")
    await loop.start(WHOLE)
    await loop.treasury.stop_sync()
    loop.desk.hand.advance(10 * INTERVAL)  # type: ignore[attr-defined]
    await loop.start(NO_BALANCE)
    assert loop.told() == []
    assert not (await judge(loop.desk)).passed
    for _ in range(2):
        await loop.turn(NO_BALANCE)
    assert loop.told() == []
    await loop.turn(NO_BALANCE)
    assert loop.told() == [FAILING]
    await loop.treasury.stop_sync()
    await loop.start(NO_BALANCE)
    assert loop.told() == []
    await loop.turn(WHOLE)
    assert loop.told() == [RECOVERED]


async def test_a_restarted_server_does_not_tell_the_recovery(loop: Loop) -> None:
    """한계: 알린 기억은 메모리에만 있다."""
    await loop.start(WHOLE)
    for _ in range(3):
        await loop.turn(NO_BALANCE)
    assert loop.told() == [FAILING]
    await loop.treasury.stop_sync()
    again: Desk = await loop.desk.hands.reboot()  # type: ignore[attr-defined]
    again.hand = loop.desk.hand  # type: ignore[attr-defined]
    loop.desk, loop.treasury = again, again.treasury
    try:
        await loop.start(WHOLE)
        assert loop.told() == []
    finally:
        await loop.treasury.stop_sync()


async def test_a_failing_bus_does_not_end_the_loop(loop: Loop) -> None:
    """발행이 예외를 내도 루프가 돌고, 다음 동기화에서 다시 알린다."""
    bus: Any = loop.treasury._eventbus

    class _Broken:
        def __getattr__(self, name: str) -> Any:
            return getattr(bus, name)

        async def publish(self, event: Any) -> None:
            if isinstance(event, NotificationEvent):
                raise RuntimeError("fake")
            await bus.publish(event)

    await loop.start(WHOLE)
    loop.treasury._eventbus = _Broken()
    for _ in range(4):
        await loop.turn(NO_BALANCE)
    assert loop.told() == []
    loop.treasury._eventbus = bus
    await loop.turn(NO_BALANCE)
    assert loop.told() == [FAILING]
    loop.treasury._eventbus = _Broken()
    await loop.turn(WHOLE)
    assert loop.told() == []
    loop.treasury._eventbus = bus
    await loop.turn(WHOLE)
    assert loop.told() == [RECOVERED]


async def test_unfinished_holdings_have_only_their_own_notice(loop: Loop) -> None:
    """끝까지 오지 않은 보유는 짝을 새로 적는다. 그 목록의 알림만 난다."""
    bind(loop.desk)
    await loop.start(WHOLE)
    for _ in range(6):
        await loop.turn(UNFINISHED)
    assert loop.told() == [NOTICE]


async def test_a_virtual_account_is_silent(loop: Loop) -> None:
    async def broken(*_: Any) -> None:
        raise RuntimeError("fake")

    loop.treasury._do_sync_virtual = broken
    await loop.start(WHOLE, mode="virtual")
    for _ in range(6):
        await loop.turn(WHOLE)
    assert loop.told() == []


async def test_a_pair_already_past_the_deadline_is_not_a_recovery(loop: Loop) -> None:
    """두 주기를 넘겨 끝난 동기화는 회복이 아니다."""
    await loop.start(WHOLE)
    for _ in range(3):
        await loop.turn(NO_BALANCE)
    assert loop.told() == [FAILING]
    positions = loop.desk.broker.get_positions
    slow = 2 * INTERVAL + 1

    async def crawling() -> Any:
        loop.desk.hand.advance(slow)  # type: ignore[attr-defined]
        return await positions()

    loop.desk.broker.get_positions = crawling
    try:
        scripted = loop.treasury._do_sync

        async def plain(broker: Any, held: Any) -> None:
            await type(loop.treasury)._do_sync(loop.treasury, broker, held)

        loop.treasury._do_sync = plain
        await loop.turn(WHOLE)
        loop.treasury._do_sync = scripted
    finally:
        del loop.desk.broker.get_positions
    assert loop.told() == []
    await loop.turn(WHOLE)
    assert loop.told() == [RECOVERED]
