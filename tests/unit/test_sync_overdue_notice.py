"""온전한 잔고 동기화가 기한을 넘겨 매수가 막히면 알리고, 풀리면 회복을 알린다 (#3955).

실제 동기화 루프를 띄우고 루프의 쉼만 손으로 놓는다. 시계는 가짜다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.treasury.treasury as treasury_module
from ante.account.models import TradingMode
from ante.core.notice_interval import NoticeInterval
from ante.eventbus.events import NotificationEvent
from ante.treasury.treasury import Treasury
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

OVERDUE = "잔고 동기화가 기한을 넘김 — 직접 확인 필요"
RECOVERED = "잔고 동기화 회복"
OTHER = "acc-b"
SIX_HOURS = 6 * 3600
DAY_SECONDS = 24 * 3600


class Loop:
    """실제 루프 하나. ``turn`` 은 쉼을 끝내고 다음 동기화가 끝날 때까지 간다."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.treasury: Any = desk.treasury
        self.outcome = WHOLE
        self.took = 0.0
        self.refused = 0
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

        async def slow() -> None:
            self.desk.hand.advance(self.took)  # type: ignore[attr-defined]
            self.refused += not (await judge(self.desk)).passed

        async def scripted(broker: Any, positions: Any) -> None:
            with faults(self.desk, self.outcome, slow):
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
    assert loop.told() == [OVERDUE]
    notice = loop.last
    assert notice is not None and notice.level == "error"
    for text in (f"`{ACCOUNT}`", "2026-12-29T01:00:00+00:00", "매수는 거부되고"):
        assert text in notice.message
    await loop.turn(NO_BALANCE)
    assert loop.told() == []
    await loop.turn(NO_BALANCE, SIX_HOURS)
    assert loop.told() == [OVERDUE]
    await loop.turn(WHOLE)
    assert loop.told() == [RECOVERED]
    assert loop.last is not None and loop.last.level == "info"
    await loop.turn(WHOLE)
    assert loop.told() == []


async def test_a_block_within_six_hours_of_the_last_notice_waits(loop: Loop) -> None:
    """한계: 회복을 알린 뒤 다시 막혀도 앞의 알림에서 6시간까지는 알리지 않는다."""
    await loop.start(WHOLE)
    for outcome in (NO_HOLDINGS, NO_HOLDINGS, NO_HOLDINGS, WHOLE):
        await loop.turn(outcome)
    assert loop.told() == [OVERDUE, RECOVERED]
    for _ in range(3):
        await loop.turn(NO_HOLDINGS)
    assert loop.told() == []
    await loop.turn(NO_HOLDINGS, SIX_HOURS)
    assert loop.told() == [OVERDUE]
    await loop.turn(WHOLE)
    assert loop.told() == [RECOVERED]


SLOW = {
    0.0: (0, 0),
    149.0: (0, 0),
    151.0: (4, 4),
    300.0: (4, 4),
    590.0: (4, 4),
    610.0: (4, 0),
}
"성공하는 동기화 한 번의 초마다 하루의 (기한을 넘김, 회복)의 수."


