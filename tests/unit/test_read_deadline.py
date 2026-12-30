"""체결 내역을 기한 안에 읽지 못한 동안의 관문과 알림 (#4000, 스펙 rule-engine 07).

표는 ``_read_deadline.py`` 이고, 고치기 전의 소스에서 뜬 것과 나란히 견준다. 상태의
풀림과 차례와 매도의 칸은 ``test_missing_fill_gate.py`` 에 넷째 상태로 함께 있다.
"""

from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ante.broker.fill_scheduler import MIN_POLL_INTERVAL, FillReconcileScheduler
from ante.eventbus.events import NotificationEvent
from ante.rule.global_rules import DailyLossLimitRule, TradingHoursRule
from ante.trade.order_tracker import FillDoubt
from tests.unit._fill_verdicts import (
    ASKED,
    BOT_APART,
    ELSEWHERE,
    NONE,
    PASSED,
    SAME,
    SELL,
    SIZE,
    SOLD,
    SYMBOL_APART,
    UNREALIZED,
    UNSETTLED,
    judged,
)
from tests.unit._read_deadline import (
    ACT_CELLS,
    APART,
    APPLYING,
    BACKFILL,
    BROKEN,
    CELLS,
    CUT,
    ENDS,
    EXPIRY,
    IDLE,
    LAPSED,
    LAPSED_ACTS,
    LATE,
    LIMIT,
    NAMELESS,
    REQUEST,
    WHOLE,
    acted,
    before,
    ending,
    lapsed,
    lapsed_act,
    shown,
    verdicts,
)
from tests.unit._read_deadline import polled as polled_by
from tests.unit._revised_rig import Revised, revised
from tests.unit._stop_limit_rig import ACCOUNT, Desk, Hands, hands, signal, within
from tests.unit._unfinished_rig import (
    HISTORY,
    NO_KEYS,
    NOTICE,
    bind,
    cut_hands,
    register,
    services,
)
from tests.unit._unfit_rig import DAY, PRICE, READ, UNREAD, place
from tests.unit.contracts.test_order_type_definitions import _nodes, _sources
from tests.unit.test_held_day_breaker import _break

__all__ = ["hands"]

BUYS = (SAME, SYMBOL_APART, BOT_APART)
OVERDUE = "fills_unsettled: history_overdue"
UNLOOKED = "fills_unsettled: unseen_day"
SIX_HOURS = 6 * 3600.0
UNANSWERED = "온전하나 접수 여부를 모르는 주문의 날을 따로 묻는 조회가 실패함"
"실행은 ``test_two_days_asked_apart.py`` 가 본다."
SPEC = (
    Path(__file__).parents[2]
    / "docs"
    / "specs"
    / "rule-engine"
    / "07-rule-engine-core.md"
)


async def _ruled(hands: Hands, *, order: bool = True) -> Revised:
    """일일 손실의 한도만 넉넉히 켠 계좌. 주문이 하나 열려 있고 한 번 읽었다."""
    at = await revised(hands)
    if order:
        await place(at, "limit")
    await at.poll()
    _limited(at.desk)
    return at


def _limited(desk: Desk) -> None:
    desk.engine.clear_rules()
    desk.engine.add_account_rule(DailyLossLimitRule("r", {}))


# ── 고치기 전과 나란히 (U1) ──


async def test_only_a_shut_gate_turns_a_buy_away(tmp_path: Path) -> None:
    """다른 칸은 읽은 폴이 없거나 기한이 지난 때의, 켠 규칙의 매수뿐이다."""
    was, wrong, stopped = before(), [], set[str]()
    for cell in CELLS:
        found = await shown(tmp_path, cell)
        for when, now, want, old in zip(
            ("앞", "뒤", "되살아남"), found, verdicts(cell, was[cell]), was[cell]
        ):
            if now != want:
                wrong.append(f"{cell} / {when}: {old} -> {now}")
            for asked, had, got in zip(ASKED, old, now, strict=True):
                assert had == PASSED or got != PASSED, f"느슨해졌다: {cell} {asked}"
                assert asked.order != SELL or got == had, f"매도: {cell} {asked}"
            if now != old:
                stopped.add(f"{cell} / {when}")
    assert wrong == []
    assert len(stopped) == 22, "읽지 못한 일곱 끝의 기한의 뒤와, 메우기부터의 기동 뒤"


