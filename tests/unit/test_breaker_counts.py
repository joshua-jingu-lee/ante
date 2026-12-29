"""차단기는 닿지 못한 것만 세고, 증권사가 답한 거부는 세지 않는다 (#3951, 스펙 10)."""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from ante.broker.exceptions import (
    ORDER_OUTCOME_UNKNOWN,
    APIError,
    BrokerError,
    CircuitOpenError,
)
from tests.conftest import ManualClock
from tests.unit._breaker_matrix import (
    BEFORE,
    CALLS,
    MODEL,
    ORDERS,
    UNSURE,
    AnyWire,
    ready,
    table,
    unpack,
)
from tests.unit._kis_wire import ACCEPTED, refused
from tests.unit.test_kis_order_outcome_unknown import _status

UNCOUNTED, NO_RESEND, REDIRECT = "세지 않는다", "다시 보내지 않는다", "3xx"
TOLD_UNKNOWN = "주문 접수 여부 미상 — 다시 보내지 않음: "


def changed(name: str, what: str) -> str:
    """고치기 전과 다른 칸의 까닭. 다르지 않으면 빈 글이다. 이것이 닫힌 목록이다."""
    if name.startswith("307/"):
        # 결과 코드가 없는 답도 상태만으로 모른다
        return REDIRECT if what in ORDERS else ""
    if "/" not in name or name.endswith("/not-json"):
        return ""
    status, result, code = name.split("/")
    if code in UNSURE:
        # 코드를 읽는 답 가운데 전에 미상이 아니던 것이다. 취소는 전과 같다
        known = {"absent", "empty"} | ({"null"} if status == "200" else set())
        ends = what in ORDERS and status in ("200", "400", "429")
        return NO_RESEND if ends and result not in known else ""
    if result != "one":
        return ""
    empty = code in ("absent", "empty")
    if status == "200" and what == "stop_limit":
        return UNCOUNTED if empty else ""
    if status == "200" and what != "stop_cancel":
        return UNCOUNTED if empty or code in ("blank", MODEL) else ""
    cold = status in ("500", "502", "503") and what in ("cancel", "query")
    return UNCOUNTED if cold and code == MODEL else ""


@pytest.mark.parametrize("status", [300, 399])
async def test_every_3xx_is_an_unknown_answer(status: int) -> None:
    for what in ORDERS:
        with pytest.raises(APIError) as caught:
            await CALLS[what](ready(AnyWire(_status(status))))
        assert caught.value.error_code == ORDER_OUTCOME_UNKNOWN, what


async def test_only_the_named_answers_end_differently_from_before() -> None:
    """응답의 꼴과 부름의 곱에서, 까닭이 있는 칸만 고치기 전과 다르다."""
    before = unpack(BEFORE.read_text(encoding="utf-8"))
    now = await table()
    assert list(now) == list(before)
    counted: Counter[str] = Counter()
    for name, row in now.items():
        for what, after in row.items():
            was, why = before[name][what], changed(name, what)
            counted[why] += 1
            cell = f"{name} {what}: {was} → {after}"
            if why == UNCOUNTED:
                assert was[2] > 0, cell
                assert after == [*was[:2], 0, *was[3:]], cell
            elif why:
                assert was[4] != ORDER_OUTCOME_UNKNOWN, cell
                assert (after[0], after[1], after[4]) == (
                    1,
                    0,
                    ORDER_OUTCOME_UNKNOWN,
                ), cell
                assert after[2] == (name[:3] in ("200", "429")), cell
                assert after[6] == TOLD_UNKNOWN + was[6], cell
            else:
                assert after == was, cell
    del counted[""]
    assert counted == {UNCOUNTED: 28, NO_RESEND: 136, REDIRECT: 548}


REFUSALS = {
    "200-unknown": refused(MODEL),
    "200-empty": refused(""),
    "5xx-unknown": refused(MODEL, 500),
    "permanent": refused("APBK0919"),
}
UNREACHED = {
    "timeout": TimeoutError,
    "reset": ConnectionResetError,
    "5xx": _status(500),
}


