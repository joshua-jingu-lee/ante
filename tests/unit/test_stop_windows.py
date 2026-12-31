"""보내기 앞에서 기다리는 사이에 봇이 멈추면 매수는 나가지 않고 매도는 나간다 (#2998).

적기가 더한 기다림이 정지 뒤에 주인 없이 열리는 매수를 늘리지 않는다. 매도는 정지가
막지 않으므로(손절) 적는 동안의 창에서는 나간다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from ante.eventbus.events import OrderFailedEvent
from tests.unit._async_test_utils import until
from tests.unit._ending_rig import BOT, STOP
from tests.unit._stop_limit_rig import Desk, an_external_signal, desk, hands, signal
from tests.unit._stop_windows import HOWS, WAITING, Held, cells, window, windows

__all__ = ["desk", "hands"]

BEFORE = Path(__file__).resolve().parents[1] / "fixtures" / "stop_windows_before.json"
OUT, NOT_OUT = "열린 채 남음", "나가지 않음"
LOOSE = ("fill", "external")
"정지가 끊지 않는 길."


def _expected(cell: str, before: str) -> str:
    """고치기 전과 다른 칸: 매수는 덜 나가고, 매도는 적는 동안에도 나간다."""
    how, entry, place, side, _ = cell.split("/")
    if side == "buy" and place in WAITING:
        return NOT_OUT
    if before:
        return before
    return OUT if (how, entry in LOOSE) == ("stop", True) else NOT_OUT


@pytest.mark.parametrize("how", HOWS)
async def test_the_wait_before_a_submit_lets_no_buy_out_after_a_stop(
    tmp_path: Path, how: str
) -> None:
    before = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert before.keys() == set(cells())
    chosen = [cell for cell in cells() if cell.startswith(f"{how}/")]
    now = await windows(tmp_path, chosen)
    assert now == {cell: _expected(cell, before[cell]) for cell in chosen}
    more = [c for c in chosen if now[c] == OUT and before[c] != OUT]
    assert [c for c in more if "/buy/" in c] == []
    less = [c for c in chosen if now[c] != OUT and before[c] == OUT]
    assert [c for c in less if "/sell/" in c] == []


@pytest.mark.parametrize("place", ["broker", "record"])
async def test_a_buy_stopped_while_it_waits_ends_and_leaves_nothing(
    desk: Desk, place: str
) -> None:
    """실패로 끝나고 예약이 풀리며 제출의 행이 없다. 다시 시작한 봇의 매수는 나간다."""
    assert await window(desk, f"stop/fill/{place}/buy/limit") == NOT_OUT
    [failed] = desk.seen[OrderFailedEvent]
    assert (failed.error_code, failed.error_message) == ("bot_stopped", "bot_stopped")
    assert desk.titles() == ["봇 중지"]
    assert desk.reserved() == {}
    assert await desk.db.fetch_all("SELECT * FROM order_submissions") == []
    assert desk.manager is not None
    assert desk.manager.running(BOT) is None


@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
async def test_an_open_sell_tracked_when_the_cleanup_starts_is_cancelled(
    desk: Desk, kind: str
) -> None:
    """정리가 시작할 때 추적된 열린 매도는 그 정지가 취소한다."""
    await desk.hold()
    sending, reading = Held(), Held()
    gateway, tracker = desk.gateway, desk.tracker
    gateway._get_broker = sending.before(gateway._get_broker)  # type: ignore[method-assign]
    over = {"stop_price": STOP} if kind == "stop_limit" else {}
    desk.script.signals = [signal(kind, "sell", 1.0, **over)]
    asked = asyncio.ensure_future(desk.bot.on_external_signal(an_external_signal()))
    await until(sending.reached.is_set, "보내기의 앞")
    tracker.get_open_orders = reading.before(  # type: ignore[method-assign]
        tracker.get_open_orders
    )
    assert desk.manager is not None
    before = len(desk.exchange.orders)
    stopping = asyncio.ensure_future(desk.manager.stop_bot(BOT))
    try:
        await until(reading.reached.is_set, "정지의 조회의 앞")
        assert len(desk.exchange.orders) == before
        sending.gate.set()
        await asyncio.wait_for(asked, 30.0)
    finally:
        sending.gate.set()
        reading.gate.set()
    await asyncio.wait_for(stopping, 30.0)
    [order] = list(desk.exchange.orders.values())[before:]
    assert not order.open


async def test_a_run_that_failed_and_will_restart_is_not_stopped(desk: Desk) -> None:
    """실패한 실행의 재시작 대기는 정지가 아니다. 그때 멈추면 정지다."""
    manager = desk.manager
    assert manager is not None
    desk.bot.config.auto_restart = True
    run = manager.running(BOT)
    desk.script.boom = True
    await until(
        lambda: desk.bot._run.orders_closed,
        "실행의 실패",
        each=desk.script.step.set,
    )
    await asyncio.sleep(0.01)
    assert run is not None and not manager.refuses(BOT, "submit", run)
    await desk.stop()
    assert manager.refuses(BOT, "submit", run)


async def test_only_a_run_closed_by_a_stop_is_stopped(desk: Desk) -> None:
    """실행의 실패가 닫은 관문은 정지가 아니다. 그 뒤의 정지는 정지다."""
    manager = desk.manager
    assert manager is not None
    run = manager.running(BOT)
    assert run is not None and not manager.refuses(BOT, "submit", run)
    desk.bot._run.close_gate()
    assert manager.running(BOT) is run and not manager.refuses(BOT, "submit", run)
    await desk.stop()
    assert manager.running(BOT) is None
    assert manager.refuses(BOT, "submit", run) and not manager.refuses(BOT, "submit")
    assert not manager.refuses(BOT, "modify", run)
