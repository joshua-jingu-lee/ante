"""실전의 stop_limit이 증권사의 주문으로 나가고, 걸리거나 드러난다 (#3867).

유형과 진입점의 표와, 승인된 뒤의 끝의 표를 칸마다 본다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from ante.account.models import AccountStatus
from ante.eventbus.events import (
    NotificationEvent,
    OrderFailedEvent,
    OrderRejectedEvent,
    OrderSubmittedEvent,
)
from ante.trade.models import TradeStatus
from tests.unit._async_test_utils import until
from tests.unit._kis_wire import refused, trip
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BLOCKED,
    BOT,
    COST,
    DELETED,
    LIMIT,
    LOST,
    NO,
    STOP,
    SYMBOL,
    UNACCEPTED,
    UNKNOWN,
    UNTRACKED,
    Desk,
    desk,
    hands,
    signal,
    stop_limit,
    within,
)

__all__ = ["desk", "hands"]

ENTRIES = ("step", "fill", "external")
SIDES = ("buy", "sell")


def quiet(desk: Desk) -> bool:
    """실패, 거부, 알림이 없다."""
    kinds = (OrderFailedEvent, OrderRejectedEvent, NotificationEvent)
    return not any(desk.seen[kind] for kind in kinds)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("side", SIDES)
async def test_an_accepted_stop_limit_hangs_at_the_broker(
    desk: Desk, side: str, entry: str
) -> None:
    """요청 하나, 열린 주문 하나, 매수이면 예약 하나다. 추적 행에 취소의 값이 있다."""
    await desk.enter(entry, stop_limit(side, price=890.0, stop_price=900.0))

    ((tr_id, body),) = desk.exchange.sent
    assert tr_id == ("TTTC0012U" if side == "buy" else "TTTC0011U")
    assert body == {
        "CANO": "12345678",
        "ACNT_PRDT_CD": "01",
        "PDNO": SYMBOL,
        "ORD_DVSN": "22",
        "ORD_QTY": "10",
        "ORD_UNPR": "890",
        "CNDT_PRIC": "900",
        "EXCG_ID_DVSN_CD": body["EXCG_ID_DVSN_CD"],
    }
    [order] = await desk.open_orders()
    assert (order.order_type, order.order_price, order.stop_price) == (
        "stop_limit",
        890.0,
        900.0,
    )
    assert (order.side, order.submitted_date) == (side, "20261229")
    assert list(desk.reserved()) == ([order.order_id] if side == "buy" else [])
    assert desk.script.statuses() == ["submitted"]
    assert quiet(desk)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("kind", ["market", "limit"])
async def test_the_other_types_keep_their_bodies(
    desk: Desk, kind: str, side: str, entry: str
) -> None:
    """조건 가격을 준 시장가와 지정가의 바디에도 그 필드가 없다."""
    await desk.enter(entry, signal(kind, side, stop_price=STOP))

    [body] = desk.exchange.placed
    assert (body["ORD_DVSN"], body["ORD_UNPR"]) == (
        ("01", "0") if kind == "market" else ("00", "1000")
    )
    assert "CNDT_PRIC" not in body
    [order] = await desk.open_orders()
    assert (order.order_type, order.stop_price) == (kind, None)
    assert len(desk.reserved()) == int(side == "buy")
    assert quiet(desk)


@pytest.mark.parametrize(
    ("kind", "division"), [("market", "01"), ("limit", "00"), ("stop_limit", "22")]
)
async def test_an_extended_session_goes_out_as_a_regular_order(
    desk: Desk, kind: str, division: str
) -> None:
    """「``"extended"`` 를 넣어도 정규장의 주문 구분으로 나간다」(strategy/03-02)."""
    stop = STOP if kind == "stop_limit" else None
    for session in ("regular", "extended"):
        await desk.give(signal(kind, stop_price=stop, trading_session=session))

    regular, extended = desk.exchange.placed
    assert extended == regular
    assert extended["ORD_DVSN"] == division


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", ["stop", "STOP_LIMIT", "trailing", None])
async def test_a_type_nobody_takes_is_refused_before_the_budget(
    desk: Desk, kind: Any, entry: str
) -> None:
    await desk.enter(entry, signal(kind, stop_price=STOP))

    assert desk.exchange.sent == []
    assert (desk.reserved(), await desk.open_orders()) == ({}, [])
    assert desk.script.statuses() == ["rejected"]
    assert desk.titles() == [UNACCEPTED]
    [row] = await desk.trades.get_trades(bot_id=BOT)
    assert row.status is TradeStatus.REJECTED


@pytest.mark.parametrize("kind", ["market", "limit", "stop_limit"])
async def test_a_submitted_order_is_told_apart_by_the_open_orders(
    desk: Desk, kind: str
) -> None:
    """안내의 옮기는 법: 접수의 통보에는 유형이 없고 그때의 조회에 있다(#3871)."""
    strategy: Any = desk.bot.strategy
    hear, seen = strategy.on_order_update, []

    async def look(update: dict[str, Any]) -> None:
        seen.append((update, strategy.ctx.get_open_orders()))
        await hear(update)

    strategy.on_order_update = look
    stop = STOP if kind == "stop_limit" else None
    await desk.give(signal(kind, "sell", stop_price=stop))

    [(update, [order])] = seen
    assert update == {
        "order_id": order["order_id"],
        "status": "submitted",
        "symbol": SYMBOL,
        "side": "sell",
    }
    assert (order["order_type"], order["stop_price"]) == (kind, stop)
    assert (order["ordered_qty"], order["submitted_date"]) == (10.0, "20261229")
    assert not {"price", "order_price", "limit_price"} & set(order)


# ── 승인된 뒤의 끝 ──


async def _wrong_value(desk: Desk) -> dict[str, float]:
    return {"price": 0.5}


async def _refused(desk: Desk) -> None:
    desk.exchange.refusals = [NO]


async def _disconnected(desk: Desk) -> None:
    async def get_broker(account_id: str) -> Any:
        raise ConnectionError("연결 없음")

    desk.accounts.get_broker = get_broker


async def _breaker_open(desk: Desk) -> None:
    trip(desk.broker.circuit_breaker)


async def _suspended(desk: Desk) -> None:
    """규칙 엔진과 자금이 받은 뒤, 제출의 직전에 정지된다."""
    get_broker = desk.accounts.get_broker

    async def suspend(account_id: str) -> Any:
        desk.account.status = AccountStatus.SUSPENDED
        return await get_broker(account_id)

    desk.accounts.get_broker = suspend


async def _not_ready(desk: Desk) -> None:
    desk.gateway._runtime_readiness = None


async def _deleting(desk: Desk) -> None:
    class Gate:
        def refuses(self, bot_id: str, departure: str, run: object = None) -> bool:
            return True

        def running(self, bot_id: str) -> object:
            return None

        def moment(self, bot_id: str) -> object:
            return None

    desk.gateway._bot_gate = Gate()


async def _unanswered(desk: Desk) -> None:
    desk.exchange.refusals = [TimeoutError]


type Cause = Callable[[Desk], Awaitable[dict[str, float] | None]]

ENDS: dict[str, tuple[Cause, int, str, str]] = {
    "wrong-value": (_wrong_value, 0, "", LOST),
    "refused": (_refused, 1, "APBK0919", LOST),
    "disconnected": (_disconnected, 0, "", LOST),
    "breaker-open": (_breaker_open, 0, "", LOST),
    "suspended": (_suspended, 0, "account_suspended", BLOCKED),
    "not-ready": (_not_ready, 0, "account_not_ready", BLOCKED),
    "deleting": (_deleting, 0, "bot_deleted", DELETED),
    "unanswered": (_unanswered, 1, "order_outcome_unknown", UNKNOWN),
}


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("end", ENDS)
async def test_an_order_that_did_not_hang_is_told_once(
    desk: Desk, end: str, side: str
) -> None:
    """실패 이벤트 하나, 거래 행 하나, 알림 하나다. 접수 여부를 모르는 매수의 예약만
    남는다."""
    cause, sent, code, title = ENDS[end]
    over = await cause(desk) or {}

    [order_id] = await desk.give(stop_limit(side, **over))

    held = {order_id: COST} if (end, side) == ("unanswered", "buy") else {}
    assert len(desk.exchange.sent) == sent
    assert desk.codes() == [code]
    assert desk.titles() == [title]
    assert desk.script.statuses() == ["failed"]
    [row] = await desk.trades.get_trades(bot_id=BOT)
    assert (row.status, row.order_type) == (TradeStatus.FAILED, "stop_limit")
    assert (desk.reserved(), await desk.open_orders()) == (held, [])
    allocated = desk.treasury.get_budget(BOT).allocated  # type: ignore[union-attr]
    assert desk.available() == allocated - sum(held.values())


@pytest.mark.parametrize(
    ("side", "level", "extra"),
    [
        ("sell", "error", ["손절이 걸리지 않았습니다 — 직접 확인하세요"]),
        ("buy", "warning", []),
    ],
)
async def test_the_notice_of_a_refused_submit(
    desk: Desk, side: str, level: str, extra: list[str]
) -> None:
    desk.exchange.refusals = [NO]
    await desk.give(stop_limit(side))
    [note] = desk.seen[NotificationEvent]
    assert (note.level, note.category) == (level, "trade")
    lines = note.message.splitlines()
    assert lines[2:-2] == extra
    assert "APBK0919" in lines[-2] or "fake" in lines[-2]


MAY_FIRE = "접수됐으면 장이 끝날 때까지 발동할 수 있습니다."


def _unknown_message(order_id: str, side: str, reason: str, *more: str) -> list[str]:
    return [
        f"계좌 `{ACCOUNT}` · 봇 `{BOT}` · 주문 `{order_id}`",
        f"{'매수' if side == 'buy' else '매도'} `{SYMBOL}` 10주",
        "증권사 응답으로 접수 여부를 확인하지 못해 다시 보내지 않았습니다. "
        "증권사의 미체결·당일 주문 내역에서 접수 여부를 확인하세요.",
        *more,
        *(["이 주문의 예약은 끝이 정해질 때까지 묶입니다."] if side == "buy" else []),
        f"사유: `{reason}`",
    ]


@pytest.mark.parametrize(
    ("made", "more"),
    [
        (signal("limit"), []),
        (signal("market"), []),
        (stop_limit(), [MAY_FIRE]),
        (signal("limit", "sell"), []),
        (stop_limit("sell"), [MAY_FIRE]),
    ],
    ids=["limit", "market", "stop_limit", "limit-sell", "stop_limit-sell"],
)
async def test_an_unknown_outcome_says_that_a_stop_limit_may_still_fire(
    desk: Desk, made: Any, more: list[str]
) -> None:
    """다른 유형의 본문은 그대로다. 매수면 예약이 묶였다고 적는다."""
    desk.exchange.refusals = [TimeoutError]
    [order_id] = await desk.give(made)
    [failed] = desk.seen[OrderFailedEvent]
    [note] = desk.seen[NotificationEvent]
    assert note.message.splitlines() == _unknown_message(
        order_id, made.side, failed.error_message, *more
    )


# ── 정지가 끊는 자리 ──


async def _hold_rate_limit(desk: Desk, gate: asyncio.Event) -> None:
    class Limiter:
        async def acquire(self) -> None:
            await gate.wait()

    desk.gateway._rate_limiters[ACCOUNT] = Limiter()  # type: ignore[assignment]


async def _hold_broker(desk: Desk, gate: asyncio.Event) -> None:
    async def get_broker(account_id: str) -> Any:
        await gate.wait()
        return desk.broker

    desk.accounts.get_broker = get_broker


async def _hold_account(desk: Desk, gate: asyncio.Event) -> None:
    readiness = desk.gateway._readiness_gate

    async def held(account_id: str, *, side: object) -> None:
        await gate.wait()
        await readiness(account_id, side=side)

    desk.gateway._readiness_gate = held  # type: ignore[method-assign]


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("hold", [_hold_rate_limit, _hold_broker, _hold_account])
async def test_a_stop_before_the_submit_ends_as_not_submitted(
    desk: Desk, hold: Any, side: str
) -> None:
    """제출 앞의 대기에서 끊긴 주문은 실패와 알림으로 드러나고 예약이 풀린다."""
    gate = asyncio.Event()
    entered = asyncio.Event()
    place = gate.wait

    async def waiting() -> bool:
        entered.set()
        return await place()

    gate.wait = waiting  # type: ignore[method-assign, assignment]
    await hold(desk, gate)
    desk.script.signals = [stop_limit(side)]
    desk.script.step.set()
    await within(entered.wait())
    assert len(desk.reserved()) == int(side == "buy")

    cleanup = await desk.stop()

    gate.set()
    assert (cleanup.cancelled, cleanup.failed, cleanup.incomplete) == (0, 0, 0)
    assert desk.exchange.sent == []
    assert desk.codes() == [""]
    assert desk.seen[OrderSubmittedEvent] == []
    assert desk.titles().count(LOST) == 1 and UNKNOWN not in desk.titles()
    assert desk.reserved() == {}
    assert desk.problems() == []


async def test_a_stop_during_the_submit_ends_as_unknown(desk: Desk) -> None:
    desk.exchange.gate.clear()
    desk.script.signals = [stop_limit()]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting == 1, "증권사의 답을 기다림")

    await desk.stop()

    assert desk.codes() == ["order_outcome_unknown"]
    [note] = [n for n in desk.seen[NotificationEvent] if n.title == UNKNOWN]
    assert MAY_FIRE in note.message
    assert list(desk.reserved().values()) == [COST]