async def test_slow_successes_that_block_are_told_every_six_hours(
    loop: Loop,
) -> None:
    """성공이 이어져도 막히면 알리고, 막히지 않으면 알리지 않는다."""
    use_rule(loop.desk.engine, "account")
    counted = {}
    for took in SLOW:
        loop.treasury._overdue_told = NoticeInterval()
        loop.treasury._overdue_notified = False
        loop.treasury._whole_sync, loop.took = None, took
        await loop.start(WHOLE)
        loop.refused = 0
        for _ in range(int(DAY_SECONDS // (INTERVAL + took))):
            await loop.turn(WHOLE)
        titles = loop.told()
        counted[took] = titles.count(OVERDUE), titles.count(RECOVERED)
        assert bool(loop.refused) is bool(titles), took
        await loop.treasury.stop_sync()
        del loop.treasury._do_sync
    assert counted == SLOW


async def test_a_block_during_the_rest_is_told_before_the_next_sync(
    loop: Loop,
) -> None:
    """쉬는 동안 기한이 지났으면 다음 동기화가 끝나기를 기다리지 않는다."""
    loop.took = 400.0
    await loop.start(WHOLE)
    middle: list[str] = []
    ask = loop.desk.broker.get_account_balance

    async def asking() -> Any:
        middle.extend(loop.told())
        return await ask()

    loop.desk.broker.get_account_balance = asking
    try:
        await loop.turn(WHOLE)
    finally:
        del loop.desk.broker.get_account_balance
    assert (middle, loop.told()) == ([OVERDUE], [RECOVERED])


async def test_a_flapping_day_is_told_every_six_hours(loop: Loop) -> None:
    """실패 둘과 성공 하나가 하루 되풀이되면 알림과 그 회복이 네 쌍이다."""
    await loop.start(WHOLE)
    for _ in range(DAY_SECONDS // (3 * INTERVAL)):
        for outcome in (NO_HOLDINGS, NO_HOLDINGS, WHOLE):
            await loop.turn(outcome)
    assert loop.told() == [OVERDUE, RECOVERED] * 4


class _ByAccount:
    """한 서버의 계좌마다의 루프에 저마다의 쉼을 준다."""

    def __init__(self, loops: dict[str, Loop]) -> None:
        self.loops = loops

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def sleep(self, seconds: float) -> None:
        task = asyncio.current_task()
        assert task is not None
        await self.loops[task.get_name()].sleep(seconds)


async def test_two_accounts_are_told_and_recover_on_their_own(
    loop: Loop, monkeypatch: pytest.MonkeyPatch
) -> None:
    """한 계좌의 알림이 6시간 안의 다른 계좌의 알림을 막지 않고, 회복도 계좌마다다."""
    desk = loop.desk
    second = Treasury(
        desk.db, desk.bus, account_id=OTHER, trading_mode=TradingMode.LIVE
    )
    view: Any = SimpleNamespace(**{**vars(desk), "treasury": second})
    other = Loop(view)
    names = {
        f"treasury-balance-sync-{ACCOUNT}": loop,
        f"treasury-balance-sync-{OTHER}": other,
    }
    monkeypatch.setattr(treasury_module, "asyncio", _ByAccount(names))
    seen = desk.seen[NotificationEvent]

    def told() -> list[tuple[str, str]]:
        found = [(e.title, e.message.splitlines()[0]) for e in seen]
        seen.clear()
        return found

    try:
        await loop.start(WHOLE)
        await other.start(WHOLE)
        for _ in range(3):
            await loop.turn(NO_BALANCE)
            await other.turn(WHOLE, 0)
        assert told() == [(OVERDUE, f"계좌 `{ACCOUNT}`")]
        for _ in range(3):
            await other.turn(NO_BALANCE)
            await loop.turn(NO_BALANCE, 0)
        assert told() == [(OVERDUE, f"계좌 `{OTHER}`")]
        await loop.turn(WHOLE)
        assert told() == [(RECOVERED, f"계좌 `{ACCOUNT}`")]
        await other.turn(WHOLE, 0)
        assert told() == [(RECOVERED, f"계좌 `{OTHER}`")]
    finally:
        await second.stop_sync()


async def test_one_failure_is_told_when_the_next_sync_blocks(loop: Loop) -> None:
    """실패 하나라도 다음 동기화가 도는 동안 막히면 알린다."""
    await loop.start(WHOLE)
    await loop.turn(NO_BALANCE)
    loop.took = 3.0
    await loop.turn(WHOLE)
    assert loop.told() == [OVERDUE, RECOVERED]


async def test_short_failures_say_nothing(loop: Loop) -> None:
    """알리지 않았으면 회복도 없다."""
    await loop.start(WHOLE)
    for outcome in (NO_HOLDINGS, WHOLE, NO_BALANCE, WHOLE):
        await loop.turn(outcome)
    assert loop.told() == []


async def test_a_fresh_start_is_measured_from_the_loop(loop: Loop) -> None:
    """띄우자마자의 실패는 알리지 않고, 온전한 동기화가 없었다고 적는다."""
    await loop.start(NO_BALANCE)
    await loop.turn(NO_BALANCE)
    await loop.turn(NO_BALANCE)
    assert loop.told() == []
    await loop.turn(NO_BALANCE, 1)
    assert loop.told() == [OVERDUE]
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
    assert loop.told() == [OVERDUE]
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
    assert loop.told() == [OVERDUE]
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
    assert loop.told() == [OVERDUE]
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
    assert loop.told() == [OVERDUE]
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