async def test_what_is_not_a_buy_is_sent_as_before(
    tmp_path: Path, hands: Hands
) -> None:
    """기한을 넘긴 뒤의 매도, 취소, 정정, 세 정지가 보낸 요청과 차례가 같다."""
    was = before()
    assert before().keys() == {*CELLS, *ACT_CELLS, *LAPSED, *LAPSED_ACTS}
    found = {cell: await acted(tmp_path, cell, hands) for cell in ACT_CELLS}
    assert found == {cell: was[cell] for cell in ACT_CELLS}
    quiet = {cell for cell, sent in found.items() if not sent}
    assert quiet == {f"{end} / 정정" for end in (BACKFILL, EXPIRY)}, "일부 체결됐다"


REACHED = {
    SIZE: (SAME,),
    UNREALIZED: (SAME, SYMBOL_APART),
    NONE: (),
}
"보류된 주문의 봇과 종목에서 범위가 좁은 규칙이 막는 매수. 나머지는 모든 매수다."


async def test_an_order_past_the_watch_unread_only_turns_buys_away(
    tmp_path: Path, hands: Hands
) -> None:
    """못 읽은 채 창을 지난 주문이 있는 동안 범위에 드는 매수만 새로 막는다.

    읽은 뒤에 거부가 통과로 바뀌는 것은 매도를 옳게 적어 보유가 준 것뿐이다."""
    was, looser = before(), set[tuple[str, str]]()
    for cell in LAPSED:
        during, after = await lapsed(tmp_path, cell)
        side = cell.split(" / ")[1]
        for asked, had, got in zip(ASKED, was[cell][0], during, strict=True):
            reached = asked.order in REACHED.get(asked.rule, BUYS)
            assert got == (UNSETTLED if reached else had), f"{cell} {asked}"
        for asked, had, got in zip(ASKED, was[cell][1], after, strict=True):
            assert asked.order != SELL or got == had, f"매도: {cell} {asked}"
            if had != PASSED == got:
                looser.add((side, asked.rule))
    assert looser == {("sell", SIZE), ("sell", UNREALIZED)}, SOLD
    found = {cell: await lapsed_act(tmp_path, cell) for cell in LAPSED_ACTS}
    assert found == {cell: was[cell] for cell in LAPSED_ACTS}
    assert all(found.values())


# ── 폴의 끝 ──


def test_the_ends_of_a_poll_are_the_ones_of_the_spec() -> None:
    text = SPEC.read_text(encoding="utf-8")
    table = text.split("| 폴의 끝 | 관문 | 대사 |\n|---|---|---|\n")[1].split("\n\n")[0]
    rows = {}
    for line in table.splitlines():
        names, gate, reconcile = re.findall(r"[^|]+", line)
        for name in names.split(","):
            rows[name.partition("(")[0].strip()] = tuple(
                {"읽음": True, "아님": False}[told.strip()]
                for told in (gate, reconcile)
            )
    ends = {n: (e.gate, e.reconcile) for n, e in ENDS.items() if n != LATE}
    assert rows == {**ends, UNANSWERED: ends[APART]}
    assert ENDS[LATE] == ENDS[REQUEST]


@pytest.mark.parametrize("end", [end for end in ENDS if end != APART])
async def test_the_first_poll_of_a_boot_reads_for_the_two(
    hands: Hands, end: str
) -> None:
    """다시 띄운 뒤의 첫 폴이 그 꼴로 끝나면 관문과 대사의 기동 뒤의 까닭이 풀리는가."""
    at = await _ruled(hands, order=end != IDLE)
    if end != IDLE:
        at.exchange.fill(4.0, PRICE)
        await place(at, "limit", symbol="000100")
    desk = at.desk = await hands.reboot(start=True)
    with ending(desk, end):
        assert (await polled_by(desk) == "") is ENDS[end].gate
    kinds = {doubt.kind for doubt in desk.tracker.doubts(ACCOUNT)}
    assert (FillDoubt.UNSEEN in kinds) is not ENDS[end].gate
    assert FillDoubt.UNREAD not in kinds, "둘은 겹치지 않는다"
    assert (ACCOUNT in desk.tracker._history_seen) is ENDS[end].reconcile


# ── 기한의 경계 (U2) ──


