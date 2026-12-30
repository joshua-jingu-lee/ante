"""국내 어댑터의 스톱지정가의 요청과 취소 (#3856).

HTTP만 가짜이고 재시도, 차단기, 응답의 해석은 실제다. 보낸 본문은 사전 전체로 견준다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any

import pytest

from ante.broker.circuit_breaker import CircuitState
from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    BrokerError,
    CircuitOpenError,
    ModifyNotAppliedError,
)
from ante.broker.kis import DEFAULT_BACKOFF_BASE, KISDomesticAdapter, _StopLimitCall
from ante.broker.models import StopLimitTerms
from ante.core.time import business_date_kst
from tests.conftest import ManualClock
from tests.unit._kis_wire import ACCEPTED, Wire, adapter, refused, trip
from tests.unit.test_kis_order_outcome_unknown import Outcome, _Ctx, _status

NAN, INF = float("nan"), float("inf")
UNREGISTERED, PERMANENT, TRANSIENT, TOKEN = (
    "APBK9999",
    "APBK0919",
    "APBK0600",
    "EGW00133",
)
TERMS = StopLimitTerms(limit_price=69_000.0, stop_price=69_500.0)

ACCOUNT = {"CANO": "12345678", "ACNT_PRDT_CD": "01"}
ORDER = {**ACCOUNT, "PDNO": "005930", "ORD_QTY": "3", "EXCG_ID_DVSN_CD": "KRX"}
OLD = {
    **ACCOUNT,
    "ORGN_ODNO": "777",
    "ORD_DVSN": "01",
    "RVSE_CNCL_DVSN_CD": "02",
    "ORD_QTY": "0",
    "ORD_UNPR": "0",
    "QTY_ALL_ORD_YN": "Y",
    "EXCG_ID_DVSN_CD": "KRX",
}
NEW = {**OLD, "ORD_DVSN": "22", "ORD_UNPR": "69000", "CNDT_PRIC": "69500"}


def failures(made: KISDomesticAdapter) -> list[int]:
    """차단기에 적히는 실패를 센다(성공이 지우는 누적과 따로)."""
    counted = [0]
    record = made.circuit_breaker.record_failure

    def spy() -> None:
        counted[0] += 1
        record()

    made.circuit_breaker.record_failure = spy  # type: ignore[method-assign]
    return counted


async def outcome(call: Any) -> Any:
    """돌려준 값, 실패하면 그 오류 코드."""
    try:
        return await call
    except APIError as e:
        return e.error_code
    except ModifyNotAppliedError as e:
        assert isinstance(e.__cause__, APIError)
        return e.__cause__.error_code


# ── 본문 ──


@pytest.mark.parametrize(
    ("side", "tr_id"), [("buy", "TTTC0012U"), ("sell", "TTTC0011U")]
)
@pytest.mark.parametrize(
    ("kind", "priced"),
    [
        ("market", {"ORD_DVSN": "01", "ORD_UNPR": "0"}),
        ("limit", {"ORD_DVSN": "00", "ORD_UNPR": "69000"}),
        (
            "stop_limit",
            {"ORD_DVSN": "22", "ORD_UNPR": "69000", "CNDT_PRIC": "69500"},
        ),
    ],
)
async def test_the_body_of_each_order_type(
    side: str, tr_id: str, kind: str, priced: dict[str, str]
) -> None:
    wire = Wire()
    placed = await adapter(wire).place_order("5930", side, 3, kind, 69_000.9, 69_500.9)
    assert placed == "0000001"
    assert wire.sent == [(tr_id, {**ORDER, **priced})]


async def test_the_bodies_of_a_cancel() -> None:
    plain, first, both = Wire(), Wire(), Wire(refused(UNREGISTERED), ACCEPTED)
    assert await adapter(plain).cancel_order("777")
    assert await adapter(first).cancel_order("777", stop_limit=TERMS)
    assert await adapter(both).cancel_order("777", stop_limit=TERMS)
    assert plain.sent == [("TTTC0013U", OLD)]
    assert first.sent == [("TTTC0013U", NEW)]
    assert both.sent == [("TTTC0013U", NEW), ("TTTC0013U", OLD)]


async def test_both_cancel_bodies_carry_the_exchange_office() -> None:
    wire = Wire(ACCEPTED, refused(UNREGISTERED), ACCEPTED)
    made = adapter(wire)
    await made.place_order("005930", "sell", 3, "stop_limit", 69_000.0, 69_500.0)
    await made.cancel_order("0000001", stop_limit=TERMS)
    office = {"ORGN_ODNO": "0000001", "KRX_FWDG_ORD_ORGNO": "00950"}
    assert wire.bodies[1:] == [{**NEW, **office}, {**OLD, **office}]


async def test_other_types_call_the_request_as_before() -> None:
    """시장가와 지정가의 주문과 취소는 거부의 규칙을 바꾸는 표지를 넘기지 않는다.

    매도와 취소는 조회의 실패만으로 열린 차단기를 지나가는 표지를 넘긴다(#4010).
    """
    made = adapter(Wire())
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"rt_cd": "0", "output": {"ODNO": "0000001"}}

    made._request = spy  # type: ignore[method-assign]
    await made.place_order("005930", "buy", 3)
    await made.place_order("005930", "sell", 3, "limit", 69_000.0, 69_500.0)
    await made.cancel_order("777")

    root = f"{made.base_url}/uapi/domestic-stock/v1/trading"
    market = {**ORDER, "ORD_DVSN": "01", "ORD_UNPR": "0"}
    limit = {**ORDER, "ORD_DVSN": "00", "ORD_UNPR": "69000"}
    plain = {"stop_limit": _StopLimitCall()}
    passing = {"stop_limit": _StopLimitCall(past_queries=True)}
    assert calls == [
        (("POST", f"{root}/order-cash", "TTTC0012U"), {"json_data": market, **plain}),
        (("POST", f"{root}/order-cash", "TTTC0011U"), {"json_data": limit, **passing}),
        (
            ("POST", f"{root}/order-rvsecncl", "TTTC0013U"),
            {"json_data": OLD, **passing},
        ),
    ]


UNUSABLE = [None, 0, -1.0, NAN, INF, 0.5, True, "69000"]


@pytest.mark.parametrize("value", UNUSABLE)
@pytest.mark.parametrize("which", ["price", "stop_price"])
async def test_an_unusable_price_is_not_sent(which: str, value: Any) -> None:
    wire = Wire()
    prices = {"price": 69_000.0, "stop_price": 69_500.0, which: value}
    with pytest.raises(BrokerError, match="스톱지정가의 지정가와 조건 가격"):
        await adapter(wire).place_order("005930", "sell", 3, "stop_limit", **prices)
    assert wire.sent == []


@pytest.mark.parametrize("value", UNUSABLE)
@pytest.mark.parametrize("which", ["limit_price", "stop_price"])
async def test_an_unusable_price_still_cancels_with_the_old_body(
    which: str, value: Any
) -> None:
    wire = Wire()
    terms = StopLimitTerms(
        **{"limit_price": 69_000.0, "stop_price": 69_500.0, which: value}
    )
    assert await adapter(wire).cancel_order("777", stop_limit=terms)
    assert wire.sent == [("TTTC0013U", OLD)]


async def test_an_old_body_only_cancel_is_retried_as_before() -> None:
    """값을 쓸 수 없는 취소의 거부는 재시도하고, 차단기에는 적지 않는다."""
    wire = Wire(refused(UNREGISTERED))
    made = adapter(wire)
    counted = failures(made)
    result = await outcome(
        made.cancel_order("777", stop_limit=StopLimitTerms(NAN, 69_500.0))
    )
    assert (result, wire.bodies, counted) == (UNREGISTERED, [OLD] * 4, [0])


async def test_paper_modify_and_buyable_do_not_take_it() -> None:
    wire = Wire()
    paper, live = adapter(wire, is_paper=True), adapter(wire)
    live._krx_fwdg_orgno_cache["777"] = ("00950", business_date_kst())
    with pytest.raises(BrokerError, match="지원하지 않는 주문 유형"):
        await paper.place_order("005930", "sell", 3, "stop_limit", 69_000.0, 69_500.0)
    with pytest.raises(BrokerError, match="지원하지 않는 주문 유형"):
        await live.modify_order("777", price=69_000.0, order_type="stop_limit")
    with pytest.raises(BrokerError, match="지원하지 않는 주문 유형"):
        await live.get_buyable("005930", 69_000.0, "stop_limit")
    assert wire.sent == []


# ── 거부와 재시도 ──


def timeout() -> Any:
    return TimeoutError()


def no_rt_cd(code: str, **extra: Any) -> Outcome:
    import json

    return _status(200, json.dumps({"msg_cd": code, "msg1": "fake", **extra}))


# 첫 본문의 답(그 뒤의 답은 성공) → 보낸 본문의 차례, 결과
FIRST_ANSWERS = {
    "성공": ([ACCEPTED], [NEW], True),
    "200, 등록되지 않은 코드": ([refused(UNREGISTERED)], [NEW, OLD], True),
    "200, 영구 코드": ([refused(PERMANENT)], [NEW, OLD], True),
    "500, 등록되지 않은 코드": ([refused(UNREGISTERED, 500)], [NEW, OLD], True),
    "500, 영구 코드": ([refused(PERMANENT, 500)], [NEW, OLD], True),
    "504, 등록되지 않은 코드": ([refused(UNREGISTERED, 504)], [NEW, OLD], True),
    "500, rt_cd가 null": ([refused(UNREGISTERED, 500, None)], [NEW, OLD], True),
    "400, 등록되지 않은 코드": ([refused(UNREGISTERED, 400)], [NEW, OLD], True),
    "429, 등록되지 않은 코드": ([refused(UNREGISTERED, 429)], [NEW, OLD], True),
    "200, 일시 코드": ([refused(TRANSIENT)], [NEW, NEW], True),
    "500, 일시 코드": ([refused(TRANSIENT, 500)], [NEW, NEW], True),
    "일시 코드가 이어짐": ([refused(TRANSIENT)] * 4, [NEW] * 4, TRANSIENT),
    "200, 토큰 코드": ([refused(TOKEN)], [NEW], TOKEN),
    "500, 토큰 코드": ([refused(TOKEN, 500)], [NEW, NEW], True),
    "시간 초과": ([timeout], [NEW, NEW], True),
    "시간 초과가 이어짐": ([timeout] * 4, [NEW] * 4, ""),
    "500, 코드 없음": ([_status(500)], [NEW, NEW], True),
    "500, rt_cd가 빈 글": ([refused(UNREGISTERED, 500, "")], [NEW, NEW], True),
    "200, rt_cd 없음": ([no_rt_cd(UNREGISTERED)], [NEW, NEW], True),
    "200, rt_cd가 null": ([no_rt_cd(UNREGISTERED, rt_cd=None)], [NEW, NEW], True),
    "200, rt_cd 없음과 영구 코드": ([no_rt_cd(PERMANENT)], [NEW], PERMANENT),
    "200, 글자가 아닌 코드": ([refused(None)], [NEW], ""),
}


@pytest.mark.parametrize(
    ("answers", "bodies", "result"),
    FIRST_ANSWERS.values(),
    ids=FIRST_ANSWERS.keys(),
)
async def test_when_the_old_body_follows(
    answers: list[Outcome], bodies: list[Mapping[str, str]], result: Any
) -> None:
    """첫 본문이 거부된 칸에서만 옛 본문이 나가고, 어느 칸도 차단기에 적지 않는다."""
    wire = Wire(*answers, ACCEPTED)
    made = adapter(wire)
    counted = failures(made)
    assert await outcome(made.cancel_order("777", stop_limit=TERMS)) == result
    assert wire.bodies == bodies
    assert counted == [0]


async def test_two_refused_bodies_leave_no_record() -> None:
    wire = Wire(refused(UNREGISTERED))
    made = adapter(wire)
    counted = failures(made)
    result = await outcome(made.cancel_order("777", stop_limit=TERMS))
    assert (result, wire.bodies, counted) == (UNREGISTERED, [NEW, OLD], [0])


@pytest.mark.parametrize("before", [0, 1, 2, 3])
@pytest.mark.parametrize(
    "then",
    [refused(TRANSIENT), refused(UNREGISTERED, 500), timeout],
    ids=["transient", "coded-500", "timeout"],
)
async def test_the_two_bodies_share_the_retries(before: int, then: Outcome) -> None:
    """첫 본문이 몇 번 쓰고 거부되든 요청은 다섯이고 뒤의 매도가 나간다."""
    wire = Wire(*[refused(TRANSIENT)] * before, refused(UNREGISTERED), then)
    made = adapter(wire)
    counted = failures(made)

    assert await outcome(made.cancel_order("777", stop_limit=TERMS)) is not True

    assert wire.bodies == [NEW] * (before + 1) + [OLD] * (4 - before)
    assert counted == [0]
    assert made.circuit_breaker.state == "closed"
    wire.script = [ACCEPTED]
    assert await made.place_order("005930", "sell", 3) == "0000001"


@pytest.mark.parametrize("retries", [0, 1, 5])
async def test_the_shared_limit_follows_the_setting(retries: int) -> None:
    wire = Wire(refused(UNREGISTERED), refused(TRANSIENT))
    made = adapter(wire, **{"retry.max_retries_order": retries})
    counted = failures(made)
    await outcome(made.cancel_order("777", stop_limit=TERMS))
    assert (len(wire.sent), counted) == (retries + 2, [0])


async def test_the_waits_of_both_bodies_are_the_waits_of_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """두 본문의 백오프를 합쳐도 요청 하나의 백오프와 같다."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("ante.broker.kis.asyncio.sleep", sleep)
    made = adapter(Wire(refused(TRANSIENT), refused(UNREGISTERED), refused(TRANSIENT)))
    made._retry_handler._backoff_base = 1.0
    await outcome(made.cancel_order("777", stop_limit=TERMS))
    assert waits == [1.0, 2.0, 4.0]


# ── 취소와 차단기 (#3867) ──

BREAKERS = ("closed", "open", "elapsed", "half_open")
ANSWERS: dict[str, tuple[list[Outcome], Any]] = {
    "accepted": ([ACCEPTED], True),
    "refused": ([refused(UNREGISTERED)], UNREGISTERED),
    "silent": ([timeout], ""),
}
CANCELS = {
    "both-bodies": TERMS,
    "old-body-only": StopLimitTerms(limit_price=69_000.0, stop_price=None),
}


def breaker_values(made: KISDomesticAdapter) -> tuple[str, int, float]:
    """읽어도 상태가 바뀌지 않는 차단기의 값."""
    breaker = made.circuit_breaker
    return breaker._state.value, breaker._failure_count, breaker._last_failure_time


def put_breaker(made: KISDomesticAdapter, state: str, clock: ManualClock) -> None:
    """실패를 쌓아 차단기를 그 상태에 둔다. ``elapsed`` 는 아무도 다시 보지 않은 것."""
    for _ in range(4 if state == "closed" else 5):
        made.circuit_breaker.record_failure()
    clock.advance(59.0 if state == "open" else 61.0)
    if state == "half_open":
        assert made.circuit_breaker.state is CircuitState.HALF_OPEN


@pytest.mark.parametrize("terms", CANCELS.values(), ids=CANCELS.keys())
@pytest.mark.parametrize("answer", ANSWERS)
@pytest.mark.parametrize("state", BREAKERS)
async def test_a_stop_limit_cancel_ignores_the_breaker(
    state: str, answer: str, terms: StopLimitTerms, manual_clock: ManualClock
) -> None:
    """어느 상태에서나 나가고, 실패는 값을 바꾸지 않고, 성공은 열린 것을 닫지 않는다."""
    script, result = ANSWERS[answer]
    wire = Wire(*script)
    made = adapter(wire)
    put_breaker(made, state, manual_clock)
    before = breaker_values(made)

    assert await outcome(made.cancel_order("777", stop_limit=terms)) == result

    assert wire.sent
    recorded = answer == "accepted" and state in ("closed", "half_open")
    assert breaker_values(made) == (("closed", 0, before[2]) if recorded else before)

    wire.script, sent = [ACCEPTED], len(wire.sent)
    order = made.place_order("005930", "buy", 3)
    if state == "open":
        with pytest.raises(CircuitOpenError):
            await order
        assert len(wire.sent) == sent
    else:
        assert await order == "0000001"
        assert breaker_values(made)[:2] == ("closed", 0)


async def test_a_breaker_that_opens_midway_does_not_stop_the_cancel() -> None:
    """첫 바디의 답을 기다리는 동안 다른 요청이 차단기를 열어도 둘째 바디가 나간다."""
    wire = Wire()
    made = adapter(wire)

    def open_then_refuse() -> Any:
        for _ in range(5):
            made.circuit_breaker.record_failure()
        return refused(UNREGISTERED)()

    wire.script = [open_then_refuse, ACCEPTED]
    assert await made.cancel_order("777", stop_limit=TERMS)
    assert wire.bodies == [NEW, OLD]
    assert breaker_values(made)[0] == "open"


@pytest.mark.parametrize("answer", ["refused", "silent"])
async def test_many_failed_cancels_leave_the_market_sell_open(answer: str) -> None:
    """취소 열이 잇달아 실패해도 모두 나가고, 같은 계좌의 시장가 매도가 나간다."""
    script, result = ANSWERS[answer]
    wire = Wire(*script)
    made = adapter(wire)
    for number in range(10):
        cancel = made.cancel_order(str(number), stop_limit=TERMS)
        assert await outcome(cancel) == result
    assert {body["ORGN_ODNO"] for body in wire.bodies} == {str(n) for n in range(10)}

    wire.script = [ACCEPTED]
    assert await made.place_order("005930", "sell", 3) == "0000001"


@pytest.mark.parametrize("before", [0, 1, 2, 3])
async def test_the_longest_cancel_takes_57_seconds(
    before: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """요청마다 시간 초과까지, 재시도마다 백오프까지 흘린 시간의 합이 57초다."""
    wire = Wire(*[timeout] * before, refused(UNREGISTERED), timeout)
    made = adapter(wire)
    made._retry_handler._backoff_base = DEFAULT_BACKOFF_BASE
    elapsed = [0.0]

    async def sleep(seconds: float) -> None:
        elapsed[0] += seconds

    monkeypatch.setattr("ante.broker.kis.asyncio.sleep", sleep)
    await outcome(made.cancel_order("777", stop_limit=TERMS))
    assert elapsed[0] + len(wire.sent) * made._timeout_order == 57.0


CALLS = {
    "market": lambda a: a.place_order("005930", "sell", 3),
    "limit": lambda a: a.place_order("005930", "sell", 3, "limit", 69_000.0),
    "stop_limit": lambda a: a.place_order(
        "005930", "sell", 3, "stop_limit", 69_000.0, 69_500.0
    ),
    "cancel": lambda a: a.cancel_order("777"),
    "modify": lambda a: a.modify_order("777", quantity=3, price=69_000.0),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
async def test_a_breaker_opened_by_the_orders_lets_nothing_out(call: Any) -> None:
    wire = Wire()
    made = adapter(wire)
    made._krx_fwdg_orgno_cache["777"] = ("00950", business_date_kst())
    trip(made.circuit_breaker)
    with pytest.raises((CircuitOpenError, ModifyNotAppliedError)) as caught:
        await call(made)
    error: BaseException | None = caught.value
    if call is CALLS.get("modify"):
        assert type(error) is ModifyNotAppliedError
        error = error.__cause__
    assert type(error) is CircuitOpenError
    assert wire.sent == []


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
async def test_each_call_asks_the_breaker_once(call: Any) -> None:
    """재시도가 있어도 부름 하나는 차단기를 처음에 한 번만 본다."""
    wire = Wire(refused(TRANSIENT), refused(UNREGISTERED), ACCEPTED)
    made = adapter(wire)
    made._krx_fwdg_orgno_cache["777"] = ("00950", business_date_kst())
    asked: list[int] = []
    check = made.circuit_breaker.check

    def spy() -> None:
        asked.append(len(wire.sent))
        check()

    made.circuit_breaker.check = spy  # type: ignore[method-assign]
    await outcome(call(made))
    assert asked == [0]
    assert len(wire.sent) > 1


class Held(_Ctx):
    """풀릴 때까지 답을 붙드는 응답."""

    def __init__(self, ctx: _Ctx, reached: asyncio.Event, gate: asyncio.Event) -> None:
        super().__init__(ctx._outcome)
        self.reached, self.gate = reached, gate

    async def __aenter__(self) -> Any:
        self.reached.set()
        await self.gate.wait()
        return await super().__aenter__()


class PerOrder(Wire):
    """원주문번호마다 각본이 따로이고, ``held`` 의 첫 답을 붙드는 세션."""

    def __init__(self, held: Wire, other: Wire) -> None:
        super().__init__()
        self.scripts = {"held": held, "other": other}
        self.reached, self.gate = asyncio.Event(), asyncio.Event()

    def post(
        self, url: str, headers: Mapping[str, str], json: Mapping[str, Any], **_: Any
    ) -> _Ctx:
        ctx = self.scripts[json["ORGN_ODNO"]].post(url, headers, json)
        first = json["ORGN_ODNO"] == "held" and not self.reached.is_set()
        return Held(ctx, self.reached, self.gate) if first else ctx


async def test_overlapping_cancels_do_not_share_the_retries() -> None:
    """한 취소의 첫 요청이 답을 기다리는 동안 다른 취소가 재시도를 다 써도 그대로다."""
    held = Wire(refused(UNREGISTERED), refused(TRANSIENT))
    other = Wire(*[refused(TRANSIENT)] * 3, refused(UNREGISTERED), refused(TRANSIENT))
    session = PerOrder(held, other)
    made = adapter(session)
    counted = failures(made)
    waiting = asyncio.create_task(outcome(made.cancel_order("held", stop_limit=TERMS)))
    try:
        await asyncio.wait_for(session.reached.wait(), 5)
        await asyncio.wait_for(outcome(made.cancel_order("other", stop_limit=TERMS)), 5)
        assert len(held.sent) == 1
    finally:
        session.gate.set()
        await asyncio.wait_for(waiting, 5)
    assert [b["ORD_DVSN"] for b in other.bodies] == ["22"] * 4 + ["01"]
    assert [b["ORD_DVSN"] for b in held.bodies] == ["22"] + ["01"] * 4
    assert counted == [0]


# 답(이어짐) → 요청 수, 결과, 차단기에 적힌 실패
ORDER_ANSWERS = {
    "200, 등록되지 않은 코드": (refused(UNREGISTERED), 1, UNREGISTERED, 0),
    "200, 영구 코드": (refused(PERMANENT), 1, PERMANENT, 0),
    "500, 영구 코드": (refused(PERMANENT, 500), 1, PERMANENT, 0),
    "429, 등록되지 않은 코드": (refused(UNREGISTERED, 429), 1, UNREGISTERED, 0),
    "200, 일시 코드": (refused(TRANSIENT), 4, TRANSIENT, 4),
    "500, 등록되지 않은 코드": (
        refused(UNREGISTERED, 500),
        1,
        ORDER_OUTCOME_UNKNOWN,
        1,
    ),
    "시간 초과": (timeout, 1, ORDER_OUTCOME_UNKNOWN, 1),
    "200, rt_cd 없음": (no_rt_cd(UNREGISTERED), 1, ORDER_OUTCOME_UNKNOWN, 1),
}


@pytest.mark.parametrize(
    ("answer", "sends", "result", "recorded"),
    ORDER_ANSWERS.values(),
    ids=ORDER_ANSWERS.keys(),
)
async def test_a_refused_stop_limit_order_is_not_sent_again(
    answer: Outcome, sends: int, result: str, recorded: int
) -> None:
    wire = Wire(answer)
    made = adapter(wire)
    counted = failures(made)
    order = made.place_order("005930", "sell", 3, "stop_limit", 69_000.0, 69_500.0)
    assert await outcome(order) == result
    assert (len(wire.sent), counted) == (sends, [recorded])


# 이어지는 답 → (요청 수, 적힌 실패): 시장가와 지정가, 신규 스톱지정가, 취소와 정정
UNCHANGED: dict[str, tuple[Outcome, tuple[int, int], tuple[int, int], tuple[int, int]]]
UNCHANGED = {
    "accepted": (ACCEPTED, (1, 0), (1, 0), (1, 0)),
    "200-unregistered": (refused(UNREGISTERED), (4, 0), (1, 0), (4, 0)),
    "200-permanent": (refused(PERMANENT), (1, 0), (1, 0), (1, 0)),
    "200-transient": (refused(TRANSIENT), (4, 4), (4, 4), (4, 4)),
    "200-token": (refused(TOKEN), (1, 0), (1, 0), (1, 0)),
    "500-unregistered": (refused(UNREGISTERED, 500), (1, 1), (1, 1), (4, 0)),
    "500-transient": (refused(TRANSIENT, 500), (4, 4), (4, 4), (4, 4)),
    "500-no-code": (_status(500), (1, 1), (1, 1), (4, 4)),
    "timeout": (timeout, (1, 1), (1, 1), (4, 4)),
    "200-no-rt-cd": (no_rt_cd(UNREGISTERED), (1, 1), (1, 1), (4, 4)),
}


LOST_MODIFIES = ("500-unregistered", "500-no-code", "timeout", "200-no-rt-cd")
"정정이 들어갔는지 모르는 답. 신규 주문처럼 한 번만 보낸다(#3946)."


@pytest.mark.parametrize("answer", UNCHANGED)
@pytest.mark.parametrize("what", CALLS)
async def test_the_other_calls_still_use_the_breaker(what: str, answer: str) -> None:
    """스톱지정가의 취소가 아닌 부름의 요청과 기록의 수의 표."""
    # 답을 모르는 정정(#3946)과 답한 거부의 기록(#3951)을 뺀 칸은 #3867 앞의 값이다
    script, order, stop_limit, change = UNCHANGED[answer]
    wire = Wire(script)
    made = adapter(wire)
    made._krx_fwdg_orgno_cache["777"] = ("00950", business_date_kst())
    counted = failures(made)
    await outcome(CALLS[what](made))
    modify = order if answer in LOST_MODIFIES else change
    expected = {"stop_limit": stop_limit, "cancel": change, "modify": modify}
    assert (len(wire.sent), *counted) == expected.get(what, order)


async def test_the_log_of_the_second_body_names_the_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="ante.broker.kis"):
        await adapter(Wire(refused(UNREGISTERED), ACCEPTED)).cancel_order(
            "777", stop_limit=TERMS
        )
    (line,) = [r.getMessage() for r in caplog.records]
    assert "777" in line
    assert UNREGISTERED in line
