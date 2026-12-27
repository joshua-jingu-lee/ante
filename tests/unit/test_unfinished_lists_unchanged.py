"""목록이 끝까지 오지 않아도 달라지지 않는 것 셋 (#3933, #3939).

이 표는 고치기 전의 코드에서 먼저 초록이었다: 계좌의 준비 상태와 매도, 받은 행이
말하는 스톱지정가의 알림 넷, 받은 체결의 반영. 이름을 적은 예외는 하나다 —
``KEY_NOT_TEXT_IS_READY``.
"""

from __future__ import annotations

import asyncio
import itertools
from typing import Any
from unittest.mock import AsyncMock

import pytest

import ante.broker.fill_scheduler as fill_scheduler_module
import ante.main as main_module
from ante.broker.exceptions import APIError
from tests.unit._kis_wire import Wire, adapter
from tests.unit._stop_limit_bench import (
    ENDED,
    MISSING,
    PRICE,
    UNKNOWN,
    Alerts,
    Bench,
    Raw,
    bench,
    filled,
    own,
    stranger,
    told,
)
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, hands, signal
from tests.unit._unfinished_rig import (
    ACCOUNT,
    CUTS,
    EMPTY_FIRST,
    FULL_PAGE,
    HISTORY,
    HOLDINGS,
    KEY_NOT_TEXT,
    LAST_PAGE,
    LOT,
    NEXT_KEY,
    NO_KEYS,
    NO_SLOT,
    UNSAID,
    CutExchange,
    cut_hands,
    poll_through,
    register,
    sells,
    services,
)

__all__ = ["bench", "hands"]

KEY_NOT_TEXT_IS_READY = True
"문자열이 아닌 연속 키로 끝난 기동이 준비되는지. #3933이 거짓에서 참으로 바꾼다."

LONGEST_WAIT = {
    (HISTORY, NO_KEYS): 1.15,
    (HISTORY, LAST_PAGE): 1.15,
    (HOLDINGS, NO_KEYS): 1.15,
    (HOLDINGS, LAST_PAGE): 2.3,
}
"조회 사이에 낸 주문이 줄에서 가장 오래 기다린 초. 고치기 전에 잰 값이다."


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fill_scheduler_module, "CATCH_UP_BACKOFF_BASE", 0.0)


# ── 준비 상태와 매도 ──


async def _boot(hands: Hands, name: str) -> tuple[Desk, CutExchange]:
    """보유 하나와 열린 주문 하나가 있는 계좌."""
    exchange = cut_hands(hands, is_paper=name == HOLDINGS)
    desk = await hands.boot()
    await desk.hold()
    exchange.holding = None
    exchange.positions = {SYMBOL: LOT}
    await desk.give(signal("limit", quantity=1.0))
    assert len(await desk.open_orders()) == 1
    return desk, exchange


def _ready(desk: Desk) -> bool:
    registry = desk.gateway._runtime_readiness
    assert registry is not None
    return registry.active_trading_ready(
        ACCOUNT,
        broker_type=desk.account.broker_type,
        trading_mode=desk.account.trading_mode,
    )


@pytest.mark.parametrize("name", [HISTORY, HOLDINGS])
@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("start", ["boot", "after_another_error", "self_healing"])
async def test_the_account_trades_after_a_boot_with_an_unfinished_list(
    hands: Hands, name: str, shape: str, start: str
) -> None:
    desk, exchange = await _boot(hands, name)
    made = services(desk)
    if start == "self_healing":
        exchange.failures = [APIError("가짜 거부") for _ in range(3)]
        assert await register(desk, made) is False
        assert not _ready(desk)
    exchange.cut = {name: shape}
    if start == "after_another_error":
        exchange.failures = [APIError("가짜 거부")]
    try:
        if start == "self_healing":
            await main_module._self_healing_recover_account(made, desk.account)
        else:
            await register(desk, made)
    finally:
        for scheduler in made.fill_schedulers.values():
            await scheduler.stop()

    expected = shape != KEY_NOT_TEXT or KEY_NOT_TEXT_IS_READY
    assert name in exchange.asked
    assert (_ready(desk), await sells(desk)) == (expected, expected)


@pytest.mark.parametrize("failure", ["refused", "timeout", "broken_row"])
async def test_any_other_error_still_stops_the_account(
    hands: Hands, failure: str
) -> None:
    desk, exchange = await _boot(hands, HISTORY)
    made = services(desk)
    if failure == "refused":
        exchange.failures = [APIError("가짜 거부") for _ in range(3)]
    elif failure == "timeout":
        exchange.failures = [TimeoutError() for _ in range(9)]
    else:
        list(exchange.orders.values())[-1].row["tot_ccld_qty"] = ["1"]

    assert await register(desk, made) is False
    assert (_ready(desk), await sells(desk)) == (False, False)
    assert ACCOUNT in made.fill_catch_up_failed_accounts