@pytest.mark.parametrize(
    ("sync", "limit"), [(300.0, 600.0), (30.0, 120.0), (60.0, 120.0), (1000.0, 2000.0)]
)
async def test_the_deadline_is_twice_the_longer_interval_from_the_start(
    hands: Hands, sync: float, limit: float
) -> None:
    """폴이 오래 걸려도 시작에서 잰다. 기한의 그 순간까지는 지나지 않은 것이다."""
    at = await _ruled(hands)
    poller = at.desk.poller = FillReconcileScheduler(
        broker=at.desk.broker,
        order_tracker=at.desk.tracker,
        fill_applier=at.desk.applier,
        account_id=ACCOUNT,
        sync_interval=sync,
    )
    real = at.desk.broker.get_order_history

    async def slowly(**given: Any) -> Any:
        hands.clock.advance(50.0)
        return await real(**given)

    at.desk.broker.get_order_history = slowly
    await at.poll()
    hands.clock.advance(limit - 50.0)
    assert await judged(at.desk, SYMBOL_APART) == ""
    hands.clock.advance(1.0)
    assert await judged(at.desk, SYMBOL_APART) == OVERDUE
    assert poller._poll_interval == MIN_POLL_INTERVAL


async def test_a_poll_without_an_order_is_measured_from_its_start_too(
    hands: Hands,
) -> None:
    """물을 주문이 없는 폴이 추적기를 읽는 데 걸린 시간도 기한에서 뺀다."""
    at = await _ruled(hands, order=False)
    real = at.desk.tracker.get_open_orders

    async def slowly(account_id: str) -> Any:
        hands.clock.advance(50.0)
        return await real(account_id)

    at.desk.tracker.get_open_orders = slowly  # type: ignore[method-assign]
    await at.poll()
    hands.clock.advance(LIMIT - 50.0)
    assert await judged(at.desk, SYMBOL_APART) == ""
    hands.clock.advance(1.0)
    assert await judged(at.desk, SYMBOL_APART) == OVERDUE


async def test_a_short_sync_interval_does_not_stop_an_ordinary_day(
    hands: Hands,
) -> None:
    """동기화 주기가 폴 주기보다 짧아도, 30초 걸리는 폴이 이어지면 막히지 않는다."""
    at = await _ruled(hands)
    at.desk.poller._read_interval = MIN_POLL_INTERVAL
    real, during = at.desk.broker.get_order_history, set()

    async def slowly(**given: Any) -> Any:
        hands.clock.advance(30.0)
        during.add(await judged(at.desk, SYMBOL_APART))
        return await real(**given)

    at.desk.broker.get_order_history = slowly
    for _ in range(100):
        hands.clock.advance(MIN_POLL_INTERVAL)
        during.add(await judged(at.desk, SYMBOL_APART))
        await at.poll()
    assert during == {""}


