"""보낼 준비에서 기다리는 사이의 정지를 고치기 전과 나란히 견준다 (#3963).

기다리지 않는 준비의 칸은 고치기 전과 글자까지 같다. 기다린 준비의 칸은 이름을 적은
매수만 다르고, 매도는 한 칸도 다르지 않다. 기다린 칸의 준비와 보내기는 실제 해외
어댑터가 한다.
"""

from __future__ import annotations

import asyncio
import json
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import TradingMode
from ante.broker.exceptions import BrokerError
from ante.broker.stop_limit_watch import StopLimitWatch, WatchedPoll
from ante.eventbus.events import OrderFailedEvent, OrderSubmittedEvent
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._ending_rig import BOT, KINDS, NEW, SIDES, ends
from tests.unit._prepare_windows import AT, before, cells, place_overseas, windows
from tests.unit._send_failure_cells import Wired
from tests.unit._stop_limit_rig import STOP, Desk, desk, hands, signal
from tests.unit._stop_windows import Held
from tests.unit.kis_overseas_adapter_kit import LIVE, ORDER_PATH
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.kis_overseas_wire import Reply

__all__ = ["desk", "hands"]

BEFORE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "prepare_windows_before.json"
)
STOPPED = "안 나감 bot_stopped"

REFUSED = {
    f"{at}/{during}/fill/buy/listing"
    for at, during in [
        *product(
            ("stopping:cancel", "stopping:reclaim"),
            ("none", "still", "stop", "start", "stop_start", "suspend_resume"),
        ),
        *product(("stopped",), ("stop", "start", "stop_start", "suspend_resume")),
    ]
}
"준비가 기다린 사이에 봇의 때가 달라져 거부되는 매수."


def _before() -> dict[str, str]:
    found = json.loads(BEFORE.read_text(encoding="utf-8"))
    assert found.keys() == set(cells("connect"))
    return dict(found)


@pytest.mark.parametrize("at", AT)
async def test_an_order_that_did_not_wait_ends_as_before(
    tmp_path: Path, at: str
) -> None:
    chosen = [cell for cell in cells("connect") if cell.startswith(f"{at}/")]
    known = _before()
    assert await windows(tmp_path, chosen) == {cell: known[cell] for cell in chosen}


@pytest.mark.parametrize("at", AT)
async def test_only_the_named_buys_that_waited_differ_from_before(
    tmp_path: Path, at: str
) -> None:
    chosen = [cell for cell in cells() if cell.startswith(f"{at}/")]
    known = _before()
    now = await windows(tmp_path, chosen)
    assert now == {
        cell: STOPPED if cell in REFUSED else known[before(cell)] for cell in chosen
    }
    for cell, ended in now.items():
        _, during, entry, side, _ = cell.split("/")
        blocked = during in ("suspend", "halt", "delete", "cut")
        if side == "buy" and during not in ("none", "start"):
            assert ended != "나감", cell
        if side == "sell" and entry != "step" and not blocked:
            assert ended == "나감", cell
        if blocked:
            assert ended != "나감", cell
        assert "예약" not in ended and "기록" not in ended, cell


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    ("reply", "code", "sent"),
    [
        (Reply(error=TimeoutError()), "order_outcome_unknown", 1),
        (Reply(error=ConnectionResetError()), "order_outcome_unknown", 1),
        (Reply.of({"rt_cd": "1", "msg_cd": "APBK0013"}), "order_outcome_unknown", 1),
        (Reply.of({"rt_cd": "0", "output": {}}), "order_outcome_unknown", 1),
        (Reply(status=503), "order_outcome_unknown", 1),
        (Reply.of({"rt_cd": "1", "msg_cd": "APBK0919"}), "APBK0919", 1),
        (Reply.of({"rt_cd": "1", "msg_cd": "EGW00201"}), "EGW00201", 4),
    ],
    ids=["timeout", "reset", "two-signals", "no-number", "503", "refused", "limit"],
)
async def test_only_an_unknown_overseas_order_leaves_its_record(
    desk: Desk, side: str, reply: Reply, code: str, sent: int
) -> None:
    """미상의 주문은 제출의 기록과 알림이 남고, 거부와 끝까지 한도인 주문은 지워진다."""
    if side == "sell":
        await desk.hold()
    wallet = Wallet()
    place_overseas(desk, wallet)
    wallet.wire.replies[f"{LIVE}{ORDER_PATH}"] = reply
    wallet.adapter._retry_handler._backoff_base = 0.0
    await desk.give(signal("limit", side, 1.0))
    assert desk.codes() == [code]
    assert [m for m, _, _ in wallet.wire.calls].count("POST") == sent
    rows = await desk.db.fetch_all("SELECT * FROM order_submissions")
    unknown = code == "order_outcome_unknown"
    assert len(rows) == int(unknown)
    assert desk.titles() == (["주문 접수 여부 미상"] if unknown else [])