@pytest.mark.parametrize("answer", REFUSALS)
@pytest.mark.parametrize("what", CALLS)
async def test_refusals_never_block_another_request(what: str, answer: str) -> None:
    """임계의 세 배로 이어진 거부 뒤에도 그 계좌의 모든 부름이 나간다."""
    wire = AnyWire(REFUSALS[answer])
    made = ready(wire)
    for _ in range(15):
        with pytest.raises(BrokerError):
            await CALLS[what](made)
    counts = answer == "5xx-unknown" and what in ORDERS
    assert (made.circuit_breaker.state == "open") is counts
    if counts:
        # 신규 주문과 정정의 5xx는 접수 여부 미상이라 센다
        with pytest.raises(CircuitOpenError):
            await made.cancel_order("777")
        return
    assert made.circuit_breaker.failure_count == 0
    for call in CALLS.values():
        sent = len(wire.sent)
        with pytest.raises(BrokerError):
            await call(made)
        assert len(wire.sent) > sent


@pytest.mark.parametrize("answer", UNREACHED)
async def test_a_refusal_does_not_reset_the_run_of_failures(answer: str) -> None:
    """끊김 사이의 거부는 이어진 실패의 셈을 지우지도 늘리지도 않는다."""
    lost = UNREACHED[answer]
    made = ready(AnyWire(lost), **{"retry.max_retries_order": 0})
    for count in range(1, 5):
        with pytest.raises(APIError):
            await made.cancel_order("777")
        made._session.script = [refused(MODEL)]
        with pytest.raises(APIError):
            await made.cancel_order("777")
        assert made.circuit_breaker.failure_count == count
        made._session.script = [lost]
    with pytest.raises(APIError):
        await made.cancel_order("777")
    assert made.circuit_breaker.state == "open"


@pytest.mark.parametrize("times", [1, 2, 3])
async def test_a_passing_refusal_still_ends_in_a_cancel(times: int) -> None:
    wire = AnyWire(*[refused(MODEL)] * times, ACCEPTED)
    assert await ready(wire).cancel_order("777") is True
    assert len(wire.sent) == times + 1


@pytest.mark.parametrize(
    ("trial", "state"),
    [
        (refused(MODEL), "half_open"),
        (ACCEPTED, "closed"),
        (TimeoutError, "open"),
    ],
    ids=["refused", "accepted", "silent"],
)
async def test_a_half_open_breaker_waits_for_a_real_answer(
    manual_clock: ManualClock, trial: Any, state: str
) -> None:
    """시험이 거부면 반쯤 열린 채이고, 다음 성공이 닫고 다음 실패가 연다."""
    wire = AnyWire(trial)
    made = ready(wire, **{"retry.max_retries_order": 0})
    breaker = made.circuit_breaker
    for ending, after in ((ACCEPTED, "closed"), (TimeoutError, "open")):
        while breaker._state != "open":
            breaker.record_failure()
        manual_clock.advance(60.0)
        wire.script = [trial]
        try:
            await made.cancel_order("777")
        except APIError:
            pass
        assert breaker._state == state
        if state == "half_open":
            wire.script = [ending]
            try:
                await made.cancel_order("777")
            except APIError:
                pass
            assert breaker._state == after


# ── 리다이렉트 ──


class Moved:
    """어느 요청에나 다른 곳으로 가라고 답하고, 그곳에서는 받는다."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str]] = []
        self.status = 307

    async def handle(self, request: web.Request) -> web.Response:
        self.seen.append((request.method, request.path.rsplit("/", 1)[-1]))
        if request.path == "/moved":
            output = {"ODNO": "1", "stck_prpr": "10"}
            return web.json_response({"rt_cd": "0", "output": output})
        return web.Response(status=self.status, headers={"Location": "/moved"})


@pytest.fixture
async def moved() -> AsyncIterator[tuple[Moved, Any]]:
    """loopback의 서버와 실제 세션을 끼운 어댑터."""
    server, app = Moved(), web.Application()
    app.router.add_route("*", "/{tail:.*}", server.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        async with aiohttp.ClientSession() as session:
            made = ready(AnyWire())
            made._session = session
            made.base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
            yield server, made
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_an_order_does_not_follow_a_redirect(
    moved: tuple[Moved, Any], status: int
) -> None:
    """주문을 바꾸는 요청은 한 번 나가고 모르는 답으로 끝난다. 조회는 따라간다."""
    server, made = moved
    server.status = status
    for what, call in CALLS.items():
        server.seen.clear()
        if what == "query":
            assert await call(made) == 10.0
            assert server.seen == [("GET", "inquire-price"), ("GET", "moved")]
            continue
        with pytest.raises(APIError) as caught:
            await call(made)
        assert [method for method, _ in server.seen] == ["POST"], what
        unknown = caught.value.error_code == ORDER_OUTCOME_UNKNOWN
        assert unknown is (what in ORDERS), what
        assert caught.value.status_code == status
    assert made.circuit_breaker.failure_count == 0
