"""끝까지 오지 않은 목록을 받은 폴이 하는 일과 쉬는 일 (#3933, #3939, 스펙 18).

받은 체결은 반영하고 받은 행의 감시는 돈다. 만료, 메우기, 「내역에 없음」의 판정은
쉰다. 그 폴은 실패로 끝나고 다음 폴은 기본 간격 뒤에 온다.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker import fill_scheduler as fill_scheduler_module
from ante.broker.exceptions import APIError
from ante.broker.fill_scheduler import FillReconcileScheduler
from ante.broker.stop_limit_watch import (
    FindingKind,
    HistoryRow,
    StopLimitWatch,
    WatchedPoll,
)
from ante.core.fill_report import order_number_key
from ante.trade.order_tracker import OrderTrackerRecord
from tests.unit._kis_wire import Wire, adapter
from tests.unit._stop_limit_bench import (
    ACCT,
    BOT,
    MISSING,
    TEN,
    TODAY,
    Bench,
    Raw,
    bench,
    own,
    stranger,
    told,
)
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, hands, signal
from tests.unit._unfinished_rig import (
    CUTS,
    HISTORY,
    HOLDINGS,
    KEY_NOT_TEXT,
    LOT,
    CutExchange,
    books,
    cut_hands,
    poll_through,
)
from tests.unit.test_unfinished_lists_unchanged import (
    EVIDENCE,
    answer,
    told_by_a_poll,
)

__all__ = ["bench", "hands"]

DAY = 24 * 60 * 60.0
RECEIVED, HIDDEN, SPLIT = "received", "hidden", "split"


def _incomplete(error: Exception | None) -> bool:
    return type(error).__name__ == "IncompleteListError"


# ── 체결과 만료 ──


async def _ordered(
    case: Hands, day: str, quantity: float
) -> tuple[Desk, CutExchange, str]:
    """주문 하나를 내고, 어제의 것이면 하루를 보낸 뒤 체결시킨다."""
    exchange = cut_hands(case)
    desk = await case.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    if quantity:
        exchange.fill(quantity)
    if day == "yesterday":
        case.clock.advance(DAY)
    return desk, exchange, order.broker_order_id


@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("day", ["today", "yesterday"])
@pytest.mark.parametrize("quantity", [0.0, 4.0, LOT])
async def test_a_whole_poll_after_unfinished_ones_ends_where_a_whole_one_does(
    tmp_path: Any, hands: Hands, shape: str, day: str, quantity: float
) -> None:
    """누적 수량, 평단, 포지션, 정산의 합계가 처음부터 온전했던 때와 같다."""

    def another(name: str) -> Hands:
        made = Hands(tmp_path / f"{name}.db")
        made.clock = hands.clock
        return made

    async def whole(desk: Desk) -> Exception | None:
        """온전한 폴 둘. 체결의 발행이 끝난 뒤의 폴에서 만료된다."""
        return await poll_through(desk) or await poll_through(desk)

    straight = another("straight")
    try:
        desk, _, _ = await _ordered(straight, day, quantity)
        assert await whole(desk) is None
        expected = await books(desk)
        assert expected["orders"][0]["recorded_filled_qty"] == quantity
        expired = day == "yesterday" and quantity < LOT
        assert (expected["orders"][0]["status"] == "expired") is expired
    finally:
        for made in straight.opened:
            await made.shut()

    for number, (place, cuts) in enumerate(
        itertools.product((RECEIVED, HIDDEN, SPLIT), (1, 2))
    ):
        case = another(f"cut-{number}")
        try:
            desk, exchange, odno = await _ordered(case, day, quantity)
            exchange.cut = {HISTORY: shape}
            seen = {RECEIVED: quantity, HIDDEN: 0.0, SPLIT: quantity / 2}[place]
            if place == HIDDEN:
                exchange.hidden = {odno}
            elif place == SPLIT:
                exchange.partly = {odno: seen}
            for number_of_cut in range(cuts):
                asked = number_of_cut == 0 or seen < LOT
                assert _incomplete(await poll_through(desk)) is asked
                (order,) = (await books(desk))["orders"]
                assert order["recorded_filled_qty"] == seen
                assert order["status"] == (
                    "open"
                    if not seen
                    else ("filled" if seen == LOT else "partially_filled")
                )
                assert desk.poller._last_success_poll_date is None
            exchange.cut = {}
            assert await whole(desk) is None
            assert await books(desk) == expected, (place, cuts)
        finally:
            for made in case.opened:
                await made.shut()


@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("name", [HISTORY, HOLDINGS])
async def test_the_fallback_waits_for_whole_lists(
    hands: Hands, shape: str, name: str
) -> None:
    """이력이나 보유가 끝까지 오지 않으면 메우지도 만료하지도 않는다."""
    exchange = cut_hands(hands, is_paper=True)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.positions = {SYMBOL: LOT, "000660": 1.0}
    exchange.hidden = {"000660"}
    exchange.cut = {name: shape}
    hands.clock.advance(DAY)

    for _ in range(3):
        assert _incomplete(await poll_through(desk))
        assert await desk.status(order.order_id) == "open"
        assert desk.poller._last_success_poll_date is None
        assert desk.poller._fallback_verify == {}
    assert (HOLDINGS in exchange.asked) is (name == HOLDINGS)

    exchange.cut = {}
    assert await poll_through(desk) is None
    assert await desk.status(order.order_id) == "filled"


async def test_a_fallback_check_waits_in_an_unfinished_poll(hands: Hands) -> None:
    """메운 주문의 사후 검증은 받은 행으로 돌고, 낡은 항목은 온전한 폴이 지운다."""
    exchange = cut_hands(hands, is_paper=True)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.positions = {SYMBOL: LOT}
    key = order_number_key(order.broker_order_id)
    assert await poll_through(desk) is None
    assert set(desk.poller._fallback_verify) == {key}

    hands.clock.advance(DAY)
    exchange.cut = {HISTORY: KEY_NOT_TEXT}
    assert _incomplete(await poll_through(desk))
    assert set(desk.poller._fallback_verify) == {key}
    exchange.partly = {order.broker_order_id: 4.0}
    assert _incomplete(await poll_through(desk))
    assert desk.poller._fallback_verify == {}
    assert "체결 over-attribution 의심 (모의 fallback)" in desk.titles()


async def test_the_loop_asks_again_after_the_usual_interval(
    monkeypatch: pytest.MonkeyPatch, bench: Bench
) -> None:
    """이 오류는 물러남에 들지 않고, 앞의 실패로 늘어난 간격도 되돌린다."""
    from ante.broker import exceptions

    def incomplete() -> Exception:
        return exceptions.IncompleteListError("가짜", query="q", received=[])

    outcomes: list[Exception | None] = [
        incomplete(),
        incomplete(),
        TimeoutError(),
        APIError("가짜"),
        incomplete(),
        TimeoutError(),
        None,
    ]
    scheduler = bench.new_scheduler()
    waits: list[float] = []
    real = asyncio.sleep

    async def sleep(delay: float) -> None:
        waits.append(delay)
        if len(waits) > len(outcomes):
            scheduler._running = False
        await real(0)

    async def poll(self: FillReconcileScheduler) -> int:
        outcome = outcomes[len(waits) - 1]
        if outcome is not None:
            raise outcome
        return 0

    monkeypatch.setattr(FillReconcileScheduler, "_poll_and_apply", poll)
    monkeypatch.setattr(fill_scheduler_module.asyncio, "sleep", sleep)
    scheduler._running = True
    await asyncio.wait_for(scheduler._loop(), 10)
    assert waits == [60, 60, 60, 120, 240, 60, 120, 60]


# ── 감시 ──


@pytest.mark.parametrize("evidence", EVIDENCE)
async def test_a_key_that_is_not_text_tells_the_received_rows_too(
    bench: Bench, evidence: str
) -> None:
    rows, expected = EVIDENCE[evidence]
    bench.broker = adapter(Wire())
    await bench.order()
    bench.scheduler = bench.new_scheduler()
    answer(bench, rows, KEY_NOT_TEXT)
    assert [await told_by_a_poll(bench) for _ in range(4)] == expected


ORDER = OrderTrackerRecord(
    order_id="ord-1",
    account_id=ACCT,
    bot_id=BOT,
    strategy_id="st1",
    broker_order_id="0000000001",
    symbol=SYMBOL,
    side="sell",
    order_type="stop_limit",
    ordered_qty=10.0,
    recorded_filled_qty=0.0,
    avg_fill_price=0.0,
    status="open",
    submitted_at=None,
    submitted_date=TODAY,
    order_price=890.0,
    stop_price=900.7,
)
CANCEL_ROW = own("0000000009", orgn_odno="1", cncl_yn="Y")
KINDS: dict[str, tuple[FindingKind, list[Raw], list[Raw]]] = {
    "rejected": (FindingKind.REJECTED, [own(rjct_qty="4")], [own()]),
    "stop_price": (FindingKind.STOP_PRICE, [own(stpm_cndt_pric="1")], []),
    "cancelled": (FindingKind.CANCELLED, [own(cncl_yn="Y")], [own()]),
    "cancel_row": (FindingKind.CANCELLED, [own(), CANCEL_ROW], [own()]),
    "unknown": (FindingKind.UNKNOWN_FILL, [own(), stranger()], [own()]),
    "linked": (FindingKind.UNKNOWN_FILL, [own(), stranger(orgn_odno="1")], [own()]),
}
"알림의 종류, 근거의 행이 있는 폴, 없는 폴."


def _row(raw: Raw) -> HistoryRow:
    from ante.broker.kis import KISDomesticAdapter

    (item,) = KISDomesticAdapter._fold_order_history([raw])
    return HistoryRow.from_item(item, item["timestamp"])


def judged(polls: list[tuple[bool, list[Raw]]]) -> list[list[FindingKind]]:
    """폴의 열을 감시에 태워 폴마다 새로 난 알림의 종류를 돌려준다."""
    watch = StopLimitWatch()
    told = []
    for complete, rows in polls:
        poll = WatchedPoll(
            at=TEN,
            from_date=TODAY,
            open_orders=[ORDER],
            late_orders=[],
            rows=[_row(raw) for raw in rows],
            complete=complete,
        )
        watch.judge(poll, watch.suspects(poll))
        told.append([finding.kind for finding in watch.held])
        for finding in watch.held:
            watch.remember(finding)
    return told


def _sequences() -> list[tuple[tuple[bool, bool], ...]]:
    steps = list(itertools.product((True, False), repeat=2))
    return [s for n in range(1, 5) for s in itertools.product(steps, repeat=n)]


@pytest.mark.parametrize("kind", KINDS)
def test_no_alert_is_later_than_when_every_poll_counted_as_whole(kind: str) -> None:
    """길이 4까지의 모든 열에서, 끝까지 온 것으로 칠 때 나는 알림이 늦지 않게 난다."""
    wanted, seen, unseen = KINDS[kind]
    late = []
    fired = 0
    for sequence in _sequences():
        polls = [(whole, seen if there else unseen) for whole, there in sequence]
        before = judged([(True, rows) for _, rows in polls])
        after = judged(polls)
        for number, kinds in enumerate(before):
            if wanted in kinds:
                fired += 1
                if not any(wanted in told for told in after[: number + 1]):
                    late.append(sequence)
        assert sum(kinds.count(wanted) for kinds in after) <= 1
        for (whole, _), kinds in zip(sequence, after, strict=True):
            assert whole or FindingKind.MISSING not in kinds
    assert fired
    assert late == []


def test_only_whole_polls_count_toward_a_missing_order() -> None:
    """「내역에 없음」은 끝까지 온 폴에서 이어서 세 번 없을 때, 그 폴에서만 난다."""
    wrong = []
    for length in range(1, 7):
        for sequence in itertools.product(("absent", "cut"), repeat=length):
            told = judged([(step == "absent", []) for step in sequence])
            absent = 0
            expected = []
            for step in sequence:
                absent += step == "absent"
                due = step == "absent" and absent == 3
                expected.append([FindingKind.MISSING] if due else [])
            if told != expected:
                wrong.append((sequence, told))
    assert wrong == []


def test_a_row_seen_in_an_unfinished_poll_is_seen() -> None:
    """받은 쪽에서 자기 행을 본 주문은 없다고 하지 않는다."""
    polls = [(True, []), (True, []), (False, [own()]), *[(True, [])] * 4]
    assert judged(polls) == [[]] * 7


@pytest.mark.parametrize("kind", ["cancelled", "cancel_row", "unknown"])
def test_an_unfinished_poll_without_the_row_does_not_break_the_streak(
    kind: str,
) -> None:
    """받지 못한 쪽에 있을 수 있는 행이다. 끝까지 온 폴에 없을 때만 셈이 0이 된다."""
    wanted, seen, unseen = KINDS[kind]
    between = [(True, seen), (False, unseen), (True, seen)]
    assert [wanted in told for told in judged(between)] == [False, False, True]
    whole = [(True, seen), (True, unseen), (True, seen)]
    assert not any(wanted in told for told in judged(whole))


async def test_a_whole_history_is_judged_as_whole_when_the_holdings_do_not_end(
    bench: Bench,
) -> None:
    """메우기의 보유가 끝까지 오지 않은 폴도 이력의 감시는 온전한 판정을 한다."""
    await bench.order()
    await bench.order("0000000002", side="buy", order_type="limit", stop_price=None)
    broker = adapter(Wire(), is_paper=True)

    async def reply(
        method: str, url: str, *_: Any, **__: Any
    ) -> tuple[dict[str, Any], str]:
        whole = url.endswith("inquire-daily-ccld")
        return {"rt_cd": "0", "output1": []}, "D" if whole else "F"

    broker._request_with_cont = reply  # type: ignore[method-assign]
    bench.broker = broker
    bench.scheduler = bench.new_scheduler(trade_service=AsyncMock())
    before = len(bench.alerts)
    for _ in range(3):
        with pytest.raises(APIError):
            await bench.scheduler._poll_and_apply()
    assert told(bench.alerts[before:]) == [(MISSING, ("1",))]