async def test_an_order_limited_to_the_end_fails_and_leaves_no_record(
    desk: Desk,
) -> None:
    """끝까지 한도인 주문은 실패로 끝나고 추적과 제출의 기록이 남지 않는다."""
    wallet = Wallet()
    place_overseas(desk, wallet)
    limited = Reply.of({"rt_cd": "1", "msg_cd": "EGW00201"})
    wallet.wire.replies[f"{LIVE}{ORDER_PATH}"] = limited
    wallet.adapter._retry_handler._backoff_base = 0.0
    for given in (1, 2):
        await desk.give(signal("limit", quantity=1.0))
        assert desk.codes() == ["EGW00201"] * given
        assert [m for m, _, _ in wallet.wire.calls].count("POST") == 4 * given
        for table in ("order_tracker", "order_submissions"):
            assert await desk.db.fetch_all(f"SELECT * FROM {table}") == [], table
        assert (desk.reserved(), desk.titles()) == ({}, [])


async def test_the_overseas_order_is_tracked_by_its_number(desk: Desk) -> None:
    """나간 주문은 받은 번호로 추적되고, 정수가 아닌 수량은 요청 없이 실패한다."""
    bodies = place_overseas(desk, Wallet())
    await desk.give(signal("limit", quantity=2.0))
    [submitted] = desk.seen[OrderSubmittedEvent]
    [tracked] = await desk.open_orders()
    assert submitted.broker_order_id == tracked.broker_order_id
    assert [(b["ORD_QTY"], b["OVRS_ORD_UNPR"]) for b in bodies] == [("2", "1000")]
    await desk.give(signal("limit", quantity=0.5))
    [failed] = desk.seen[OrderFailedEvent]
    assert (failed.error_code, len(bodies)) == ("", 1)
    assert "양의 정수" in failed.error_message