# ── 추적 기록의 확인 ──


async def _save_fails(desk: Desk) -> None:
    async def fail(*_: Any, **__: Any) -> None:
        raise RuntimeError("저장의 가짜 실패")

    desk.tracker.open = fail  # type: ignore[method-assign]


async def _read_fails(desk: Desk) -> None:
    async def fail(order_id: str) -> Any:
        raise RuntimeError("읽기의 가짜 실패")

    desk.gateway._order_tracker = _Reads(desk.tracker, fail)


class _Reads:
    """읽기만 갈아 끼운 추적기."""

    def __init__(self, tracker: Any, get: Any) -> None:
        self._tracker, self.get = tracker, get

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tracker, name)


@pytest.mark.parametrize("cause", [_save_fails, _read_fails])
@pytest.mark.parametrize("side", SIDES)
async def test_a_hanging_order_without_a_record_is_told_and_not_failed(
    desk: Desk, side: str, cause: Any
) -> None:
    """error 알림 하나이고, 실패 이벤트가 없고 예약은 그대로다."""
    await cause(desk)
    [order_id] = await desk.give(stop_limit(side))

    assert len(desk.exchange.placed) == 1
    assert desk.seen[OrderFailedEvent] == []
    assert desk.script.statuses() == ["submitted"]
    assert desk.titles() == [UNTRACKED]
    [note] = desk.seen[NotificationEvent]
    assert (note.level, note.category) == ("error", "trade")
    assert note.message.splitlines() == [
        f"계좌 `{ACCOUNT}` · 봇 `{BOT}` · 주문 `{order_id}` · 주문번호 `0000000001`",
        f"{'매수' if side == 'buy' else '매도'} `{SYMBOL}` 10주",
        "증권사에 접수됐지만 추적 기록을 확인하지 못했습니다. 봇을 멈춰도 취소되지 "
        "않을 수 있습니다 — 증권사에서 직접 확인하세요.",
    ]
    assert list(desk.reserved().values()) == ([COST] if side == "buy" else [])


