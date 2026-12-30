"""미룬 종목만 남으면 주기 대사가 한 번 앞당겨 돈다 (#4000 PR 3b의 W4).

스펙 trade/03-07 「대사가 미룬 종목의 표지」의 앞당긴 대사. 루프의 잠만 가짜이고, 잠이
끝날 때마다 그만큼의 시각에 적어 둔 일을 한다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from itertools import count, pairwise, product
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.bot.reconcile_scheduler as module
from ante.core import clock
from ante.core.fill_report import UnfitFill
from ante.rule.strategy_rules import PositionSizeRule
from tests.unit._fill_verdicts import SAME, judged
from tests.unit._received_rows_table import HELD, NEW, Bench, bench
from tests.unit._stop_limit_rig import BOT, SYMBOL, Hands, hands
from tests.unit._unanswered_readers import _written
from tests.unit._unfinished_rig import ACCOUNT

__all__ = ["hands"]

STEP = module.EARLY_CHECK_SECONDS
DAY_ = "20261229"
type Then = dict[float, Callable[[], Any]]


class OverError(Exception):
    """볼 만큼 돌았다."""


async def rounds(
    ready: Bench,
    monkeypatch: pytest.MonkeyPatch,
    until: float,
    *,
    interval: float = 1800.0,
    then: Then | None = None,
    read: bool = True,
) -> list[float]:
    """그 시각까지 루프를 돌려, 대사가 돈 시각을 준다. 보유의 조회의 수와 같다.

    ``read`` 면 확인의 사이마다 물을 주문이 없는 읽은 폴이 하나씩 끝난다."""
    now, ran, events = 0.0, [], dict(then or {})
    polls = count(STEP / 2, STEP) if read else iter([float("inf")])
    polled = next(polls)
    start = clock.monotonic()

    async def sleep(seconds: float) -> None:
        nonlocal now, polled
        assert seconds > 0
        now += seconds
        while polled <= now:
            ready.desk.tracker.expiry_done(ACCOUNT, start + polled, 1e9)
            polled = next(polls)
        for at in sorted(at for at in events if at <= now):
            made = events.pop(at)()
            if isinstance(made, Awaitable):
                await made
        if now > until:
            raise OverError

    fake = SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError)
    monkeypatch.setattr(module, "asyncio", fake)
    scheduler = ready.scheduler(interval_seconds=interval)
    broker: Any = ready.desk.broker
    asked = broker.get_account_positions

    async def counted() -> Any:
        ran.append(now)
        return await asked()

    monkeypatch.setattr(broker, "get_account_positions", counted)
    with pytest.raises(OverError):
        await scheduler._loop()
    return ran


@pytest.fixture
async def ready(hands: Hands) -> Bench:
    """장부는 열 주이고 증권사가 세 주 많다. 번호 없는 체결로 쉬어 표지가 섰다."""
    made = await bench(hands)
    made.exchange.positions = {SYMBOL: HELD + 3}
    _doubt(made)
    await made.reconcile()
    assert len(made.desk.tracker.rests(ACCOUNT)) == 1
    return made


def _doubt(ready: Bench, symbol: str = SYMBOL) -> None:
    ready.desk.tracker.saw_nameless(ACCOUNT, DAY_, frozenset({symbol}))


def _clear(ready: Bench) -> None:
    ready.desk.tracker.drop_nameless(ACCOUNT, DAY_)


async def test_the_round_comes_forward_once_the_reasons_are_gone(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """까닭이 끝난 것을 본 뒤 읽은 폴이 하나 더 끝나면 돌고, 그 뒤는 온 주기다."""
    then: Then = {500.0: lambda: _clear(ready)}
    ran = await rounds(ready, monkeypatch, 5000.0, then=then)
    first = 10 * STEP
    assert ran == [first, first + 1800, first + 3600]
    assert (await ready.book())[0] == HELD + 3
    assert ready.desk.tracker.rests(ACCOUNT) == []


async def test_a_mark_that_stays_brings_at_most_one_more_round_a_period(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """열린 주문으로 설명돼 표지가 남으면 앞당긴 회의 다음은 온 주기를 기다린다. 조회와
    알림이 주기마다 많아야 하나 는다."""
    _clear(ready)
    await ready.order("buy")
    ready.heard.clear()
    ran = await rounds(ready, monkeypatch, 5000.0)
    assert ran == [120.0, 1920.0, 2040.0, 3840.0, 3960.0]
    titles = [getattr(event, "title", "") for event in ready.heard]
    assert titles.count("포지션 동기화 지연") == len(ran)


async def test_reasons_that_come_and_go_bring_at_most_one_more_round_a_period(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """표지가 내려가지 않고 까닭이 되풀이돼도 앞당긴 회가 이어서 둘이 되지 않는다.
    보유의 조회는 주기마다 많아야 하나 는다."""
    _clear(ready)
    await ready.order("buy")
    then: Then = {}
    for k in range(60):
        then[300.0 * k + 1] = lambda: _doubt(ready)
        then[300.0 * k + 90] = lambda: _clear(ready)
    ran = await rounds(ready, monkeypatch, 9000.0, then=then)
    gaps = [later - at for at, later in pairwise([0.0, *ran])]
    assert any(gap < 1800 for gap in gaps)
    assert all(max(pair) >= 1800 for pair in pairwise(gaps))
    assert len(ran) <= 2 * (9000 // 1800)
    assert len(ready.desk.tracker.rests(ACCOUNT)) == 1


async def _sending(ready: Bench) -> None:
    at: Any = SimpleNamespace(desk=ready.desk, order_id="")
    await _written(at, BOT, sent=False)


async def _lost(ready: Bench) -> None:
    at: Any = SimpleNamespace(desk=ready.desk, order_id="")
    await _written(at, BOT, sent=True)


async def _held(ready: Bench) -> None:
    odno = await ready.order("sell", "failed", symbol=NEW)
    record = await ready.desk.tracker.get(odno)
    assert record is not None
    ready.desk.tracker.hold_fill(record, UnfitFill("1", DAY_, "까닭", False))


async def _never_read(ready: Bench) -> None:
    ready.desk.tracker._read_at.clear()


async def _not_applied(ready: Bench) -> None:
    ready.desk.tracker.asking_history(ACCOUNT, DAY_)


async def _elsewhere(ready: Bench) -> None:
    _doubt(ready, NEW)


async def _nothing_rested(ready: Bench) -> None:
    ready.exchange.positions = {SYMBOL: HELD}
    await ready.reconcile()


@pytest.mark.parametrize(
    "beside",
    [_sending, _lost, _held, _never_read, _not_applied, _elsewhere, _nothing_rested],
)
async def test_the_round_does_not_come_forward(
    ready: Bench,
    monkeypatch: pytest.MonkeyPatch,
    beside: Callable[[Bench], Awaitable[None]],
) -> None:
    """계좌에 다른 까닭이 있거나, 읽은 폴이 없거나, 마지막 이력을 다 반영하지 못했거나,
    표지가 없으면 온 주기를 기다린다."""
    _clear(ready)
    await beside(ready)
    read = beside is not _never_read
    assert await rounds(ready, monkeypatch, 3700.0, read=read) == [1800.0, 3600.0]


async def test_the_round_waits_for_a_poll_that_began_after_the_reasons_ended(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """읽은 폴이 새로 끝나지 않으면 확인을 되풀이해도 앞당기지 않는다."""
    _clear(ready)
    assert await rounds(ready, monkeypatch, 1900.0, read=False) == [1800.0]


async def test_a_reason_that_comes_back_starts_the_wait_over(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """까닭이 다시 섰다가 끝나면, 다시 끝난 것을 본 뒤의 읽은 폴을 새로 기다린다."""
    then: Then = {
        1.0: lambda: _clear(ready),
        STEP + 1: lambda: _doubt(ready),
        2 * STEP + 1: lambda: _clear(ready),
    }
    ran = await rounds(ready, monkeypatch, 5 * STEP, then=then)
    assert ran == [4 * STEP]


@pytest.mark.parametrize("fails", ["또 쉼", "보유를 읽지 못함"])
async def test_an_early_round_that_judges_nothing_waits_the_whole_period(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    _clear(ready)
    broker: Any = ready.desk.broker
    real, asked = broker.get_account_positions, []

    async def once() -> Any:
        asked.append(1)
        if len(asked) == 1 and fails == "또 쉼":
            _doubt(ready)
        if len(asked) == 1 and fails != "또 쉼":
            raise RuntimeError("fake")
        return await real()

    monkeypatch.setattr(broker, "get_account_positions", once)
    then: Then = {3 * STEP: lambda: _clear(ready)}
    ran = await rounds(ready, monkeypatch, 2 * STEP + 1900.0, then=then)
    assert ran == [2 * STEP, 2 * STEP + 1800]
    assert ready.desk.tracker.rests(ACCOUNT) == []


ANSWERED = (5.0, 30.0, 55.0)
PHASES = (1.0, 20.0, 40.0, 58.0)
"답이 온 때와 폴의 자리(초). 폴은 그 자리부터 확인과 같은 간격으로 돈다."


@pytest.mark.parametrize("why", ["보내는 중", "그 봇의 모름", "지운 봇의 모름"])
async def test_the_early_round_comes_after_the_fill_is_applied(
    tmp_path: Path, why: str
) -> None:
    """까닭이 끝난 때와 폴의 자리가 어떻든 앞당긴 회 하나가 푼다. 표지가 있는 동안
    매수는 막히고, 표지는 장부가 증권사와 같아진 뒤에만 내려간다."""
    for i, (answered, phase) in enumerate(product(ANSWERED, PHASES)):
        made = Hands(tmp_path / f"{i}.db")
        with clock.use_clock(made.clock), pytest.MonkeyPatch.context() as patch:
            try:
                found = await _walked(made, patch, why, answered, phase)
            finally:
                for desk in made.opened:
                    await desk.shut()
        assert found == ([2 * STEP], 2 * STEP), (answered, phase)


async def _walked(
    made: Hands, patch: pytest.MonkeyPatch, why: str, answered: float, phase: float
) -> tuple[list[float], float]:
    """대사가 돈 때와, 표지가 내려간 것을 본 때."""
    ready = await bench(made)
    engine = ready.desk.engine
    engine._allow_unrecovered_buy_overlap_default = True
    ready.desk.treasury.get_synced_price = lambda _: (1000.0, None)  # type: ignore[method-assign]
    engine.add_account_rule(PositionSizeRule("r", {"max_position_amount": 1e9}))
    store, tracker = ready.desk.tracker.submissions, ready.desk.tracker
    at: Any = SimpleNamespace(desk=ready.desk, order_id="")
    owner = "gone" if why == "지운 봇의 모름" else BOT
    await _written(at, owner, sent=why != "보내는 중")
    ready.exchange.positions = {SYMBOL: HELD + 3}
    await ready.reconcile()
    cleared: list[float] = []

    async def end() -> None:
        if why != "보내는 중":
            await store.end([at.order_id], "2026-12-29T01:00:00")
            return
        await store.close(at.order_id, alive=False, number=None)
        ready.exchange.fill(3.0, odno=await ready.order("buy"))

    async def poll() -> None:
        made.clock.advance(STEP)
        await ready.poll()

    def look(now: float) -> Callable[[], Awaitable[None]]:
        async def looked() -> None:
            marked = bool(tracker.rests(ACCOUNT))
            passed = await judged(ready.desk, SAME) == ""
            assert passed is not marked, now
            if not marked:
                assert (await ready.book())[0] == HELD + 3
                cleared.append(now)

        return looked

    then: Then = {answered: end}
    then |= {phase + STEP * k: poll for k in range(6)}
    then |= {STEP * k + 0.5: look(STEP * k) for k in range(1, 6)}
    ran = await rounds(ready, patch, 5 * STEP, then=then, read=False)
    return ran, cleared[0]


@pytest.mark.parametrize("interval", [0.05, 30.0, STEP])
async def test_a_short_period_is_slept_at_once(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, interval: float
) -> None:
    _clear(ready)
    ran = await rounds(ready, monkeypatch, interval * 3.5, interval=interval)
    assert ran == pytest.approx([interval, 2 * interval, 3 * interval])


async def test_a_period_that_is_not_a_multiple_is_kept(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _nothing_rested(ready)
    assert await rounds(ready, monkeypatch, 310.0, interval=150.0) == [150.0, 300.0]