async def test_a_night_without_an_order_does_not_stop_the_first_buy(
    hands: Hands,
) -> None:
    """물을 주문이 없는 폴도 읽은 폴이다. 밤을 지난 아침의 첫 매수가 나간다."""
    at = await _ruled(hands, order=False)
    asked = at.exchange.queries
    for _ in range(18 * 60 // 5):
        hands.clock.advance(5 * 60.0)
        await at.poll()
        assert await judged(at.desk, SYMBOL_APART) == ""
    assert at.exchange.queries == asked


async def test_failures_in_a_row_are_told_before_the_deadline(hands: Hands) -> None:
    """대가. 물러나는 폴의 때마다의 판정과 알림. 되살아나도 다음 폴까지 막힌다."""
    at = await _ruled(hands)
    seen = []
    with ending(at.desk, REQUEST):
        for wait in (60.0, 120.0, 240.0):
            hands.clock.advance(wait)
            await polled_by(at.desk)
            told = at.desk.titles().count(UNREAD)
            seen.append((await judged(at.desk, SYMBOL_APART), told))
    assert seen == [("", 0), ("", 0), ("", 1)]
    hands.clock.advance(LIMIT - 420.0)
    assert await judged(at.desk, SYMBOL_APART) == ""
    hands.clock.advance(300.0)
    assert await judged(at.desk, SYMBOL_APART) == OVERDUE
    await at.poll()
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_a_poller_that_is_registered_again_keeps_the_deadline(
    hands: Hands,
) -> None:
    """실제 등록이 폴러를 갈아도 앞의 폴러가 읽은 때에서 잰다. 다시 띄우면 다르다."""
    at = await _ruled(hands)
    made = services(at.desk)
    made.config = {"treasury.sync_interval_seconds": 300.0}  # type: ignore[assignment]
    hands.clock.advance(LIMIT)
    with ending(at.desk, CUT):
        assert not await register(at.desk, made)
    assert made.fill_schedulers[ACCOUNT]._read_interval == LIMIT / 2
    assert await judged(at.desk, SYMBOL_APART) == ""
    hands.clock.advance(1.0)
    assert await judged(at.desk, SYMBOL_APART) == OVERDUE
    assert await register(at.desk, made)
    assert await judged(at.desk, SYMBOL_APART) == ""

    desk = await hands.reboot(start=True)
    _limited(desk)
    hands.clock.advance(LIMIT + 1)
    with ending(desk, CUT):
        await polled_by(desk)
    assert await judged(desk, SYMBOL_APART) == UNLOOKED


def test_the_boot_gives_the_poller_the_sync_interval() -> None:
    """등록이 자금의 동기화가 읽는 설정과 기본값을 그대로 읽는다."""
    reads = [
        (site[1], ast.unparse(node))
        for site, node in _nodes({"main.py": _sources()["main.py"]})
        if isinstance(node, ast.Call)
        and any(
            isinstance(arg, ast.Constant)
            and arg.value == "treasury.sync_interval_seconds"
            for arg in node.args
        )
    ]
    read = "s.config.get('treasury.sync_interval_seconds', 300)"
    assert sorted(reads) == [
        ("_init_treasury_sync", read),
        ("_register_fill_scheduler_for_account", read),
    ]


# ── 없는 곳 (U3) ──


async def test_an_account_without_a_poller_has_no_deadline(hands: Hands) -> None:
    at = await revised(hands)
    await place(at, "limit")
    _limited(at.desk)
    hands.clock.advance(2 * LIMIT)
    assert at.desk.tracker.doubts(ACCOUNT) == []
    assert await judged(at.desk, SYMBOL_APART) == ""


async def test_the_default_rules_are_not_stopped(hands: Hands) -> None:
    """국내 계좌에 저절로 붙는 거래 시간 하나만으로는 막지 않는다."""
    at = await _ruled(hands)
    hands.clock.advance(LIMIT + 1)
    assert await judged(at.desk, SYMBOL_APART) == OVERDUE
    at.desk.engine.clear_rules()
    at.desk.engine.add_account_rule(TradingHoursRule("r", {}))
    assert await judged(at.desk, SYMBOL_APART) == ""


# ── 알림 (U4) ──

COUNTED = (REQUEST, LATE, BROKEN, APPLYING, BACKFILL, EXPIRY)


async def _failing(hands: Hands) -> Revised:
    """메우기와 반영에도 닿는 계좌: 체결이 하나 있고 다른 매수가 열려 있다."""
    at = await _ruled(hands)
    await place(at, "limit", symbol="000100")
    first = next(iter(at.exchange.orders))
    at.exchange.fill(4.0, PRICE, odno=first)
    at.desk.forget()
    return at


@pytest.mark.parametrize("end", COUNTED)
async def test_three_failures_of_any_kind_are_told_once(hands: Hands, end: str) -> None:
    """까닭을 가리지 않는다. 6시간마다 다시 나고, 되살아나면 한 번 알리고 그친다."""
    at = await _failing(hands)
    told = at.desk.titles
    with ending(at.desk, end):
        for n in range(1, 6):
            assert await polled_by(at.desk) != ""
            assert told().count(UNREAD) == (n >= 3)
        hands.clock.advance(SIX_HOURS)
        await polled_by(at.desk)
        assert told().count(UNREAD) == 2
    assert NOTICE not in told() and READ not in told()
    for _ in range(4):
        await at.poll()
    assert (told().count(UNREAD), told().count(READ)) == (2, 1)
    assert await judged(at.desk, SYMBOL_APART) == ""


@pytest.mark.parametrize("end", COUNTED)
async def test_the_notice_says_only_what_rested(hands: Hands, end: str) -> None:
    """만료는 어느 꼴에서도 쉰다. 메우기와 만료의 실패에서는 받은 체결이 반영됐다."""
    at = await _failing(hands)
    first = next(iter(await at.desk.open_orders()))
    hands.clock.advance(DAY)
    with ending(at.desk, end):
        for _ in range(3):
            await polled_by(at.desk)
    record = await at.desk.tracker.get(first.order_id)
    assert record is not None and record.is_open, "지난 날의 주문이 열려 있다"
    assert (record.recorded_filled_qty == 4.0) is (end in (BACKFILL, EXPIRY))
    [told] = [n for n in at.desk.seen[NotificationEvent] if n.title == UNREAD]
    assert (
        "체결이 반영되지 않았을 수 있고 지난 날의 주문의 만료가 쉽니다" in told.message
    )
    assert "체결의 반영과" not in told.message


@pytest.mark.parametrize("end", [CUT, NAMELESS])
async def test_a_list_that_did_not_end_keeps_its_own_notice(
    hands: Hands, end: str
) -> None:
    """실제 어댑터가 세는 끊긴 목록이다. 폴의 실패의 알림과 겹치지 않는다."""
    exchange = cut_hands(hands)
    at = Revised(await hands.boot(), exchange)  # type: ignore[arg-type]
    bind(at.desk)
    row = await place(at, "limit")
    exchange.fill(4.0, PRICE)
    if end == NAMELESS:
        row["odno"] = ""
    else:
        exchange.cut = {HISTORY: NO_KEYS}
    for _ in range(4):
        assert await polled_by(at.desk) == "IncompleteListError"
    assert at.desk.titles().count(NOTICE) == 1
    assert UNREAD not in at.desk.titles()


@pytest.mark.parametrize(
    ("between", "told"), [(CUT, 1), (NAMELESS, 0), (WHOLE, 0), (APPLYING, 1)]
)
async def test_what_comes_between_two_failures(
    hands: Hands, between: str, told: int
) -> None:
    """끊긴 목록은 셈을 늘리지도 지우지도 않고, 번호 없는 체결만 있는 목록은 지운다."""
    at = await _failing(hands)
    for end in (REQUEST, REQUEST, between):
        with ending(at.desk, end):
            await polled_by(at.desk)
    assert at.desk.titles().count(UNREAD) == (between == APPLYING)
    with ending(at.desk, LATE):
        await polled_by(at.desk)
    assert at.desk.titles().count(UNREAD) == told


async def test_a_notice_that_was_not_sent_comes_at_the_next_poll(
    hands: Hands,
) -> None:
    at = await _failing(hands)
    unfit = at.desk.poller._unfit
    real, unfit._send = unfit._send, AsyncMock(side_effect=RuntimeError("down"))
    with ending(at.desk, EXPIRY):
        for _ in range(3):
            await polled_by(at.desk)
        assert UNREAD not in at.desk.titles()
        unfit._send = real
        await polled_by(at.desk)
    assert at.desk.titles().count(UNREAD) == 1


async def test_nothing_is_told_after_the_poll_without_an_order(hands: Hands) -> None:
    """물을 주문이 없는 폴은 알리지 않고 지운다. 뒤의 실패는 처음부터 센다."""
    at = await _failing(hands)
    with ending(at.desk, REQUEST):
        for _ in range(3):
            await polled_by(at.desk)
    assert at.desk.titles().count(UNREAD) == 1
    for order in await at.desk.open_orders():
        await at.desk.tracker.mark_terminal(order.order_id, "rejected")
    at.desk.forget()
    asked = at.exchange.queries
    await at.poll()
    assert at.exchange.queries == asked
    assert at.desk.titles() == []


async def test_a_catch_up_that_fails_three_times_is_told_at_once(
    hands: Hands, monkeypatch: pytest.MonkeyPatch
) -> None:
    """대가. 기동의 카치업이 세 번 모두 실패하면 바로 난다."""
    at = await _failing(hands)
    monkeypatch.setattr("ante.broker.fill_scheduler.CATCH_UP_BACKOFF_BASE", 0.0)
    with ending(at.desk, REQUEST):
        assert not (await within(at.desk.poller.catch_up_once())).succeeded
    assert at.desk.titles().count(UNREAD) == 1


async def test_the_breaker_and_the_failures_are_each_told_once(hands: Hands) -> None:
    """대가. 증권사의 이력이 모두 5xx면 차단기의 알림에 이 알림이 더해진다."""
    at = await _failing(hands)
    bind(at.desk)
    get = at.exchange.get
    _break(at)
    for _ in range(6):
        await polled_by(at.desk)
        hands.clock.advance(61.0)
    assert at.desk.titles().count(UNREAD) == 1
    assert at.desk.titles().count("서킷 브레이커 차단") == 1
    at.exchange.get = get  # type: ignore[method-assign]
    at.desk.forget()
    for _ in range(3):
        await at.poll()
    assert sorted(at.desk.titles()) == sorted(
        ["서킷 브레이커 복구", READ, "체결 완료 (매수)"]
    )


async def test_a_dead_loop_is_told_by_the_refusal(hands: Hands) -> None:
    """폴의 루프가 멎으면 폴의 알림은 없지만 막힌 매수의 알림이 난다."""
    at = await _ruled(hands)
    at.desk.forget()
    hands.clock.advance(LIMIT + 1)
    for _ in range(2):
        buy = replace(signal("limit", quantity=1.0), symbol=ELSEWHERE)
        await at.desk.give(buy)
    notices = at.desk.seen[NotificationEvent]
    assert [n.title for n in notices] == ["체결을 다 반영하지 못해 매수를 내지 않음"]
    assert "기한 안에 끝까지 읽지 못했습니다" in notices[0].message