@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("name", [HISTORY, HOLDINGS])
async def test_a_broken_row_in_an_unfinished_list_still_stops_the_account(
    hands: Hands, name: str, shape: str
) -> None:
    """행이 깨진 응답은 끝까지 왔는지와 무관하게 준비를 막는다."""
    desk, exchange = await _boot(hands, name)
    made = services(desk)
    exchange.cut = {name: shape}
    if name == HISTORY:
        list(exchange.orders.values())[-1].row["tot_ccld_qty"] = ["1"]
    else:
        rows = exchange._rows

        def broken(asked: str) -> list[dict[str, Any]]:
            found = rows(asked)
            return [{**r, "hldg_qty": ["1"]} for r in found] if asked == name else found

        exchange._rows = broken  # type: ignore[method-assign]

    assert await register(desk, made) is False
    assert (_ready(desk), await sells(desk)) == (False, False)


# ── 받은 행이 말하는 알림 넷 ──

_WHOLE = ""
_REJECTED = own(rjct_qty="10")
_CANCELLED = own(cncl_yn="Y")
_CANCEL_ROW = own("0000000009", orgn_odno="1", cncl_yn="Y")
_STRANGE_PRICE = own(stpm_cndt_pric="800")

EVIDENCE: dict[str, tuple[list[Raw], list[Alerts]]] = {
    "rejected": ([_REJECTED], [[(ENDED, ("1",))], [], [], []]),
    "cancelled": ([_CANCELLED], [[], [(ENDED, ("1",))], [], []]),
    "cancel_row": ([own(), _CANCEL_ROW], [[], [(ENDED, ("1",))], [], []]),
    "stop_price": ([_STRANGE_PRICE], [[(PRICE, ("1",))], [], [], []]),
    "blank_price": ([own(stpm_cndt_pric="")], [[(PRICE, ("1",))], [], [], []]),
    "filled_at_another_price": (
        [filled(stpm_cndt_pric="800")],
        [[(PRICE, ("1",))], [], [], []],
    ),
    "unknown_fill": ([own(), stranger()], [[], [(UNKNOWN, ("1",))], [], []]),
    "unknown_linked": (
        [own(), stranger(orgn_odno="1")],
        [[(UNKNOWN, ("1",))], [], [], []],
    ),
}
"받은 행과, 그 행이 이어서 네 번 올 때 폴마다 나는 알림."


def answer(bench: Bench, rows: list[Raw], shape: str) -> None:
    """다음 폴의 이력. ``shape`` 가 비면 끝까지 온다."""
    front = {"ctx_area_fk100": "front"}
    given: dict[str, Any] = {"rt_cd": "0", "output1": rows}
    empty = {**given, "output1": []}
    first, rest = {
        _WHOLE: ((given, "D"), None),
        NO_KEYS: ((given, "F"), None),
        LAST_PAGE: ((given | front, "F"), (empty | front, "F")),
        KEY_NOT_TEXT: ((given | {"ctx_area_fk100": ["front"]}, "F"), None),
        EMPTY_FIRST: ((empty | front, "F"), (given, "D")),
        NEXT_KEY: ((given | {"ctx_area_nk100": "back"}, ""), None),
        FULL_PAGE: ((given | {"output1": [*rows, *[{"odno": ""}] * 100]}, ""), None),
        NO_SLOT: ((given | front, "F"), ({"rt_cd": "0"}, "D")),
    }[shape]

    async def reply(*_: Any, params: Any, **__: Any) -> tuple[dict[str, Any], str]:
        if not params["CTX_AREA_FK100"]:
            return first
        assert rest is not None
        return rest

    bench.broker._request_with_cont = reply


async def told_by_a_poll(bench: Bench) -> Alerts:
    """폴을 한 번 돌려 그 폴이 낸 알림(「내역에 없음」은 뺀다). 폴의 오류는 삼킨다."""
    bench.clock.advance(60.0)
    before = len(bench.alerts)
    try:
        await bench.scheduler._poll_and_apply()
    except APIError:
        pass
    return [alert for alert in told(bench.alerts[before:]) if alert[0] != MISSING]


