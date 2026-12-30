"""멈춘 봇의 표지가 있는 동안 주기 대사는 앞당겨 돌지 않는다 (#3945 PR 3c-1).

다시 띄운 뒤의 표지는 봇이 멈춘 채 선다. 멈춘 봇의 대사는 다른 수량을 고치지 않아
그것을 남기므로,
앞당긴 회를 그때 쓰면 봇을 다시 실행한 뒤 온 주기를 막는다. 「세 확인 안」은 확인의
사이마다 읽은 폴이 하나씩 끝날 때의 말이다.
"""

from __future__ import annotations

import pytest

from ante.core import clock
from tests.unit._received_rows_table import HELD, Bench
from tests.unit._stop_limit_rig import SYMBOL, hands
from tests.unit._unfinished_rig import ACCOUNT
from tests.unit.test_rested_early import STEP, Then, _clear, ready, rounds

__all__ = ["hands", "ready"]


@pytest.mark.parametrize("started", [90.0, 700.0, 1700.0])
async def test_the_round_comes_forward_after_the_bot_is_started(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, started: float
) -> None:
    """봇을 실행한 뒤의 확인과 읽은 폴 하나의 뒤에 돌아 푼다. 온 주기가 아니다."""
    ready.bots = "stopped"
    _clear(ready)

    def start() -> None:
        ready.bots = "running"

    then: Then = {started: start}
    ran = await rounds(ready, monkeypatch, started + 3 * STEP, then=then)
    assert started < ran[0] <= min(started + 3 * STEP, 1800.0)
    assert (await ready.book())[0] == HELD + 3
    assert ready.desk.tracker.rests(ACCOUNT) == []


@pytest.mark.parametrize(("polled", "freed"), [(1000.0, 1020.0), (None, 1800.0)])
async def test_a_late_poll_frees_the_mark_as_late(
    ready: Bench, monkeypatch: pytest.MonkeyPatch, polled: float | None, freed: float
) -> None:
    """폴이 늦거나 실패하면 그만큼 늦게 풀리고, 읽은 폴이 오지 않으면 다음 주기다."""
    ready.bots = "stopped"
    _clear(ready)

    def start() -> None:
        ready.bots = "running"

    def read() -> None:
        began = clock.monotonic() + 1.0
        ready.desk.tracker.expiry_done(ACCOUNT, began, 1e9)

    then: Then = {700.0: start}
    if polled is not None:
        then[polled] = read
    assert await rounds(ready, monkeypatch, 1900.0, then=then, read=False) == [freed]
    assert ready.desk.tracker.rests(ACCOUNT) == []


async def test_a_mark_kept_on_an_equal_holding_is_freed_after_the_start(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """멈춘 동안 까닭이 선 채 수량이 같아져 남은 표지도, 까닭이 끝나고 봇을 실행한 뒤
    세 확인 안에 풀린다."""
    ready.bots = "stopped"
    ready.exchange.positions = {SYMBOL: HELD}
    await ready.reconcile()
    assert len(ready.desk.tracker.rests(ACCOUNT)) == 1
    _clear(ready)

    def start() -> None:
        ready.bots = "running"

    ran = await rounds(ready, monkeypatch, 700 + 3 * STEP, then={700.0: start})
    assert len(ran) == 1 and 700 < ran[0] <= 700 + 3 * STEP
    assert ready.desk.tracker.rests(ACCOUNT) == []


async def test_a_stopped_bot_brings_no_early_round(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready.bots = "stopped"
    _clear(ready)
    assert await rounds(ready, monkeypatch, 3700.0) == [1800.0, 3600.0]
    assert len(ready.desk.tracker.rests(ACCOUNT)) == 1


async def test_a_running_bot_of_another_account_does_not_count(
    ready: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready.bots = "stopped"
    _clear(ready)
    listed = ready._listed
    other = {"bot_id": "x", "account_id": "other", "status": "running"}
    monkeypatch.setattr(ready, "_listed", lambda: [*listed(), other])
    assert await rounds(ready, monkeypatch, 1900.0) == [1800.0]
