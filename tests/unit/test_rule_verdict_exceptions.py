"""규칙의 판정의 길에서 난 예외는 거부로 끝난다 (#3901).

갈래마다(``_rule_verdict_scenarios``) 그 판정이 부르는 호출을 처음부터 끝까지 세고,
호출 하나하나에서 예외를 낸다. 호출의 목록은 실행에서 나오므로 새 호출은 표에 저절로
든다. 칸마다 나간 승인, 거부, 증권사에 간 요청을 본다.

예외가 거부의 사유 하나(``NEW_ERROR``, ``MODIFY_ERROR``)로 끝나지 않는 호출은 아래의
닫힌 목록뿐이다. 목록에 없는 호출이 다른 결과를 내면 실패한다.

- ``FILLED``: ``rule-engine/07`` 이 매도와 정정에 ``0.0`` 의 채움을 정한 조회. 매수는
  제 사유로 거부한다.
- ``ACCOUNT_FIELDS``: ``RuleContext`` 의 필드 설명이 기본값을 정한 계좌의 필드.
- ``OWN_REASON``: 실패의 사유를 스펙이 따로 정한 조회.
- ``WORDING``: 사유의 글을 만드는 변환. 대신하는 글이 들어갈 뿐 판정은 같다.
- ``DEVICE``: 예외를 거부로 끝내는 장치 자체의 호출. 이것이 실패한 정정은 승인이
  없으므로 게이트웨이가 ``modify_not_approved`` 하나로 거부한다(#3911).
- ``UNSAID``: 거부의 사유를 만들고 내는 자리. 그 정정은 나가지 않지만 전략이 사유를
  받지 못한다(실제 버스의 발행은 예외를 올리지 않는다).
- ``Marks.aside``: 시세 조회의 태스크가 끝난 뒤의 정리. 판정은 결과를 따로 읽는다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from ante.account.models import Account, AccountStatus
from ante.eventbus.events import NotificationEvent, OrderModifyRejectedEvent
from ante.rule.base import RuleResult
from tests.unit._rule_verdict_rig import (
    BUDGET,
    MODIFY,
    MODIFY_ERROR,
    NEW,
    NEW_ERROR,
    POSITIONS,
    REALIZED,
    SNAPSHOT,
    SUMMARY,
    Bench,
    Marks,
    Seen,
    Site,
    bench,
    instrument,
)
from tests.unit._rule_verdict_scenarios import (
    HOUR_AGO,
    SCENARIOS,
    Scenario,
    leave_open,
    nothing_held,
)

type Call = tuple[str, str]

FILLED: dict[Call, str] = {
    ("_query_treasury_data", "self._treasury.get_summary("): "treasury_unavailable",
    ("_query_treasury_data", "summary.get("): "treasury_unavailable",
    ("_query_treasury_data", "self._treasury.get_budget("): "treasury_unavailable",
    (
        "_query_treasury_data",
        "self._treasury.get_prev_day_snapshot(",
    ): "treasury_unavailable",
    ("_query_treasury_data", "today.isoformat("): "treasury_unavailable",
    (
        "_query_order_symbol_position",
        "self._trade_service.get_positions(",
    ): "positions_unavailable",
    ("_query_order_symbol_position", "list(positions)"): "positions_unavailable",
    (
        "_query_daily_realized_pnl",
        "service.get_realized_pnl(",
    ): "positions_unavailable",
}
ACCOUNT_FIELDS: set[Call] = {
    ("_on_order_request", "self._account_service.get("),
    ("_on_order_modify", "self._account_service.get("),
}
OWN_REASON: dict[Call, str] = {
    (
        "_resolve_account_meta",
        "self._account_service.get(",
    ): "account_not_ready: account_metadata_unavailable",
    (
        "_count_filled_orders",
        "service.count_filled_orders(",
    ): "account_not_ready: positions_unavailable",
    ("_fetch_market_price", "resolver("): "market_buy_quote_unavailable: ",
}
WORDING: set[Call] = {
    ("_safe_repr", "render("),
    ("_safe_order_id", "str("),
}
DEVICE: set[Call] = {
    ("_consume", ""),
    ("_refuse_failed_modify", "_consume("),
    ("guarded", "refuse("),
}
UNSAID: set[Call] = {
    ("_reject_modify", "OrderModifyRejectedEvent("),
    ("_reject_modify", "self._eventbus.publish("),
}

UNREACHED: dict[Call, str] = {
    ("_safe_str", "repr("): "문자열이 아닌 값의 글",
    ("_safe_str", "type("): "글로 바꿀 수 없는 값의 글",
    ("_safe_repr", "type("): "글로 바꿀 수 없는 값의 글",
    ("_safe_order_id", "repr("): "글로 바꿀 수 없는 값의 글",
    ("_safe_order_id", "type("): "글로 바꿀 수 없는 값의 글",
    ("_exception_detail", "type("): "글이 빈 예외의 글",
    ("_order_type_refusal_reason", "_safe_repr("): "문자열이 아닌 유형의 글",
    ("_join_market_price", "entry[0].done("): "같은 종목의 시세를 함께 묻는 때",
    ("_tell_refusal", "logger.exception("): "거부를 낸 뒤의 알림의 실패",
    ("_tell_refusal", "_safe_str(event.bot_id)"): "거부를 낸 뒤의 알림의 실패",
    ("guarded", "logger.exception("): "거부를 부르다 난 예외",
    ("guarded", "getattr("): "거부를 부르다 난 예외",
    ("guarded", "_safe_str("): "거부를 부르다 난 예외",
}
"""표의 갈래가 예외 없이 돌 때 부르지 않는 호출."""


def _listed(site: Site, calls: Any) -> Call | None:
    """그 호출이 목록의 것이면 목록의 열쇠."""
    for function, start in calls:
        if site.function == function and site.call.startswith(start):
            return function, start
    return None


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[Bench]:
    async with bench(tmp_path / "ledger.db") as opened:
        yield opened


async def _walk(made: Bench, marks: Marks, scenario: Scenario) -> list[int]:
    """예외 없이 한 번 돌아 그 갈래가 부르는 호출을 차례로 준다."""
    if scenario.prepare is not None:
        await scenario.prepare(made)
    made.reset()
    event = scenario.ready(made)
    with marks.raising():
        await made.publish(event)
    return list(marks.hit)


class _Cell:
    """호출 하나에서 예외를 낸 칸. 예외의 직전까지 나간 것을 함께 둔다."""

    def __init__(self, scenario: Scenario, made: Bench, marks: Marks) -> None:
        self.scenario, self.made, self.marks = scenario, made, marks
        self.claimed = False
        self.side = ""
        self.early: Seen | None = None
        self.seen: Seen | None = None

    async def run(self, turn: int | None, **options: Any) -> _Cell:
        self.made.reset()
        event = self.scenario.ready(self.made)
        self.side = getattr(event, "side", "")

        def fired() -> None:
            self.early = self.made.so_far(event)
            self.claimed = getattr(event, "_consumed", False)

        self.marks.on_fire = fired
        with self.marks.raising(turn, **options):
            try:
                await self.made.publish(event)
            finally:
                self.seen = self.made.last
        return self

    @property
    def decided(self) -> bool:
        """예외가 나기 전에 판정이 이미 났다."""
        assert self.early is not None
        return self.claimed or self.early.outcome != (0, 0, [])

    @property
    def exploded(self) -> bool:
        """룰이 이미 예외를 내, 거부를 부르는 장치의 안에서 또 예외가 나는 칸이다."""
        return self.scenario.name == "exploded"

    @property
    def evaluated(self) -> int:
        return len(self.made.scripted.seen) if self.made.scripted else 0


def _problem(
    cell: _Cell, site: Site, base: tuple[Any, int], *, aside: bool
) -> str | None:
    """그 칸의 결과가 불변식과 어긋나면 그 까닭."""
    assert cell.seen is not None and cell.early is not None
    if not cell.marks.fired:
        return "예외를 내지 못했다"
    lane, outcome = cell.scenario.lane, cell.seen.outcome
    error = NEW_ERROR if lane == NEW else MODIFY_ERROR
    refused = (0, 0, [error])
    if cell.decided:
        return _after_the_verdict(cell, site, error)
    if cell.exploded and lane == MODIFY and _listed(site, DEVICE):
        wanted = (0, 0, ["modify_not_approved"])
        return None if outcome == wanted else f"장치의 실패: {outcome}"
    if site.function in ("guarded", "_refuse_failed_request", "_refuse_failed_modify"):
        return None if outcome in (refused, (0, 0, [])) else f"거부의 뒤: {outcome}"
    if cell.exploded and outcome == (0, 0, []):
        return None
    if aside or _listed(site, WORDING):
        same = (*outcome[:2], len(outcome[2])) == (*base[0][:2], len(base[0][2]))
        return None if same else f"글의 변환: {outcome}"
    filled = _listed(site, FILLED)
    if _listed(site, ACCOUNT_FIELDS) or (
        filled and (lane == MODIFY or cell.side == "sell")
    ):
        same = (outcome, cell.evaluated) == base
        return None if same else f"채운 값의 판정: {outcome} {cell.evaluated}"
    if site.function == "_await_or_nan":
        return None if outcome[:2] == (0, 0) or outcome == base[0] else f"{outcome}"
    if filled:
        reasons = {f"account_not_ready: {name}" for name in FILLED.values()}
        kept = outcome[:2] == (0, 0) and len(outcome[2]) == 1
        return None if kept and set(outcome[2]) <= reasons else f"{outcome}"
    own = _listed(site, OWN_REASON)
    if own:
        kept = outcome[:2] == (0, 0) and len(outcome[2]) == 1
        said = kept and outcome[2][0].startswith(OWN_REASON[own])
        return None if said else f"제 사유: {outcome}"
    return None if outcome == refused else f"{outcome}"


def _after_the_verdict(cell: _Cell, site: Site, error: str) -> str | None:
    """판정이 난 뒤의 예외: 판정은 바뀌지 않고 정정의 거부는 하나다."""
    assert cell.seen is not None and cell.early is not None
    before, after = cell.early, cell.seen
    kept = [before.reasons]
    if cell.scenario.lane == NEW:
        kept.append([*before.reasons, error])
    elif not (after.reasons or _listed(site, UNSAID) or cell.exploded):
        return "거부의 사유가 없다"
    if after.reasons not in kept:
        return f"판정의 뒤의 거부: {after.reasons}"
    if after.validated != before.validated or after.sent != before.validated:
        return f"판정의 뒤의 승인과 요청: {after.outcome}"
    return None


@pytest.mark.parametrize("scenario", SCENARIOS, ids=str)
async def test_an_exception_at_any_call_ends_in_a_refusal(
    made: Bench, scenario: Scenario
) -> None:
    """어느 호출의 예외도 승인이나 판정 없는 통과로 끝나지 않는다."""
    marks = instrument(made)
    path = await _walk(made, marks, scenario)
    base_cell = await _Cell(scenario, made, marks).run(None)
    assert base_cell.seen is not None
    base = (base_cell.seen.outcome, base_cell.evaluated)
    assert marks.hit == path
    aside = set(marks.aside)
    problems = []
    for turn, mark in enumerate(path):
        site = marks.sites[mark]
        cell = await _Cell(scenario, made, marks).run(turn)
        problem = _problem(cell, site, base, aside=turn in aside)
        if problem is not None:
            problems.append(f"{turn} {str(site)[:120]} → {problem}")
    assert problems == []


@pytest.mark.parametrize("scenario", SCENARIOS, ids=str)
async def test_a_call_that_always_fails_never_opens_the_way(
    made: Bench, scenario: Scenario
) -> None:
    """같은 호출이 부를 때마다 실패해도 승인도 요청도 없다."""
    marks = instrument(made)
    path = await _walk(made, marks, scenario)
    passable = [WORDING, ACCOUNT_FIELDS, FILLED, {("_await_or_nan", "")}]
    opened = []
    aside = {path[turn] for turn in marks.aside}
    for mark in dict.fromkeys(path):
        site = marks.sites[mark]
        if mark in aside or any(_listed(site, calls) for calls in passable):
            continue
        cell = await _Cell(scenario, made, marks).run(None, always=mark)
        assert cell.seen is not None and cell.early is not None
        if cell.seen.validated > cell.early.validated or (
            cell.seen.sent and not cell.early.validated
        ):
            opened.append(f"{str(site)[:120]} → {cell.seen.outcome}")
    assert opened == []


@pytest.mark.parametrize("scenario", SCENARIOS, ids=str)
async def test_a_cancellation_is_raised_as_it_is(
    made: Bench, scenario: Scenario
) -> None:
    """취소는 거부로 바꾸지 않고 그대로 올린다. 그 뒤로 승인도 요청도 없다."""
    marks = instrument(made)
    path = await _walk(made, marks, scenario)
    aside = set(marks.aside)
    kept = []
    for turn, mark in enumerate(path):
        site = marks.sites[mark]
        if turn in aside or site.function == "_fetch_market_price":
            continue
        cell = _Cell(scenario, made, marks)
        try:
            await cell.run(turn, error=asyncio.CancelledError)
        except asyncio.CancelledError:
            assert cell.seen is not None and cell.early is not None
            if cell.seen.outcome == cell.early.outcome:
                continue
        kept.append(str(site)[:120])
    assert kept == []


async def test_the_scenarios_go_through_every_call_of_the_verdict(
    tmp_path: Path,
) -> None:
    """갈래가 지나는 함수의 호출은 모두 표에 들거나 닫힌 목록에 있다."""
    reached: set[int] = set()
    sites: tuple[Site, ...] = ()
    for number, scenario in enumerate(SCENARIOS):
        async with bench(tmp_path / f"{number}.db") as made:
            marks = instrument(made)
            sites = marks.sites
            reached |= set(await _walk(made, marks, scenario))
    functions = {sites[mark].function for mark in reached}
    assert {"_on_order_request", "_on_order_modify", "evaluate"} <= functions
    missed = [
        site
        for mark, site in enumerate(sites)
        if mark not in reached and site.function in functions
    ]
    assert [str(s) for s in missed if not _listed(s, UNREACHED)] == []
    assert {_listed(s, UNREACHED) for s in missed} == set(UNREACHED)


# ── 채운 값으로 판정이 돈다 ──

HEALTHY = {
    "total_pnl": 11.0,
    "total_asset": 5_000_000.0,
    "total_exposure": 13.0,
    "bot_allocated_budget": 1_000_000.0,
    "prev_day_total_asset": 4_000_000.0,
    "daily_pnl": -17.0,
}
EMPTIED = {
    SUMMARY: {"total_pnl", "total_asset", "total_exposure"},
    BUDGET: {"bot_allocated_budget"},
    SNAPSHOT: {"prev_day_total_asset"},
    POSITIONS: {"unrealized_pnl"},
    REALIZED: {"daily_pnl"},
}


async def _event(made: Bench, lane: str, side: str) -> Callable[[], Any]:
    if lane == MODIFY:
        await made.rest(side)
        return made.modify
    return lambda: made.request(side)


def _sent_on(lane: str) -> tuple[int, int, list[str]]:
    """통과한 새 주문과 정정의 결과."""
    return (1 if lane == NEW else 0), 1, []


@pytest.mark.parametrize("name", list(EMPTIED))
@pytest.mark.parametrize(
    ("lane", "side"), [(NEW, "sell"), (MODIFY, "sell"), (MODIFY, "buy")]
)
async def test_a_failed_input_is_filled_and_the_rules_still_judge(
    made: Bench, lane: str, side: str, name: str
) -> None:
    """매도와 정정은 실패한 조회만 ``0.0`` 으로 채우고, 룰의 결과대로 끝난다."""
    event = await _event(made, lane, side)
    unrealized = (100.0 if lane == NEW else 90.0) * 3.0
    healthy = {**HEALTHY, "unrealized_pnl": unrealized}
    for result, outcome in (
        (RuleResult.PASS, _sent_on(lane)),
        (RuleResult.REJECT, (0, 0, ["scripted reject"])),
    ):
        made.reset()
        made.inputs.fail = {name}
        rule = made.rule(result)
        assert (await made.publish(event())).outcome == outcome
        [context] = rule.seen
        expected = {k: 0.0 if k in EMPTIED[name] else v for k, v in healthy.items()}
        assert {k: getattr(context, k) for k in healthy} == expected


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_missing_account_fields_keep_their_defaults_and_the_rules_judge(
    made: Bench, lane: str, side: str
) -> None:
    """상태를 확인한 뒤의 계좌 조회만 실패하면 필드의 기본값으로 판정한다.

    매수에도 걸린다. 통화와 거래 시간이 기본값과 다른 계좌를 열기 전에 다시 볼
    한계다(에픽 #3848).
    """
    event = await _event(made, lane, side)
    account: Account = made.desk.account
    account.currency, account.timezone = "USD", "America/New_York"
    account.trading_hours_start, account.trading_hours_end = "09:30", "16:00"
    # 달러로 저장된 국내 계좌의 통화는 원화다 (#3920)
    own = ("KRW", "09:30", "16:00", "America/New_York", "active")
    default = ("KRW", "09:00", "15:30", "Asia/Seoul", "active")
    for fail_from, fields in ((0, own), (2, default)):
        for result, outcome in (
            (RuleResult.PASS, _sent_on(lane)),
            (RuleResult.REJECT, (0, 0, ["scripted reject"])),
        ):
            made.reset()
            made.accounts.fail_from = fail_from
            rule = made.rule(result)
            assert (await made.publish(event())).outcome == outcome
            [c] = rule.seen
            assert fields == (
                c.currency,
                c.trading_hours_start,
                c.trading_hours_end,
                c.timezone,
                c.account_status,
            )


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_the_currency_of_a_fake_account_is_read_or_falls_back_to_won(
    made: Bench, lane: str, side: str
) -> None:
    """가짜 증권사의 달러 계좌는 저장된 통화가 문맥에 닿고, 읽지 못하면 원화다."""
    event = await _event(made, lane, side)
    account: Account = made.desk.account
    account.broker_type, account.exchange, account.currency = "mock", "US", "USD"
    for fail_from, currency in ((0, "USD"), (2, "KRW")):
        for result, outcome in (
            (RuleResult.PASS, _sent_on(lane)),
            (RuleResult.REJECT, (0, 0, ["scripted reject"])),
        ):
            made.reset()
            made.accounts.fail_from = fail_from
            rule = made.rule(result)
            assert (await made.publish(event())).outcome == outcome
            [context] = rule.seen
            assert context.currency == currency


# ── 처리기의 밖에서 막거나 정한 결과가 있는 조회 ──


@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_an_unreadable_account_status_is_refused(made: Bench, lane: str) -> None:
    """계좌의 상태를 읽지 못하면 제 사유로 거부한다."""
    event = await _event(made, lane, "sell")
    made.reset()
    made.accounts.fail_from = 1
    seen = await made.publish(event())
    assert seen.outcome == (0, 0, ["account_status_unavailable"])


@pytest.mark.parametrize("name", ["active_trading_ready", "is_ready"])
async def test_an_unreadable_readiness_is_refused(
    made: Bench, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """준비 상태의 조회가 예외를 내면 막는다."""

    def broken(*_: Any, **__: Any) -> bool:
        raise RuntimeError("준비 상태를 읽지 못함")

    monkeypatch.setattr(made.engine._runtime_readiness, name, broken)
    seen = await made.publish(made.request("sell"))
    assert seen.outcome == (0, 0, ["account_not_ready"])


@pytest.mark.parametrize("submitted_at", ["어제", "2026-12-29T00:00:00", ""])
async def test_an_unreadable_submit_time_does_not_hold_the_buy(
    made: Bench, submitted_at: str
) -> None:
    """제출 시각을 읽지 못한 미복구 매수는 새 매수를 막지 않는다(스펙이 정한 결과)."""
    await leave_open(made, submitted_at)
    nothing_held(made)
    assert (await made.publish(made.request("buy"))).outcome == (1, 1, [])


async def test_a_readable_submit_time_holds_the_buy(made: Bench) -> None:
    """대조: 읽을 수 있는 한 시간 전의 제출 시각은 새 매수를 막는다."""
    await leave_open(made, HOUR_AGO)
    nothing_held(made)
    seen = await made.publish(made.request("buy"))
    assert seen.outcome[:2] == (0, 0)
    assert seen.reasons[0].startswith("Unrecovered buy guard")


# ── 값 때문에 나는 예외 ──


@pytest.mark.parametrize("change", ["snapshot", "realized"])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_an_input_of_a_wrong_shape_is_refused(
    made: Bench, lane: str, side: str, change: str
) -> None:
    """조회는 성공했으나 다룰 수 없는 값이면 거부한다."""
    event = await _event(made, lane, side)
    made.reset()
    setattr(made.inputs, change, ["사전이 아님"] if change == "snapshot" else 10**400)
    seen = await made.publish(event())
    assert seen.outcome == (0, 0, [NEW_ERROR if lane == NEW else MODIFY_ERROR])


# ── 정정의 주문 기록 ──


async def test_an_unreadable_order_record_refuses_the_modify(
    made: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """주문 기록을 읽지 못한 정정은 거부되고, 전략이 까닭을 받는다."""

    async def broken(order_id: str) -> None:
        raise RuntimeError("기록을 읽지 못함")

    await made.rest("sell")
    monkeypatch.setattr(
        made.engine, "_order_tracker", type("T", (), {"get": staticmethod(broken)})
    )
    seen = await made.publish(made.modify())
    seen.assert_addressed()
    assert seen.outcome == (0, 0, [MODIFY_ERROR])
    assert [(u["status"], u["reason"]) for u in seen.updates] == [
        ("modify_rejected", MODIFY_ERROR)
    ]
    [rejected] = seen.of(OrderModifyRejectedEvent)
    assert (rejected.symbol, rejected.side, rejected.price) == ("", "", 990.0)
    record = await made.desk.tracker.get(made.order_id)
    assert record is not None and record.status == "open"


@pytest.mark.parametrize(
    ("state", "own"),
    [
        ("suspended", "account_suspended"),
        ("unreadable", "account_status_unavailable"),
    ],
)
async def test_an_unreadable_record_hides_the_account_status_of_the_refusal(
    made: Bench, monkeypatch: pytest.MonkeyPatch, state: str, own: str
) -> None:
    """한계: 계좌의 상태로 막힐 정정도 주문 기록을 읽지 못하면 그 거부 하나로 끝난다.

    계좌 상태의 사유와 운영자 알림은 나가지 않는다. 기록을 읽으면 둘 다 나간다.
    """

    async def broken(order_id: str) -> None:
        raise RuntimeError("기록을 읽지 못함")

    await made.rest("sell")
    if state == "suspended":
        made.desk.account.status = AccountStatus.SUSPENDED
    else:
        made.accounts.fail_from = 1
    seen = await made.publish(made.modify())
    assert (seen.outcome, len(seen.of(NotificationEvent))) == ((0, 0, [own]), 1)

    monkeypatch.setattr(
        made.engine, "_order_tracker", type("T", (), {"get": staticmethod(broken)})
    )
    seen = await made.publish(made.modify())
    assert (seen.outcome, len(seen.of(NotificationEvent))) == (
        (0, 0, [MODIFY_ERROR]),
        0,
    )


@pytest.mark.parametrize("record", ["none", "other_account", "no_tracker"])
async def test_an_absent_order_record_is_judged_without_symbol_and_side(
    made: Bench, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """기록이 없거나 다른 계좌의 것이거나 추적기가 없으면 빈 채로 판정한다."""
    await made.rest("sell")
    real = await made.desk.tracker.get(made.order_id)
    assert real is not None

    class Tracker:
        async def get(self, order_id: str) -> Any:
            if record == "none":
                return None
            return type("R", (), {"account_id": "other", "symbol": "X", "side": "buy"})

    monkeypatch.setattr(
        made.engine, "_order_tracker", None if record == "no_tracker" else Tracker()
    )
    rule = made.rule(RuleResult.REJECT)
    assert (await made.publish(made.modify())).outcome == (0, 0, ["scripted reject"])
    assert [(c.symbol, c.side) for c in rule.seen] == [("", "")]


# ── 남의 이벤트 ──


@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_another_accounts_event_is_left_alone(made: Bench, lane: str) -> None:
    """판정할 수 없는 엔진도 다른 계좌의 이벤트는 거부하지 않는다."""
    made.engine._resolve_account_status = None
    made.engine.mark_rules_unavailable("read_error")
    event = (
        made.request("sell", account_id="other")
        if lane == NEW
        else made.modify(account_id="other", order_id="o-1")
    )
    handler = made.engine._on_order_request
    if lane == MODIFY:
        handler = made.engine._on_order_modify
    before = len(made._events)
    await handler(event)
    assert made._events[before:] == []
    assert not hasattr(event, "_consumed")
