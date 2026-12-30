"""스톱지정가의 감시가 체결의 폴을 막지 않는 것과 그 한계 (#3858, 스펙 18 §6.4)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.exceptions import IncompleteListError
from ante.broker.kis import DEFAULT_MAX_PAGINATION_PAGES
from ante.broker.mock import FillMode, MockBrokerAdapter
from ante.broker.stop_limit_watch import HELD_MAX, StopLimitWatch
from ante.eventbus.events import NotificationEvent
from ante.notification.service import NotificationService
from ante.trade.order_tracker import OrderStatus
from tests.unit._kis_wire import Wire, adapter
from tests.unit._stop_limit_bench import (
    ENDED,
    MISSING,
    PRICE,
    SYMBOL,
    TODAY,
    UNKNOWN,
    YESTERDAY,
    Alerts,
    Bench,
    Raw,
    bench,
    filled,
    own,
    stranger,
    told,
)
from tests.unit._unfit_rig import UNREAD

__all__ = ["bench"]

REJECTED = own(rjct_qty="4")
LINKED = stranger(orgn_odno="1")
FAILED = "스톱지정가의 감시 실패"

ALERTS: dict[str, tuple[str, list[list[Raw]]]] = {
    "unknown": (UNKNOWN, [[own(), LINKED]]),
    "price": (PRICE, [[own(stpm_cndt_pric="")]]),
    "missing": (MISSING, [[], [], []]),
    "rejected": (ENDED, [[REJECTED]]),
    "overlap": (ENDED, [[own(rjct_qty="4", stpm_cndt_pric="")]]),
    "cancelled": (ENDED, [[own(cncl_yn="Y")], [own(cncl_yn="Y")]]),
}
"알림마다 그것이 처음 나는 폴까지의 이력."


# ── 체결의 반영을 막지 않는다 ──


@pytest.mark.parametrize("broken", ["suspects", "judge", "remember"])
async def test_a_failing_watch_changes_nothing_else(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
) -> None:
    def boom(*args: Any) -> Any:
        raise RuntimeError("fake")

    monkeypatch.setattr(StopLimitWatch, broken, boom)
    stop = await bench.order(side="buy")
    old = await bench.order("0000000005", order_type="limit", submitted_date=YESTERDAY)
    bench.broker.raw = [filled(sll_buy_dvsn_cd="02", stpm_cndt_pric="")]

    result = await bench.scheduler.catch_up_once()

    assert (result.succeeded, result.applied) == (True, 1)
    assert (bench.broker.calls, FAILED in caplog.text) == (1, True)
    assert bench.scheduler._last_success_poll_date == TODAY
    records = [await bench.tracker.get(order) for order in (stop, old)]
    assert [r.status for r in records if r] == ["filled", "expired"]
    held = await bench.positions.get_current("bot1", SYMBOL, account_id="acct1")
    assert held["quantity"] == 10.0


async def test_the_fill_and_the_expiry_are_done_when_the_alert_is_published(
    bench: Bench,
) -> None:
    stop = await bench.order(side="buy")
    old = await bench.order("0000000005", order_type="limit", submitted_date=YESTERDAY)
    seen: list[list[str]] = []

    async def look(event: NotificationEvent) -> None:
        records = [await bench.tracker.get(order) for order in (stop, old)]
        seen.append([r.status for r in records if r])

    bench.bus.subscribe(NotificationEvent, look)
    row = filled(sll_buy_dvsn_cd="02", stpm_cndt_pric="")
    assert await bench.poll(row) == [(PRICE, ("1",))]
    assert seen == [["filled", "expired"]]
    assert not bench.applier._lock.locked()


async def test_stopping_does_not_wait_for_the_alert(bench: Bench) -> None:
    """알림 서비스가 먼저 멈춰 전송을 바로 기다리는 때다. 보낼 알림은 둘이다."""
    sending, never = asyncio.Event(), asyncio.Event()

    async def send(**_: Any) -> bool:
        sending.set()
        await never.wait()
        return True

    sender: Any = AsyncMock()
    sender.send_rich = send
    service = NotificationService(sender, bench.bus)
    service.subscribe()
    await service.stop()
    order = await bench.order(side="buy")
    await bench.order("0000000002")
    bench.broker.raw = [
        filled(sll_buy_dvsn_cd="02", stpm_cndt_pric=""),
        own("0000000002", rjct_qty="4"),
    ]
    scheduler = bench.scheduler
    scheduler._poll_interval = 0.0
    await scheduler.start()
    task = scheduler._task
    assert task is not None
    try:
        await asyncio.wait_for(sending.wait(), 10)
        await asyncio.wait_for(scheduler.stop(), 10)
        assert task.cancelled()
        record = await bench.tracker.get(order)
        assert record is not None and record.status == "filled"
    finally:
        never.set()
        await scheduler.stop()


# ── 다시 내기 ──


class Bus:
    """고른 차례의 발행만 예외를 내는 버스."""

    def __init__(self, *failing: int) -> None:
        self.failing = failing
        self.tries = 0
        self.sent: list[NotificationEvent] = []

    async def publish(self, event: NotificationEvent) -> None:
        self.tries += 1
        if self.tries in self.failing:
            raise RuntimeError("fake")
        self.sent.append(event)


@pytest.mark.parametrize("name", ALERTS)
async def test_an_alert_whose_publish_fails_is_told_by_the_next_poll(
    bench: Bench, name: str
) -> None:
    title, polls = ALERTS[name]
    await bench.order()
    bus = Bus(1)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    for raw in polls:
        await bench.poll(*raw)
    assert (bus.tries, bus.sent) == (1, [])
    for _ in range(3):
        await bench.poll(*polls[-1])
    assert (bus.tries, told(bus.sent)) == (2, [(title, ("1",))])


@pytest.mark.parametrize("failing", [1, 2])
async def test_only_the_failed_one_of_two_alerts_is_told_again(
    bench: Bench, failing: int
) -> None:
    await bench.order()
    await bench.order("0000000002")
    bus = Bus(failing)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    rows = (REJECTED, own("0000000002", stpm_cndt_pric=""))
    await bench.poll(*rows)
    both = [(ENDED, ("1",)), (PRICE, ("2",))]
    failed = both.pop(failing - 1)
    assert told(bus.sent) == both
    for _ in range(2):
        await bench.poll(*rows)
    assert told(bus.sent) == [*both, failed]


async def test_a_failed_alert_of_an_order_already_filled_is_told(bench: Bench) -> None:
    """다음 폴에는 열린 주문이 없어 이력도 읽지 않는다."""
    await bench.order(side="buy")
    bus = Bus(1, 2)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    row = filled(sll_buy_dvsn_cd="02", stpm_cndt_pric="")
    for _ in range(5):
        await bench.poll(row)
    assert bench.broker.calls == 1
    assert (bus.tries, told(bus.sent)) == (3, [(PRICE, ("1",))])


async def test_a_failed_alert_of_a_cancel_is_told_after_1530(bench: Bench) -> None:
    await bench.order()
    bus = Bus(1)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    gone = own(cncl_yn="Y")
    await bench.poll(gone, after=5.5 * 3600 - 90)
    await bench.poll(gone)
    assert (bus.tries, bus.sent) == (1, [])
    for _ in range(3):
        await bench.poll(gone)
    assert (bus.tries, told(bus.sent)) == (2, [(ENDED, ("1",))])


async def test_a_held_alert_is_told_as_it_was_judged(bench: Bench) -> None:
    """들고 있는 동안 행이 바뀌어도 처음 본 것을 적고, 그 주문의 다른 알림은 더 없다."""
    await bench.order()
    bus = Bus(1)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    await bench.poll(own(rjct_qty="4", stpm_cndt_pric=""))
    for _ in range(3):
        await bench.poll(own(cncl_yn="Y", stpm_cndt_pric=""))
    assert told(bus.sent) == [(ENDED, ("1",))]
    assert "거부 수량 4주" in bus.sent[0].message


async def test_a_failing_watch_still_tells_what_it_holds(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    await bench.order()
    bus = Bus(1)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    await bench.poll(REJECTED)
    monkeypatch.setattr(StopLimitWatch, "judge", lambda *_: 1 / 0)
    await bench.poll(REJECTED)
    assert told(bus.sent) == [(ENDED, ("1",))]


async def test_what_is_held_is_bounded_and_every_alert_is_tried_once(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """한 폴의 알림은 모두 한 번은 낸다. 넘치면 다음 판정에서 오래된 것을 버린다."""
    count = HELD_MAX + 3
    for n in range(1, count + 1):
        await bench.order(f"{n:010d}", side="buy")
    bus = Bus(*range(1, count + 1))
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    rows = [
        filled(f"{n:010d}", sll_buy_dvsn_cd="02", stpm_cndt_pric="")
        for n in range(1, count + 1)
    ]
    await bench.poll(*rows)
    assert (bus.tries, bus.sent) == (count, [])
    await bench.order("0000000900", side="buy")
    await bench.poll(own("0000000900", sll_buy_dvsn_cd="02"))
    assert told(bus.sent) == [(PRICE, (str(n),)) for n in range(4, count + 1)]
    dropped = [r for r in caplog.records if "내지 못한 알림을 버림" in r.getMessage()]
    assert [r.levelname for r in dropped] == ["WARNING"]
    assert bench.scheduler._stop_limit_watch.held == ()


async def test_an_alert_that_cannot_be_written_is_told_by_the_next_poll(
    bench: Bench,
) -> None:
    class Names:
        calls = 0

        def format_label(self, symbol: str, exchange: str, *, markdown: bool) -> str:
            assert exchange == "KRX"
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("fake")
            return f"`{symbol}` (이름)"

    await bench.order()
    bench.scheduler = bench.new_scheduler(instrument_service=Names())
    assert await bench.poll(REJECTED) == []
    assert await bench.poll(REJECTED) == [(ENDED, ("1",))]
    assert await bench.poll(REJECTED) == []
    assert "매도 `005930` (이름) 10주" in bench.alerts[0].message


async def test_without_a_bus_the_alert_is_only_logged_once(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    await bench.order()
    bench.scheduler = bench.new_scheduler(eventbus=None)
    for _ in range(3):
        assert await bench.poll(REJECTED) == []
    logged = [r for r in caplog.records if ENDED in r.getMessage()]
    assert [r.levelno for r in logged] == [logging.ERROR]


# ── 호출과 쓰기를 늘리지 않는다 ──


class Lookups:
    """감시가 부르는 번호 조회를 세는 추적기."""

    def __init__(self, tracker: Any) -> None:
        self._real = tracker
        self.asked: list[str] = []
        self.found: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    async def lookup_order_id(self, account: str, number: str, day: str) -> Any:
        self.asked.append(number)
        return await self._real.lookup_order_id(account, number, day)

    async def find_by_broker_order(self, account: str, number: str, day: str) -> Any:
        self.found.append(number)
        return await self._real.find_by_broker_order(account, number, day)


@pytest.mark.parametrize(
    ("kind", "row", "asked"),
    [
        ("limit", stranger(), 0),
        ("stop_limit", stranger(ord_qty="11"), 0),
        ("stop_limit", own("0000000077", orgn_odno="1"), 0),
        ("stop_limit", stranger(), 2),
        ("stop_limit", LINKED, 1),
    ],
)
async def test_a_number_is_looked_up_only_for_a_match(
    bench: Bench, kind: str, row: Raw, asked: int
) -> None:
    """알린 행은 다시 찾지 않는다. 폴마다 이력의 조회는 하나다."""
    await bench.order(order_type=kind)
    tracker: Any = Lookups(bench.tracker)
    bench.scheduler._tracker = tracker
    for _ in range(4):
        await bench.poll(own(), row)
    assert tracker.asked == ["0000000077"] * asked
    assert bench.broker.calls == 4


async def test_a_fill_of_an_order_read_at_the_start_reads_no_record(
    bench: Bench,
) -> None:
    await bench.order(side="buy")
    late = await bench.order(
        "0000000002", side="buy", order_type="limit", ordered_qty=11.0
    )
    await bench.tracker.mark_terminal(late, OrderStatus.CANCELLED)
    await bench.order("0000000003", side="buy", order_type="limit", ordered_qty=11.0)
    tracker: Any = Lookups(bench.tracker)
    bench.scheduler._tracker = tracker
    rows = [
        filled(f"000000000{n}", sll_buy_dvsn_cd="02", ord_qty=quantity)
        for n, quantity in ((1, "10"), (2, "11"), (3, "11"))
    ]
    assert await bench.poll(*rows) == []
    held = await bench.positions.get_current("bot1", SYMBOL, account_id="acct1")
    assert (held["quantity"], tracker.asked, tracker.found) == (30.0, [], [])


@pytest.mark.parametrize("name", ALERTS)
async def test_an_alert_corrects_nothing(bench: Bench, name: str) -> None:
    title, polls = ALERTS[name]
    await bench.order()
    before = await bench.rows()
    for raw in polls:
        await bench.poll(*raw)
    assert told(bench.alerts) == [(title, ("1",))]
    assert await bench.rows() == before


# ── 기억은 자라지 않는다 ──


async def test_the_memory_holds_only_the_open_orders_and_the_window(
    bench: Bench,
) -> None:
    watch = bench.scheduler._stop_limit_watch
    old = await bench.order(submitted_date=YESTERDAY)
    rows = [own(ord_dt=YESTERDAY), stranger(orgn_odno="1", ord_dt=YESTERDAY)]
    assert await bench.poll(*rows) == [(UNKNOWN, ("1",))]
    assert (set(watch._orders), watch._told_rows) == ({old}, {("77", YESTERDAY)})
    await bench.poll(*rows)
    assert (watch._orders, watch._told_rows) == ({}, {("77", YESTERDAY)})

    await bench.db.execute("UPDATE order_tracker SET terminal_at = '2026-12-01'")
    new = await bench.order("0000000002")
    await bench.poll(own("0000000002"), *rows)
    assert (set(watch._orders), watch._told_rows) == ({new}, set())
    assert watch._row_polls == {}


# ── 스펙에 적은 한계 ──


async def test_limit_1_a_cancel_after_1530_is_missed(bench: Bench) -> None:
    order = await bench.order()
    assert await bench.poll(own(), after=5.5 * 3600 + 600) == []
    for _ in range(3):
        assert await bench.poll(own(cncl_yn="Y")) == []
    record = await bench.tracker.get(order)
    assert record is not None and record.status == "open"


async def test_limit_1_a_wider_gap_between_polls_misses_more(bench: Bench) -> None:
    """15:25에 처음 보인 취소. 실패한 폴의 백오프로 둘째가 15:33이면 알리지 않는다."""
    await bench.order()
    gone = own(cncl_yn="Y")
    assert await bench.poll(gone, after=5.5 * 3600 - 300) == []
    bench.broker.error = ConnectionError("down")
    with pytest.raises(ConnectionError):
        await bench.poll(gone)
    bench.broker.error = None
    for _ in range(3):
        assert await bench.poll(gone, after=420.0) == []


@pytest.mark.parametrize("where", ["history", "apply"])
async def test_limit_2_the_watch_rests_while_the_poll_fails(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    await bench.order()
    await bench.order("0000000002", side="buy", order_type="limit")
    rows = (REJECTED, filled("0000000002", sll_buy_dvsn_cd="02"))
    failing = AsyncMock(side_effect=RuntimeError("fake"))
    with monkeypatch.context() as patched:
        if where == "history":
            bench.broker.error = RuntimeError("fake")
        else:
            patched.setattr(bench.applier, "apply_cumulative", failing)
        for _ in range(4):
            with pytest.raises(RuntimeError, match="fake"):
                await bench.poll(*rows)
    bench.broker.error = None
    assert [told.title for told in bench.alerts] == [UNREAD]
    assert await bench.poll(*rows) == [(ENDED, ("1",))]


@pytest.mark.parametrize("recorded", ["before", "during"])
async def test_limit_2_a_fill_applied_by_a_failing_poll_is_not_checked(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, recorded: str
) -> None:
    """주문이 폴의 시작 전이나 도중에 적혔고, 체결을 반영한 뒤 만료가 실패한다."""
    await bench.order("0000000005", order_type="limit", stop_price=None)
    real = bench.broker.get_order_history

    async def submitted_meanwhile(**dates: Any) -> list[dict[str, Any]]:
        await bench.order(side="buy")
        return await real(**dates)

    row = filled(sll_buy_dvsn_cd="02", stpm_cndt_pric="")
    with monkeypatch.context() as patched:
        if recorded == "before":
            await bench.order(side="buy")
        else:
            patched.setattr(bench.broker, "get_order_history", submitted_meanwhile)
        failing = AsyncMock(side_effect=RuntimeError("fake"))
        patched.setattr(bench.tracker, "expire_stale", failing)
        with pytest.raises(RuntimeError, match="fake"):
            await bench.poll(row)
    record = await bench.tracker.get("ord-1")
    assert record is not None and record.status == OrderStatus.FILLED
    held = await bench.positions.get_current("bot1", SYMBOL, account_id="acct1")
    assert held["quantity"] == 10.0
    trades = (await bench.rows())["trades"]
    assert [(t["order_id"], t["quantity"]) for t in trades] == [("ord-1", 10.0)]
    for _ in range(3):
        await bench.poll(row)
    assert (bench.broker.calls, bench.alerts) == (4, [])


async def test_limit_2_a_fill_applied_before_the_server_stops_is_not_checked(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """체결을 반영한 뒤 만료에 서 있는 폴이 취소되고, 새 폴러가 이어받는다."""
    reached = asyncio.Event()

    async def stand(*_: Any, **__: Any) -> int:
        reached.set()
        await asyncio.Event().wait()
        return 0

    await bench.order(side="buy")
    row = filled(sll_buy_dvsn_cd="02", stpm_cndt_pric="")
    with monkeypatch.context() as patched:
        patched.setattr(bench.tracker, "expire_stale", stand)
        polling = asyncio.create_task(bench.poll(row))
        try:
            await asyncio.wait_for(reached.wait(), 10)
        finally:
            polling.cancel()
            await asyncio.gather(polling, return_exceptions=True)
    assert polling.cancelled()
    record = await bench.tracker.get("ord-1")
    assert record is not None and record.status == OrderStatus.FILLED
    trades = (await bench.rows())["trades"]
    assert [(t["order_id"], t["quantity"]) for t in trades] == [("ord-1", 10.0)]

    bench.scheduler = bench.new_scheduler()
    await bench.order("0000000005", order_type="limit", stop_price=None)
    for _ in range(3):
        assert await bench.poll(row) == []
    assert (bench.broker.calls, bench.alerts) == (4, [])


async def test_limit_3_a_new_poller_tells_it_again(bench: Bench) -> None:
    await bench.order()
    first = bench.scheduler
    assert await bench.poll(REJECTED) == [(ENDED, ("1",))]
    bench.scheduler = bench.new_scheduler()
    assert await bench.poll(REJECTED) == [(ENDED, ("1",))]
    bench.scheduler = first
    assert await bench.poll(REJECTED) == []


async def test_limit_3_a_new_poller_does_not_hold_the_failed_alert(
    bench: Bench,
) -> None:
    await bench.order(side="buy")
    bus = Bus(1)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    row = filled(sll_buy_dvsn_cd="02", stpm_cndt_pric="")
    await bench.poll(row)
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    for _ in range(3):
        await bench.poll(row)
    assert (bus.tries, bus.sent) == (1, [])


async def test_an_unfinished_history_does_not_look_like_a_missing_order(
    bench: Bench,
) -> None:
    """이력이 쪽수의 한도까지 끝나지 않아 자기 행이 오지 않아도 없다고 하지 않는다."""

    async def poll() -> Alerts:
        before = len(bench.alerts)
        with pytest.raises(IncompleteListError):
            await bench.poll()
        return told(bench.alerts[before:])

    await bench.order()
    broker = adapter(Wire())
    bench.broker = broker
    known = bench.scheduler = bench.new_scheduler()
    page = {"rt_cd": "0", "output1": [own()], "ctx_area_fk100": "f"}
    broker._request_with_cont = AsyncMock(return_value=(page, "D"))  # type: ignore[method-assign]
    assert await bench.poll() == []

    cut = {**page, "output1": [own("0000000500")]}
    endless = AsyncMock(return_value=(cut, "M"))
    broker._request_with_cont = endless  # type: ignore[method-assign]
    assert [await poll() for _ in range(4)] == [[]] * 4
    assert endless.await_count == 4 * DEFAULT_MAX_PAGINATION_PAGES

    bench.scheduler = bench.new_scheduler()
    assert [await poll() for _ in range(4)] == [[]] * 4
    bench.scheduler = known
    assert await poll() == []


async def test_limit_a_history_later_than_three_polls_is_a_false_alarm(
    bench: Bench,
) -> None:
    await bench.order()
    await bench.order("0000000002")
    late = (own(), own("0000000002"))
    assert [await bench.poll() for _ in range(2)] == [[], []]
    assert await bench.poll() == [(MISSING, ("1",)), (MISSING, ("2",))]
    assert [await bench.poll(*late) for _ in range(2)] == [[], []]


async def test_limit_5_a_blank_price_of_a_triggered_order(bench: Bench) -> None:
    """확인한 폴러는 조용하고, 처음 보는 폴러는 알린다. 본문이 그 경우를 적는다."""
    await bench.order()
    triggered = own(stpm_cndt_pric="")
    assert await bench.poll(own()) == []
    assert await bench.poll(triggered) == []
    bench.scheduler = bench.new_scheduler()
    assert await bench.poll(triggered) == [(PRICE, ("1",))]

    await bench.order("0000000002")
    fresh = own("0000000002", stpm_cndt_pric="")
    assert await bench.poll(triggered, fresh) == [(PRICE, ("2",))]
    assert "이미 발동한 주문이면 빌 수 있습니다" in bench.alerts[-1].message


async def test_limit_6_an_alert_that_was_not_delivered_is_not_told_again(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    async def lost(event: NotificationEvent) -> None:
        raise RuntimeError("fake")

    bench.bus.subscribe(NotificationEvent, lost)
    await bench.order()
    assert await bench.poll(REJECTED) == [(ENDED, ("1",))]
    assert "핸들러 에러" in caplog.text
    assert await bench.poll(REJECTED) == []


# ── 알림의 글 ──

ORDER = (
    "계좌 `acct1` · 봇 `bot1` · 주문번호 `0000000001`\n"
    "매도 `005930` 10주 · 낸 조건 가격 900.7원\n"
)
TAIL = (
    "이 주문은 더 걸려 있지 않을 수 있습니다. 증권사 앱에서 주문과 보유를 "
    "확인하고, 필요하면 주문을 다시 내세요."
)
MESSAGES = {
    "unknown": ORDER + "모르는 주문번호 `0000000077`: 매도 `005930` 10주 가운데 "
    "10주 체결, 원주문번호 `1`, 조건 가격 900원\n"
    "이 체결은 위의 주문의 체결로 기록되지 않았습니다. 증권사 앱에서 위의 주문이 "
    "체결된 것인지 확인하세요. 직접 낸 주문이면 무시해도 됩니다.",
    "price": ORDER + "증권사의 주문 내역의 조건 가격: 없음\n"
    "증권사 앱에서 이 주문이 낸 조건 가격대로 걸려 있는지 확인하세요. "
    "이미 발동한 주문이면 빌 수 있습니다.",
    "missing": ORDER + "이어서 3번 조회한 주문 내역에 이 주문이 없습니다. "
    "증권사 앱의 주문 내역과 미체결에서 이 주문이 있는지 확인하세요.",
    "rejected": ORDER
    + "증권사의 주문 내역(주문번호 `0000000001`): 거부 수량 4주\n"
    + TAIL,
    "cancelled": ORDER + "증권사의 주문 내역(주문번호 `0000000001`): 취소됨\n" + TAIL,
}


@pytest.mark.parametrize("name", MESSAGES)
async def test_the_alert_says_what_was_sent_what_was_seen_and_what_to_do(
    bench: Bench, name: str
) -> None:
    await bench.order()
    for raw in ALERTS[name][1]:
        await bench.poll(*raw)
    assert [event.message for event in bench.alerts] == [MESSAGES[name]]


# ── 가짜 증권사 ──


async def mock_broker(bench: Bench, **over: Any) -> tuple[MockBrokerAdapter, str]:
    """열 주를 들고 900에 걸리는 네 주의 매도를 받은 증권사와 추적기."""
    made = MockBrokerAdapter({"prices": {SYMBOL: 1000.0}})
    await made.place_order(SYMBOL, "buy", 10.0, "limit", 1000.0)
    made._orders.clear()
    number = await made.place_order(SYMBOL, "sell", 4.0, "stop_limit", 890.0, 900.5)
    await bench.tracker.open(
        order_id="ord-m",
        account_id="acct1",
        bot_id="bot1",
        strategy_id="st1",
        broker_order_id=number,
        symbol=SYMBOL,
        side="sell",
        order_type="stop_limit",
        ordered_qty=4.0,
        submitted_date=TODAY,
        order_price=890.0,
        stop_price=900.5,
    )
    bench.broker = made
    bench.scheduler = bench.new_scheduler()
    return made, number


type Four = tuple[str, float | None, float | None, bool | None]


async def four(made: MockBrokerAdapter) -> list[Four]:
    return [
        (
            row["original_order_id"],
            row["stop_price"],
            row["rejected_quantity"],
            row["cancelled"],
        )
        for row in await made.get_order_history()
    ]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("waiting", ("", 900.5, 0.0, False)),
        ("triggered", ("", 900.5, 0.0, False)),
        ("part-then-cancelled", ("", 900.5, 0.0, True)),
        ("rejected", ("", 900.5, 4.0, False)),
        ("cancelled", ("", 900.5, 0.0, True)),
    ],
)
async def test_the_mock_history_has_the_four_columns(
    bench: Bench, state: str, expected: Four
) -> None:
    made, number = await mock_broker(bench)
    if state == "part-then-cancelled":
        made.set_fill_mode(FillMode.PARTIAL)
    if state in ("triggered", "part-then-cancelled"):
        made.set_price(SYMBOL, 899.0)
        await made.get_order_history()
    if state.endswith("cancelled"):
        assert await made.cancel_order(number)
    if state == "rejected":
        made._positions.clear()
        made.set_price(SYMBOL, 899.0)
    assert await four(made) == [expected]
    limit = MockBrokerAdapter({"prices": {SYMBOL: 1000.0}})
    await limit.place_order(SYMBOL, "buy", 1.0, "limit", 1000.0)
    assert await four(limit) == [("", None, 0.0, False)]


async def test_the_watch_reads_the_mock_history(bench: Bench) -> None:
    """대기와 그 뒤의 거부. 거부만 알린다."""
    made, _ = await mock_broker(bench)
    for _ in range(4):
        assert await bench.poll_as_is() == []
    made._positions.clear()
    made.set_price(SYMBOL, 899.0)
    await bench.poll_as_is()
    assert [event.title for event in bench.alerts] == [ENDED]


async def test_the_mock_order_filled_before_the_first_poll_is_quiet(
    bench: Bench,
) -> None:
    made, _ = await mock_broker(bench)
    made.set_price(SYMBOL, 899.0)
    await made.get_order_history()
    assert await bench.poll_as_is() == []
    record = await bench.tracker.get("ord-m")
    assert record is not None and record.status == OrderStatus.FILLED


@pytest.mark.parametrize(
    ("order_type", "expected"),
    [("limit", 990.0), ("stop_limit", 990.0), ("market", None)],
)
@pytest.mark.parametrize("mode", [FillMode.DELAYED, FillMode.PARTIAL])
async def test_the_mock_history_has_the_price_that_was_sent(
    order_type: str, expected: float | None, mode: FillMode
) -> None:
    """시장가면 주문가가 없다. 정정한 주문의 새 행은 새 지정가다 (#3945)."""
    made = MockBrokerAdapter({"prices": {SYMBOL: 1000.0}})
    made.set_fill_mode(mode)
    price = None if order_type == "market" else 990.0
    stop = 980.0 if order_type == "stop_limit" else None
    number = await made.place_order(SYMBOL, "buy", 10.0, order_type, price, stop)
    assert [r["order_price"] for r in await made.get_order_history()] == [expected]
    if order_type == "limit":
        assert await made.modify_order(number, price=995.0)
        rows = await made.get_order_history()
        assert [r["order_price"] for r in rows] == [990.0, 995.0]