@pytest.mark.parametrize("kind", ["market", "limit"])
async def test_the_record_of_the_other_types_is_checked_too(
    desk: Desk, kind: str
) -> None:
    await _save_fails(desk)
    reads: list[str] = []

    async def get(order_id: str) -> None:
        reads.append(order_id)

    desk.gateway._order_tracker = _Reads(desk.tracker, get)
    asked = await desk.give(signal(kind))
    assert (desk.titles(), reads) == ([UNTRACKED], asked)


async def test_a_recorded_order_is_read_once_and_not_told(desk: Desk) -> None:
    reads: list[str] = []

    async def get(order_id: str) -> Any:
        reads.append(order_id)
        return await desk.tracker.get(order_id)

    desk.gateway._order_tracker = _Reads(desk.tracker, get)
    asked = await desk.give(stop_limit())
    assert (desk.titles(), reads) == ([], asked)


async def test_a_notice_that_cannot_be_published_does_not_fail_the_order(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """알림의 발행이 예외를 내도 실패 이벤트가 0이고 예약이 그대로다."""
    await _save_fails(desk)
    publish = desk.bus.publish
    tried: list[str] = []

    async def fail_notice(event: Any) -> None:
        if isinstance(event, NotificationEvent):
            tried.append(event.title)
            raise RuntimeError("발행의 가짜 실패")
        await publish(event)

    monkeypatch.setattr(desk.bus, "publish", fail_notice)
    await desk.give(stop_limit())
    assert tried == [UNTRACKED]
    assert desk.seen[OrderFailedEvent] == []
    assert list(desk.reserved().values()) == [COST]


@pytest.mark.parametrize("saved", [True, False])
async def test_a_submit_cut_after_the_answer_is_checked_too(
    desk: Desk, saved: bool
) -> None:
    """제출 이벤트의 처리 도중에 끊기면 기록을 직접 마치고 그것도 확인한다."""
    entered = asyncio.Event()
    open_order = desk.tracker.open
    calls: list[int] = []

    async def stuck_once(**kw: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            await asyncio.Event().wait()
        if not saved:
            raise RuntimeError("저장의 가짜 실패")
        await open_order(**kw)

    desk.tracker.open = stuck_once  # type: ignore[method-assign, assignment]
    desk.script.signals = [stop_limit()]
    desk.script.step.set()
    await within(entered.wait())

    cleanup = await desk.stop()

    assert desk.seen[OrderFailedEvent] == []
    assert desk.titles().count(UNTRACKED) == int(not saved)
    assert cleanup.cancelled == int(saved)
    assert len(desk.exchange.cancel_bodies) == int(saved)
    assert list(desk.reserved().values()) == ([] if saved else [COST])


@pytest.mark.parametrize("saved", [True, False])
async def test_a_stop_while_the_record_is_read_is_not_held(
    desk: Desk, saved: bool
) -> None:
    """읽는 도중에 끊기면 실행이 취소로 끝난다. 기록이 없었어도 알림이 빠지는 한계다."""
    entered = asyncio.Event()

    async def get(order_id: str) -> Any:
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        return await desk.tracker.get(order_id)

    if not saved:
        await _save_fails(desk)
    desk.gateway._order_tracker = _Reads(desk.tracker, get)
    run = desk.bot._run.task
    desk.script.signals = [stop_limit(), stop_limit()]
    desk.script.step.set()
    await within(entered.wait())

    cleanup = await desk.stop()

    assert run is not None and run.cancelled()
    assert len(desk.exchange.placed) == 1
    assert cleanup.incomplete == 0
    assert (cleanup.cancelled, len(desk.exchange.cancel_bodies)) == (int(saved),) * 2
    assert desk.seen[OrderFailedEvent] == []
    assert UNTRACKED not in desk.titles()


# ── 가격의 경계, 분명한 거부의 되풀이 ──


async def test_a_refused_submit_is_sent_once_and_told_once_in_six_hours(
    desk: Desk,
) -> None:
    desk.exchange.refusals = [NO, NO, refused("APBK0920")]
    for _ in range(3):
        await desk.give(stop_limit("sell"))
    assert len(desk.exchange.sent) == 3
    assert desk.titles() == [LOST, LOST]
    assert len(desk.seen[OrderFailedEvent]) == 3


async def test_a_submit_waits_for_the_answer_before_the_next_signal(
    desk: Desk,
) -> None:
    """같은 스텝의 뒤 시그널은 앞 제출의 답과 처리가 끝난 뒤에 나간다."""
    desk.exchange.gate.clear()
    desk.script.signals = [stop_limit(), signal("limit")]
    desk.script.step.set()
    await until(lambda: desk.exchange.waiting == 1, "첫 제출의 답을 기다림")
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(desk.exchange.sent) == 1
    desk.exchange.gate.set()
    await until(lambda: desk.script.steps == 1, "스텝의 끝")
    assert [b["ORD_DVSN"] for b in desk.exchange.placed] == ["22", "00"]
    assert [o.order_price for o in await desk.open_orders()] == [LIMIT, LIMIT]
