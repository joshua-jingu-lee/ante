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
)
from ante.broker.kis import KISDomesticAdapter
from ante.broker.models import StopLimitTerms
from ante.core.time import business_date_kst
from tests.unit._kis_wire import ACCEPTED, Wire, adapter, refused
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
    """시장가와 지정가의 주문과 취소는 요청 함수에 넘기는 인자까지 그대로다."""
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
    assert calls == [
        (("POST", f"{root}/order-cash", "TTTC0012U"), {"json_data": market}),
        (("POST", f"{root}/order-cash", "TTTC0011U"), {"json_data": limit}),
        (("POST", f"{root}/order-rvsecncl", "TTTC0013U"), {"json_data": OLD}),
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
    """값을 쓸 수 없는 취소의 거부는 지금의 길(재시도와 기록)이다."""
    wire = Wire(refused(UNREGISTERED))
    made = adapter(wire)
    counted = failures(made)
    result = await outcome(
        made.cancel_order("777", stop_limit=StopLimitTerms(NAN, 69_500.0))
    )
    assert (result, wire.bodies, counted) == (UNREGISTERED, [OLD] * 4, [4])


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


# 첫 본문의 답(그 뒤의 답은 성공) → 보낸 본문의 차례, 결과, 차단기에 적힌 실패
FIRST_ANSWERS = {
    "성공": ([ACCEPTED], [NEW], True, 0),
    "200, 등록되지 않은 코드": ([refused(UNREGISTERED)], [NEW, OLD], True, 0),
    "200, 영구 코드": ([refused(PERMANENT)], [NEW, OLD], True, 0),
    "500, 등록되지 않은 코드": ([refused(UNREGISTERED, 500)], [NEW, OLD], True, 0),
    "500, 영구 코드": ([refused(PERMANENT, 500)], [NEW, OLD], True, 0),
    "504, 등록되지 않은 코드": ([refused(UNREGISTERED, 504)], [NEW, OLD], True, 0),
    "500, rt_cd가 null": ([refused(UNREGISTERED, 500, None)], [NEW, OLD], True, 0),
    "400, 등록되지 않은 코드": ([refused(UNREGISTERED, 400)], [NEW, OLD], True, 0),
    "429, 등록되지 않은 코드": ([refused(UNREGISTERED, 429)], [NEW, OLD], True, 0),
    "200, 일시 코드": ([refused(TRANSIENT)], [NEW, NEW], True, 1),
    "500, 일시 코드": ([refused(TRANSIENT, 500)], [NEW, NEW], True, 1),
    "일시 코드가 이어짐": ([refused(TRANSIENT)] * 4, [NEW] * 4, TRANSIENT, 4),
    "200, 토큰 코드": ([refused(TOKEN)], [NEW], TOKEN, 0),
    "500, 토큰 코드": ([refused(TOKEN, 500)], [NEW, NEW], True, 1),
    "시간 초과": ([timeout], [NEW, NEW], True, 1),
    "시간 초과가 이어짐": ([timeout] * 4, [NEW] * 4, "", 4),
    "500, 코드 없음": ([_status(500)], [NEW, NEW], True, 1),
    "500, rt_cd가 빈 글": ([refused(UNREGISTERED, 500, "")], [NEW, NEW], True, 1),
    "200, rt_cd 없음": ([no_rt_cd(UNREGISTERED)], [NEW, NEW], True, 1),
    "200, rt_cd가 null": ([no_rt_cd(UNREGISTERED, rt_cd=None)], [NEW, NEW], True, 1),
    "200, rt_cd 없음과 영구 코드": ([no_rt_cd(PERMANENT)], [NEW], PERMANENT, 0),
    "200, 글자가 아닌 코드": ([refused(None)], [NEW], "", 0),
}


@pytest.mark.parametrize(
    ("answers", "bodies", "result", "recorded"),
    FIRST_ANSWERS.values(),
    ids=FIRST_ANSWERS.keys(),
)
async def test_when_the_old_body_follows(
    answers: list[Outcome], bodies: list[Mapping[str, str]], result: Any, recorded: int
) -> None:
    """첫 본문이 거부된 칸에서만 옛 본문이 나간다."""
    wire = Wire(*answers, ACCEPTED)
    made = adapter(wire)
    counted = failures(made)
    assert await outcome(made.cancel_order("777", stop_limit=TERMS)) == result
    assert wire.bodies == bodies
    assert counted == [recorded]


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
    """첫 본문이 몇 번 쓰고 거부되든 요청은 다섯, 실패는 넷이고 뒤의 매도가 나간다."""
    wire = Wire(*[refused(TRANSIENT)] * before, refused(UNREGISTERED), then)
    made = adapter(wire)
    counted = failures(made)

    assert await outcome(made.cancel_order("777", stop_limit=TERMS)) is not True

    assert wire.bodies == [NEW] * (before + 1) + [OLD] * (4 - before)
    assert counted == [4]
    assert made.circuit_breaker.state == "closed"
    wire.script = [ACCEPTED]
    assert await made.place_order("005930", "sell", 3) == "0000001"


@pytest.mark.parametrize("retries", [0, 1, 5])
async def test_the_shared_limit_follows_the_setting(retries: int) -> None:
    wire = Wire(refused(UNREGISTERED), refused(TRANSIENT))
    made = adapter(
        wire,
        **{
            "retry.max_retries_order": retries,
            "circuit_breaker.failure_threshold": 100,
        },
    )
    counted = failures(made)
    await outcome(made.cancel_order("777", stop_limit=TERMS))
    assert (len(wire.sent), counted) == (retries + 2, [retries + 1])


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


def half_open(made: KISDomesticAdapter) -> None:
    """차단기를 연 뒤 회복 시간이 지난 것으로 둔다."""
    for _ in range(5):
        made.circuit_breaker.record_failure()
    made.circuit_breaker._recovery_timeout = 0.0
    assert made.circuit_breaker.state is CircuitState.HALF_OPEN
    made.circuit_breaker._recovery_timeout = 60.0


# 앞서 쌓인 실패(없으면 반열림), 첫 바디의 거부 앞의 일시 코드의 수, 끝의 상태
CONTINUED = [
    pytest.param(4, 1, "open", id="threshold"),
    pytest.param(2, 3, "open", id="threshold-late"),
    pytest.param(None, 1, "open", id="half-open"),
    pytest.param(None, 0, "closed", id="half-open-refused-at-once"),
]


@pytest.mark.parametrize(("before", "transient", "state"), CONTINUED)
async def test_the_second_body_goes_out_after_the_breaker_opened(
    before: int | None, transient: int, state: str
) -> None:
    """취소의 도중에 차단기가 열려도 그 취소의 둘째 바디는 나간다."""
    wire = Wire(*[refused(TRANSIENT)] * transient, refused(UNREGISTERED), ACCEPTED)
    made = adapter(wire)
    if before is None:
        half_open(made)
    for _ in range(before or 0):
        made.circuit_breaker.record_failure()
    counted = failures(made)

    assert await made.cancel_order("777", stop_limit=TERMS)

    assert wire.bodies == [NEW] * (transient + 1) + [OLD]
    assert counted == [transient]
    assert made.circuit_breaker.state == state


async def test_the_failures_of_the_second_body_are_still_recorded() -> None:
    wire = Wire(refused(UNREGISTERED), refused(TRANSIENT))
    made = adapter(wire)
    half_open(made)
    counted = failures(made)
    assert await outcome(made.cancel_order("777", stop_limit=TERMS)) == TRANSIENT
    assert (wire.bodies, counted) == ([NEW] + [OLD] * 4, [4])
    assert made.circuit_breaker.state == "open"


CALLS = {
    "market": lambda a: a.place_order("005930", "sell", 3),
    "limit": lambda a: a.place_order("005930", "sell", 3, "limit", 69_000.0),
    "stop_limit": lambda a: a.place_order(
        "005930", "sell", 3, "stop_limit", 69_000.0, 69_500.0
    ),
    "cancel": lambda a: a.cancel_order("777"),
    "stop_limit-cancel": lambda a: a.cancel_order("777", stop_limit=TERMS),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
async def test_an_open_breaker_lets_nothing_out(call: Any) -> None:
    wire = Wire()
    made = adapter(wire)
    for _ in range(5):
        made.circuit_breaker.record_failure()
    with pytest.raises(CircuitOpenError):
        await call(made)
    assert wire.sent == []


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
async def test_each_call_asks_the_breaker_once(call: Any) -> None:
    """재시도가 있어도, 바디가 둘이어도 부름 하나는 차단기를 처음에 한 번만 본다."""
    wire = Wire(refused(TRANSIENT), refused(UNREGISTERED), ACCEPTED)
    made = adapter(wire)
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
        self, url: str, headers: Mapping[str, str], json: Mapping[str, Any]
    ) -> _Ctx:
        ctx = self.scripts[json["ORGN_ODNO"]].post(url, headers, json)
        first = json["ORGN_ODNO"] == "held" and not self.reached.is_set()
        return Held(ctx, self.reached, self.gate) if first else ctx


async def test_overlapping_cancels_do_not_share_the_retries() -> None:
    """한 취소의 첫 요청이 답을 기다리는 동안 다른 취소가 재시도를 다 써도 그대로다."""
    held = Wire(refused(UNREGISTERED), refused(TRANSIENT))
    other = Wire(*[refused(TRANSIENT)] * 3, refused(UNREGISTERED), refused(TRANSIENT))
    session = PerOrder(held, other)
    made = adapter(session, **{"circuit_breaker.failure_threshold": 100})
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
    assert counted == [8]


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


@pytest.mark.parametrize("what", ["market", "limit", "cancel"])
async def test_the_retries_of_other_types_stay(what: str) -> None:
    """같은 거부에서 시장가와 지정가의 주문과 취소는 전처럼 네 번 보내고 넷을 적는다."""
    wire = Wire(refused(UNREGISTERED))
    made = adapter(wire)
    counted = failures(made)
    call = (
        made.cancel_order("777")
        if what == "cancel"
        else made.place_order("005930", "sell", 3, what, 69_000.0)
    )
    assert await outcome(call) == UNREGISTERED
    assert (len(wire.sent), counted) == (4, [4])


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