@pytest.mark.parametrize("kind", ["limit", "stop_limit"])
async def test_an_overseas_limit_is_not_watched_as_a_stop_limit(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """감시의 폴마다의 재료가 0이다. 대조군은 국내 어댑터가 낸 스톱지정가다(#3858)."""
    polls: list[WatchedPoll] = []
    judge = StopLimitWatch.judge

    def noted(watch: Any, poll: WatchedPoll, unknown: Any) -> None:
        polls.append(poll)
        judge(watch, poll, unknown)

    monkeypatch.setattr(StopLimitWatch, "judge", noted)
    await desk.hold()
    polls.clear()
    if kind == "limit":
        bodies = place_overseas(desk, Wallet())
    stop = {"stop_price": STOP} if kind == "stop_limit" else {}
    await desk.give(signal(kind, "sell", 2.0, **stop))
    assert kind == "stop_limit" or len(bodies) == 1
    [tracked] = await desk.open_orders()
    assert tracked.order_type == kind
    await desk.poll()
    desk.exchange.fill(1.0)
    await desk.poll()
    assert len(polls) == 2
    watched = int(kind == "stop_limit")
    assert [(len(p.targets), len(p.rows)) for p in polls] == [
        (watched, 2 * watched)
    ] * 2


def test_the_named_cells_are_real_buys() -> None:
    assert REFUSED <= set(cells())
    assert {cell.split("/")[3] for cell in REFUSED} == {"buy"}


async def _waits(symbol: str, side: str) -> bool:
    return True


async def test_a_waiting_buy_of_a_fresh_or_stopped_bot_goes_out(desk: Desk) -> None:
    """시작 직후의 스텝과, 정지가 끝난 뒤의 후속 매수는 준비가 기다려도 나간다."""
    desk.broker.prepare_order = _waits
    await desk.enter("step", signal("limit", quantity=1.0))
    await desk.stop()
    await desk.enter("fill", signal("limit", quantity=1.0))
    assert desk.manager is not None
    starting = desk.manager.start_bot(BOT)
    desk.script.signals = [signal("limit", quantity=1.0)]
    desk.script.step.set()
    await starting
    await desk.step()
    assert len(desk.seen[OrderSubmittedEvent]) == 3
    assert desk.codes() == []


async def test_the_first_buy_of_a_restarted_bot_goes_out_before_the_start_ends(
    desk: Desk,
) -> None:
    """시작의 처리가 끝나기 앞에 받은 새 실행의 첫 매수는 준비가 기다려도 나간다."""
    manager: Any = desk.manager
    await desk.stop()
    supervisor = manager._supervisors[BOT]
    held, ending, dispatch = Held(), Held(), supervisor._dispatch

    async def slow(effects: Any) -> None:
        await dispatch(effects)
        await ending.gate.wait()

    supervisor._dispatch = slow
    desk.broker.prepare_order = held.before(_waits)
    desk.script.signals = [signal("limit", quantity=1.0)]
    desk.script.step.set()
    handled = supervisor.handled
    starting = asyncio.ensure_future(manager.start_bot(BOT))
    try:
        await until(held.reached.is_set, "첫 매수의 준비")
        assert supervisor.handled == handled
        ending.gate.set()
        await until(lambda: supervisor.handled > handled, "시작의 처리의 끝")
    finally:
        ending.gate.set()
        held.gate.set()
    await starting
    await until(lambda: desk.seen[OrderSubmittedEvent] or desk.codes(), "주문의 끝")
    assert desk.codes() == [] and len(desk.seen[OrderSubmittedEvent]) == 1


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_run_that_failed_and_restarted_refuses_only_the_buy(
    desk: Desk, side: str
) -> None:
    """준비를 기다리는 사이에 실행이 실패하고 스스로 다시 시작했으면 때가 다르다."""
    if side == "sell":
        await desk.hold()
    desk.bot.config.auto_restart = True
    run, held = desk.bot._run, Held()
    desk.broker.prepare_order = held.before(_waits)
    desk.script.signals = [signal("limit", side, 1.0)]
    asked = asyncio.ensure_future(desk.bot.on_order_filled(desk.a_fill()))
    try:
        await until(held.reached.is_set, "준비")
        desk.script.boom = True
        desk.script.step.set()
        await until(lambda: run.orders_closed, "실행의 실패")
        desk.script.boom = False
        cooldown = desk.bot.config.restart_cooldown_seconds
        await until(lambda: desk.parked.live(cooldown) > 0, "재시작의 대기")
        desk.parked.fire(cooldown)
        await until(lambda: desk.bot._run is not run, "다시 시작")
    finally:
        held.gate.set()
    await asked
    await hooks_done(desk.bot)
    assert desk.codes() == (["bot_stopped"] if side == "buy" else [])
    assert len(desk.seen[OrderSubmittedEvent]) == (0 if side == "buy" else 1)
    assert desk.reserved() == {}


@pytest.mark.parametrize("how", ["stop", "suspend", "delete"])
async def test_a_stop_does_not_wait_for_the_second_query(desk: Desk, how: str) -> None:
    """늦게 합류한 매도가 새 조회를 기다리는 동안에도 정지는 끝난다."""
    await desk.hold()
    wallet = Wallet([holding_row("KO")], listed=False)
    seas: Any = wallet.adapter
    first, second, real = Held(), Held(), seas._balance
    queries: list[str] = []

    async def balance(code: str, **given: Any) -> Any:
        queries.append(code)
        held = first if len(queries) == 1 else second
        return await held.before(real)(code, **given)

    async def prepare_order(symbol: str, side: str) -> bool:
        return bool(await seas.prepare_order("AAPL", side))

    seas._balance = balance
    desk.broker.prepare_order = prepare_order
    other = asyncio.ensure_future(seas.prepare_order("KO", "sell"))
    manager: Any = desk.manager
    try:
        await until(first.reached.is_set, "앞의 조회")
        desk.script.signals = [signal("limit", "sell", 1.0)]
        asked = asyncio.ensure_future(desk.bot.on_order_filled(desk.a_fill()))
        await until(lambda: desk.script.signals == [], "매도의 시그널")
        for _ in range(20):
            await asyncio.sleep(0.001)
        first.gate.set()
        await until(second.reached.is_set, "새 조회")
        wallet.rows.append(holding_row("AAPL"))
        if how == "suspend":
            await desk.suspend()
        else:
            stop = manager.stop_bot if how == "stop" else manager.delete_bot
            await asyncio.wait_for(stop(BOT), 5.0)
        assert not seas._asking[1].done()
    finally:
        first.gate.set()
        second.gate.set()
    await asyncio.gather(asked, other)
    await hooks_done(desk.bot)
    out = len(desk.seen[OrderSubmittedEvent])
    assert (out, len(queries)) == (1 if how == "stop" else 0, 2)


async def test_the_moment_is_read_without_a_wait(desk: Desk) -> None:
    """봇의 때는 메모리만 읽고, 정지를 받은 순간부터 다르다."""
    manager: Any = desk.manager
    seen = manager.moment(BOT)
    assert seen == manager.moment(BOT) and not manager.refuses(BOT, "submit", seen)
    stopping = manager.stop_bot(BOT)
    assert manager.moment(BOT) == seen
    await stopping
    assert manager.refuses(BOT, "submit", seen)
    assert not manager.refuses(BOT, "modify", seen)
    after = manager.moment(BOT)
    assert after.run is None and not manager.refuses(BOT, "submit", after)
    assert manager.moment("other") is None


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_a_failed_preparation_is_a_plain_failure(
    desk: Desk, side: str, caplog: pytest.LogCaptureFixture
) -> None:
    """요청도 제출의 기록도 없이 끝나고 예약이 풀린다. 오류 로그와 알림은 없다."""

    async def fails(symbol: str, side: str) -> bool:
        raise BrokerError("거래소를 찾지 못함")

    if side == "sell":
        await desk.hold()
    desk.broker.prepare_order = fails
    sent = len(desk.exchange.sent)
    await desk.give(signal("limit", side, 1.0))
    [failed] = desk.seen[OrderFailedEvent]
    assert (failed.error_code, failed.error_message) == (
        "order_not_prepared",
        "거래소를 찾지 못함",
    )
    assert len(desk.exchange.sent) == sent
    assert (desk.reserved(), desk.titles()) == ({}, [])
    assert await desk.db.fetch_all("SELECT * FROM order_submissions") == []
    assert [r for r in caplog.records if r.levelname == "ERROR"] == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("side", SIDES)
async def test_a_failed_preparation_ends_like_a_failure_before_sending(
    tmp_path: Path, kind: str, side: str
) -> None:
    """어댑터가 보내기 전에 실패한 주문과 까닭의 글과 코드만 다르다(#3945)."""

    async def fails(symbol: str, side: str) -> bool:
        raise BrokerError("거래소를 찾지 못함")

    async with ends(tmp_path / "ledger.db") as made:
        wired = Wired(made)
        event = await made.ready(NEW, kind, side)
        wired.fresh()
        wired.at("outside", wired.broken["timeout"])
        unsent = await made.publish(NEW, event)
        event = await made.ready(NEW, kind, side)
        wired.fresh()
        made.desk.broker.prepare_order = fails
        unprepared = await made.publish(NEW, event)
    for seen, code in ((unsent, ""), (unprepared, "order_not_prepared")):
        [failed] = seen.ends
        assert failed.error_code == code
        assert (seen.sent, seen.submission, seen.reserved) == (0, None, 0.0)
        assert (seen.tracked, seen.pending, seen.cancelled) == ("", [], False)
        assert seen.statuses == ["failed"]
    assert unprepared.titles == unsent.titles
    assert unprepared.rows == unsent.rows


@pytest.mark.parametrize("mode", [TradingMode.VIRTUAL, TradingMode.LIVE])
async def test_only_a_live_account_prepares(tmp_path: Path, mode: TradingMode) -> None:
    """실전이 아닌 계좌의 새 주문은 준비의 앞에서 끝난다."""
    asked: list[str] = []

    async def prepare_order(symbol: str, side: str) -> bool:
        asked.append(side)
        return False

    async with ends(tmp_path / "ledger.db") as made:
        for kind, side in product(KINDS, SIDES):
            event = await made.ready(NEW, kind, side)
            made.desk.broker.prepare_order = prepare_order
            made.accounts.over = {"trading_mode": mode}
            asked.clear()
            seen = await made.publish(NEW, event)
            live = mode is TradingMode.LIVE
            assert (asked, seen.sent) == ([side] if live else [], int(live))
