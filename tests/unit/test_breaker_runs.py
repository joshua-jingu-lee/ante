"""붙이기가 더한 조회는 차단기를 고치기 전과 다르게 하지 않는다 (#3945, 스펙 18 6.2절).

틀은 ``_breaker_runs.py`` 다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from ante.broker.fill_scheduler import FillReconcileScheduler, _FallbackVerifyEntry
from ante.core import clock
from tests.unit._attach_ends import FAKES
from tests.unit._attach_table import ALONE, OPEN, arrive, place_lost
from tests.unit._breaker_runs import CELLS, table, unpacked
from tests.unit._revive_table import ledger
from tests.unit._stop_limit_rig import ACCOUNT, KST
from tests.unit._unanswered_rig import World
from tests.unit._unseen_ends import SHAPES

BEFORE = Path(__file__).resolve().parents[1] / "fixtures/breaker_runs_before.json"


@pytest.fixture
async def at(tmp_path: Path) -> AsyncIterator[World]:
    async with ledger(tmp_path, "one") as made:
        yield made


@pytest.mark.parametrize("shape", [*SHAPES, *FAKES])
async def test_lost_buys_are_blocked_as_before(tmp_path: Path, shape: str) -> None:
    """나간 매수, 폴마다의 차단기의 답, 끝의 매도와 정지의 취소가 칸마다 같다."""
    before = unpacked(json.loads(BEFORE.read_text(encoding="utf-8")))
    cells = [cell for cell in CELLS if cell.startswith(f"{shape} / ")]
    now = await table(tmp_path, cells)
    assert {c: now[c] for c in cells if now[c] != before[c]} == {}
    assert any("." in now[c]["out"] for c in cells)


@pytest.mark.parametrize("down", [False, True], ids=["성공", "실패"])
async def test_the_added_query_leaves_the_count_alone(at: World, down: bool) -> None:
    await place_lost(at, ALONE, "limit", "buy")
    breaker = at.desk.broker.circuit_breaker
    breaker.record_failure()
    count, asked = breaker.failure_count, len(at.exchange.asked)
    at.exchange.down = down  # type: ignore[attr-defined]
    await at.poll()
    assert len(at.exchange.asked) > asked
    assert breaker.failure_count == count


async def test_after_a_restart_an_attached_order_is_polled_like_any_other(
    at: World,
) -> None:
    """다시 띄운 뒤에는 처음부터 추적된 주문과 같다."""
    await place_lost(at, ALONE, "limit", "buy")
    arrive(at, ALONE, OPEN)
    await at.poll()
    assert await at.desk.tracker.get_open_orders(ACCOUNT)
    counts = []
    for restarted in (False, True):
        if restarted:
            await at.reboot()
            await at.poll()
        breaker = at.desk.broker.circuit_breaker
        breaker.record_success()
        breaker.record_failure()
        await at.poll()
        counts.append(breaker.failure_count)
    assert counts == [1, 0]


@pytest.mark.parametrize("why", ["그대로", "다시 만든 폴러", "견줄 체결"])
async def test_only_a_poll_that_was_there_before_clears_the_count(
    at: World, why: str
) -> None:
    """설정을 다시 읽어 폴러를 새로 만들어도 붙인 주문을 잊지 않는다.

    보유에서 채운 체결을 견주는 폴은 고치기 전에도 있어 성공을 적는다."""
    await place_lost(at, ALONE, "limit", "buy")
    arrive(at, ALONE, OPEN)
    await at.poll()
    desk = at.desk
    if why == "다시 만든 폴러":
        desk.poller = FillReconcileScheduler(
            broker=desk.broker,
            order_tracker=desk.tracker,
            fill_applier=desk.poller._applier,
            account_id=ACCOUNT,
            previous=desk.poller,
        )
    elif why == "견줄 체결":
        today = clock.now(KST).strftime("%Y%m%d")
        desk.poller._fallback_verify["77"] = _FallbackVerifyEntry(1.0, today)
    breaker = desk.broker.circuit_breaker
    breaker.record_success()
    breaker.record_failure()
    asked = len(at.exchange.asked)
    await at.poll()
    assert len(at.exchange.asked) > asked
    assert breaker.failure_count == (0 if why == "견줄 체결" else 1)