@pytest.mark.parametrize("evidence", EVIDENCE)
@pytest.mark.parametrize("shape", [NO_KEYS, LAST_PAGE, *UNSAID])
async def test_received_rows_tell_the_same_alerts(
    bench: Bench, evidence: str, shape: str
) -> None:
    """끝까지 온 폴과 오지 않은 폴이 어떤 차례로 섞여도 같은 폴에서 같은 알림이 난다."""
    rows, expected = EVIDENCE[evidence]
    bench.broker = adapter(Wire())
    wrong = []
    for number, polls in enumerate(itertools.product((shape, _WHOLE), repeat=4)):
        await bench.db.execute("DELETE FROM order_tracker")
        await bench.order(order_id=f"ord-{number}")
        bench.scheduler = bench.new_scheduler()
        seen = []
        for poll in polls:
            answer(bench, rows, poll)
            seen.append(await told_by_a_poll(bench))
        if seen != expected:
            wrong.append((polls, seen))
    assert wrong == []


@pytest.mark.parametrize("shape", [NO_KEYS, LAST_PAGE, *UNSAID])
async def test_an_alert_that_could_not_be_published_is_told_by_the_next_unfinished_poll(
    bench: Bench, shape: str
) -> None:
    await bench.order()
    bench.broker = adapter(Wire())
    bus = AsyncMock()
    bus.publish.side_effect = [RuntimeError("가짜 발행 실패"), None]
    bench.scheduler = bench.new_scheduler(eventbus=bus)
    answer(bench, [_REJECTED], shape)
    for _ in range(3):
        await told_by_a_poll(bench)
    assert [call.args[0].title for call in bus.publish.await_args_list] == [ENDED] * 2


# ── 받은 체결 ──


@pytest.mark.parametrize("shape", [NO_KEYS, LAST_PAGE, *UNSAID])
@pytest.mark.parametrize(
    ("quantity", "reserved"), [(0.0, 10_001.5), (4.0, 6_001.5), (LOT, 0.0)]
)
async def test_received_fills_are_applied_once(
    hands: Hands, shape: str, quantity: float, reserved: float
) -> None:
    """받은 쪽의 체결은 그 폴에서 한 번 반영되고 되풀이해도 늘지 않는다."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    await desk.give(signal("limit"))
    (order,) = await desk.open_orders()
    exchange.cut = {HISTORY: shape}
    if quantity:
        exchange.fill(quantity)

    for _ in range(3):
        await poll_through(desk)
        record = await desk.tracker.get(order.order_id)
        assert record is not None
        assert record.recorded_filled_qty == quantity
        held = await desk.positions.get_positions(desk.bot.bot_id)
        assert sum(p.quantity for p in held) == quantity
        rows = await desk.db.fetch_all(
            "SELECT quantity FROM trades WHERE status='filled'"
        )
        assert [row["quantity"] for row in rows] == ([quantity] if quantity else [])
        assert desk.reserved().get(order.order_id, 0.0) == pytest.approx(reserved)


# ── 요청의 수와 줄에서 기다린 시간 ──


@pytest.mark.parametrize("shape", [NO_KEYS, LAST_PAGE])
@pytest.mark.parametrize("name", [HISTORY, HOLDINGS])
async def test_ten_minutes_after_a_boot_send_the_same_requests(
    hands: Hands, monkeypatch: pytest.MonkeyPatch, name: str, shape: str
) -> None:
    """기동과 뒤이은 열 번의 폴이 보낸 요청과, 그 사이의 주문이 줄에서 기다린 시간."""
    desk, exchange = await _boot(hands, name)
    exchange.cut = {name: shape}
    exchange.asked.clear()
    real = asyncio.sleep

    async def virtual(delay: float, *_: Any) -> None:
        if delay > 0:
            hands.clock.advance(delay)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", virtual)
    broker = desk.broker
    broker._rate_limit_wait = type(broker)._rate_limit_wait.__get__(broker)
    waited: list[float] = []

    async def order_meanwhile(polled: asyncio.Task[Any], after: int) -> None:
        """이번 폴의 ``after`` 번째 요청 뒤에 줄을 선 주문 셋."""
        asked = len(exchange.asked)
        while len(exchange.asked) < asked + after and not polled.done():
            await real(0)
        for _ in range(3):
            began = hands.clock.monotonic()
            await broker._rate_limit_wait()
            waited.append(hands.clock.monotonic() - began)

    async def once() -> None:
        try:
            await desk.poller.catch_up_once()
        except APIError:
            pass

    pages = {NO_KEYS: 1, LAST_PAGE: 100}[shape]
    for number in range(11):
        poll = asyncio.create_task(once() if number == 0 else poll_through(desk))
        await order_meanwhile(poll, max(1, pages // 2))
        await poll
        hands.clock.advance(60.0)

    assert exchange.asked.count(name) == 11 * pages
    assert exchange.asked.count(HISTORY) == 11 * (pages if name == HISTORY else 1)
    assert len(waited) == 33
    assert max(waited) <= LONGEST_WAIT[name, shape] + 1e-6
