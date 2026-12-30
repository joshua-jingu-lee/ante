"""미룬 종목만 남으면 주기 대사가 한 번 앞당겨 돈다 (#4000 PR 3b의 W4).

스펙 trade/03-07 「대사가 미룬 종목의 표지」의 앞당긴 대사. 루프의 잠만 가짜이고, 잠이
끝날 때마다 그만큼의 시각에 적어 둔 일을 한다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

import ante.bot.reconcile_scheduler as module
from ante.core.fill_report import UnfitFill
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
) -> list[float]:
    """그 시각까지 루프를 돌려, 대사가 돈 시각을 준다. 보유의 조회의 수와 같다."""
    now, ran, events = 0.0, [], dict(then or {})

    async def sleep(seconds: float) -> None:
        nonlocal now
        assert seconds > 0
        now += seconds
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
    """까닭이 끝난 뒤의 첫 확인에서 돌고, 표지가 내려가면 그 뒤는 온 주기다."""
    then: Then = {500.0: lambda: _clear(ready)}
    ran = await rounds(ready, monkeypatch, 5000.0, then=then)
    first = 9 * STEP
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
    assert ran == [STEP, STEP + 1800, 2 * STEP + 1800, 2 * STEP + 3600, 3 * STEP + 3600]
    titles = [getattr(event, "title", "") for event in ready.heard]
    assert titles.count("포지션 동기화 지연") == len(ran)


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
    assert await rounds(ready, monkeypatch, 3700.0) == [1800.0, 3600.0]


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
    then: Then = {2 * STEP: lambda: _clear(ready)}
    ran = await rounds(ready, monkeypatch, STEP + 1900.0, then=then)
    assert ran == [STEP, STEP + 1800]
    assert ready.desk.tracker.rests(ACCOUNT) == []


@pytest.mark.parametrize("applied_first", [False, True])
async def test_an_early_round_before_the_fill_is_applied_waits_the_whole_period(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, applied_first: bool
) -> None:
    """앞당긴 회가 그 체결의 반영보다 먼저 돌면 차이가 열린 자기 주문으로 설명돼
    표지가 남고, 다음 주기의 대사가 내린다."""
    _clear(ready)
    odno = await ready.order("buy")
    ready.exchange.fill(3.0, odno=odno)
    polled = STEP / 2 if applied_first else STEP * 1.5
    then: Then = {polled: ready.poll}
    ran = await rounds(ready, monkeypatch, STEP + 1900.0, then=then)
    assert ran == [STEP, STEP + 1800]
    assert (await ready.book())[0] == HELD + 3
    assert ready.desk.tracker.rests(ACCOUNT) == []


async def test_the_mark_stays_between_the_early_round_and_the_next(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear(ready)
    odno = await ready.order("buy")
    ready.exchange.fill(3.0, odno=odno)
    then: Then = {STEP * 1.5: ready.poll}
    ran = await rounds(ready, monkeypatch, STEP + 1700.0, then=then)
    assert (ran, (await ready.book())[0]) == ([STEP], HELD + 3)
    assert len(ready.desk.tracker.rests(ACCOUNT)) == 1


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
