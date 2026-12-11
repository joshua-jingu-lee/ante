"""끊긴 동안의 REST 폴링이 주문·취소와 호출 한도와 차단기를 나누는 방식 (#3400).

가상 시계 위에서 실제 ``RateLimiter``·KIS 어댑터의 요청 창·재시도·차단기를 돌리고 HTTP만
가짜로 둔다. 판정은 요청 기록의 순서로 한다.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from ante.broker.circuit_breaker import CircuitState
from ante.broker.exceptions import APIError
from ante.broker.kis import _reset_token_cache
from ante.core import clock
from ante.eventbus.bus import EventBus
from ante.eventbus.events import OrderRequestEvent, StreamDisconnectedEvent
from ante.gateway.gateway import APIGateway
from ante.gateway.stop_order import StopOrderManager
from ante.gateway.stream_integration import StreamIntegration
from tests.unit.test_kis_rate_limit_window import (
    _PER_SECOND_WINDOW,
    _make_real_limit_adapter,
    _SplitClock,
    _VirtualTime,
)
from tests.unit.test_stream_integration import FakeStreamClient

_ACCOUNT = "acc-live"
_URL = "https://example.invalid/uapi/fake"
_ORDER_TR = "TTTC0012U"
_CANCEL_TR = "TTTC0013U"
_PRICE_TR = "FHKST01010100"
_SYMBOLS = [f"{i:06d}" for i in range(1, 41)]
_LIMIT = 3
_W = _PER_SECOND_WINDOW
_EPS = 1e-9


def _transient() -> APIError:
    return APIError("HTTP 500: 가짜", status_code=500, retryable=True)


class _Harness:
    """실전 어댑터·게이트웨이·연동을 한 계좌로 묶고 송신을 기록한다."""

    def __init__(self, *, poll_error: Callable[[int], bool] | None = None) -> None:
        self.adapter = _make_real_limit_adapter(is_paper=False)
        self.breaker = self.adapter._circuit_breaker
        self.records: list[tuple[str, float]] = []
        self.poll_seq = 0
        self.quotes: dict[str, float] = {}
        self.failing: set[str] = set()
        self._poll_error = poll_error
        self._attempts: dict[int, int] = {}
        self.eventbus = EventBus()
        self.adapter._send_http = self._send_http  # type: ignore[method-assign]
        self.gateway = APIGateway(
            account_service=self,  # type: ignore[arg-type]
            eventbus=self.eventbus,
        )
        self.manager = StopOrderManager(eventbus=self.eventbus)
        self.manager.start()
        self.integration = StreamIntegration(
            stream_client=FakeStreamClient(),  # type: ignore[arg-type]
            cache=self.gateway._cache,
            eventbus=self.eventbus,
            account_id=_ACCOUNT,
            stop_order_manager=self.manager,
            gateway=self.gateway,
        )

    async def get_broker(self, account_id: str) -> Any:
        return self

    async def get_current_price(self, symbol: str) -> float:
        self.poll_seq += 1
        return await self.adapter.get_current_price(symbol)

    async def _send_http(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        params: dict[str, str] | None,
        json_data: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[dict[str, Any], str]:
        now = clock.monotonic()
        if headers["tr_id"] == _PRICE_TR:
            seq = self.poll_seq
            self.records.append((f"poll#{seq}", now))
            attempt = self._attempts.get(seq, 0)
            self._attempts[seq] = attempt + 1
            if self._poll_error is not None and self._poll_error(attempt):
                raise _transient()
            symbol = (params or {})["fid_input_iscd"]
            price = self.quotes.get(symbol, 100.0)
            return {"output": {"stck_prpr": str(price)}}, ""
        label = (params or {})["label"]
        self.records.append((label, now))
        if label in self.failing:
            raise _transient()
        return {}, ""

    async def start_polling(self) -> None:
        for symbol in _SYMBOLS:
            await self.manager.register(
                order_id=f"ord-{symbol}",
                bot_id="bot-1",
                strategy_id="stg-1",
                symbol=symbol,
                side="sell",
                quantity=1.0,
                order_type="stop",
                stop_price=50.0,
                account_id=_ACCOUNT,
            )
        await self.manager.on_price_update(
            "999999", 100.0, account_id="acc-other", is_exchange_tick=True
        )
        await self.integration.start()
        await self.eventbus.publish(
            StreamDisconnectedEvent(account_id=_ACCOUNT, broker="kis", reason="t")
        )

    async def request(self, label: str, tr_id: str) -> Any:
        self.records.append((f"arrive:{label}", clock.monotonic()))
        await self.gateway._get_rate_limiter(_ACCOUNT).acquire()
        return await self.adapter._request_with_cont(
            "POST", _URL, tr_id, params={"label": label}
        )

    def job(self, label: str, tr_id: str = _ORDER_TR) -> Callable[[], Awaitable[Any]]:
        async def _call() -> Any:
            return await self.request(label, tr_id)

        return _call

    def cancels(self, n: int) -> Callable[[], Awaitable[Any]]:
        async def _call() -> list[Any]:
            return [await self.request(f"cancel{i}", _CANCEL_TR) for i in range(n)]

        return _call

    def index(self, label: str) -> int:
        return next(i for i, (name, _) in enumerate(self.records) if name == label)

    def at(self, label: str) -> float:
        return self.records[self.index(label)][1]

    def polls_between(self, first: str, last: str) -> list[str]:
        start, end = self.index(first), self.index(last)
        return [
            name
            for name, _ in self.records[start + 1 : end]
            if name.startswith("poll#")
        ]


@pytest.fixture
def vclock(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[_SplitClock, _VirtualTime]]:
    _reset_token_cache()
    with clock.use_clock(_SplitClock()) as installed:
        yield installed, _VirtualTime(installed, monkeypatch)
    _reset_token_cache()


def _retry_first_attempt(attempt: int) -> bool:
    return attempt == 0


_POLL_ERRORS = pytest.mark.parametrize(
    "poll_error", [None, _retry_first_attempt], ids=["ok", "retry"]
)


@_POLL_ERRORS
@pytest.mark.parametrize("offset", [1.0, 2.05, 7.77, 13.3])
async def test_order_waits_behind_at_most_one_poll_request(
    vclock: tuple[_SplitClock, _VirtualTime],
    offset: float,
    poll_error: Callable[[int], bool] | None,
) -> None:
    """주문 한 건의 앞에 서는 폴링의 요청은 많아야 한 건이고 대기는 창 하나 이하다."""
    _, vtime = vclock
    h = _Harness(poll_error=poll_error)
    await h.start_polling()
    try:
        (result,) = await vtime.run([(offset, h.job("order"))])
    finally:
        await h.integration.stop()

    assert result == ({}, "")
    assert len(h.polls_between("arrive:order", "order")) <= 1
    assert h.at("order") - h.at("arrive:order") <= _W + _EPS
    assert any(n.startswith("poll#") for n, _ in h.records[: h.index("arrive:order")])


async def _cancel_span(vtime: _VirtualTime, h: _Harness, n: int) -> float:
    (results,) = await vtime.run([(3.0, h.cancels(n))])
    assert results == [({}, "")] * n
    return h.at(f"cancel{n - 1}") - h.at("arrive:cancel0")


@_POLL_ERRORS
async def test_sequential_cancels_each_wait_behind_at_most_one_poll_request(
    vclock: tuple[_SplitClock, _VirtualTime],
    monkeypatch: pytest.MonkeyPatch,
    poll_error: Callable[[int], bool] | None,
) -> None:
    """차례로 낸 취소 스무 건은 건마다 폴링의 요청 많아야 한 건 뒤에 서고, 총 추가
    대기는 그 사이에 낀 폴링의 요청 수를 창당 한도로 나눈 창 이하다."""
    split, vtime = vclock
    n = 20
    alone = _Harness()
    quiet_span = await _cancel_span(vtime, alone, n)

    h = _Harness(poll_error=poll_error)
    await h.start_polling()
    try:
        busy_span = await _cancel_span(vtime, h, n)
    finally:
        await h.integration.stop()

    for i in range(n):
        assert len(h.polls_between(f"arrive:cancel{i}", f"cancel{i}")) <= 1
    interleaved = h.polls_between("arrive:cancel0", f"cancel{n - 1}")
    assert interleaved
    assert busy_span - quiet_span <= math.ceil(len(interleaved) / _LIMIT) * _W + _EPS


async def test_poll_failures_never_open_breaker_and_cancel_passes(
    vclock: tuple[_SplitClock, _VirtualTime],
) -> None:
    """폴링의 시세 조회가 스무 번 넘게 실패해도 차단기는 닫혀 있고 취소가 지나간다."""
    _, vtime = vclock
    h = _Harness(poll_error=lambda attempt: True)
    await h.start_polling()
    try:
        (result,) = await vtime.run([(90.0, h.job("cancel", _CANCEL_TR))])
    finally:
        await h.integration.stop()

    assert len(h.polls_between("poll#1", "arrive:cancel")) >= 20
    assert result == ({}, "")
    assert h.breaker.state == CircuitState.CLOSED
    assert h.breaker.failure_count == 0


async def test_poll_success_does_not_clear_order_failures(
    vclock: tuple[_SplitClock, _VirtualTime],
) -> None:
    """주문의 실패 네 번 뒤의 폴링의 성공은 실패의 횟수를 지우지 않는다."""
    _, vtime = vclock
    h = _Harness()
    h.failing.add("bad")
    counts: list[int] = []

    async def _scenario() -> None:
        for _ in range(4):
            await _swallow(h.request("bad", _ORDER_TR))
        seen = len(h.records)
        for _ in range(200):
            if any(n.startswith("poll#") for n, _ in h.records[seen:]):
                break
            await asyncio.sleep(0.5)
        counts.append(h.breaker.failure_count)
        await _swallow(h.request("bad", _ORDER_TR))

    await h.start_polling()
    try:
        await vtime.run([(2.0, _scenario)])
    finally:
        await h.integration.stop()

    assert counts == [4]
    assert h.breaker.state == CircuitState.OPEN


async def test_open_breaker_blocks_poll_http(
    vclock: tuple[_SplitClock, _VirtualTime],
) -> None:
    """차단기가 열려 있는 동안 폴링은 HTTP를 내지 않는다."""
    _, vtime = vclock
    h = _Harness()
    h.failing.add("bad")
    marks: list[tuple[int, int]] = []

    async def _scenario() -> None:
        for _ in range(5):
            await _swallow(h.request("bad", _ORDER_TR))
        marks.append((len(h.records), h.poll_seq))
        await asyncio.sleep(30.0)

    await h.start_polling()
    try:
        await vtime.run([(2.0, _scenario)])
    finally:
        await h.integration.stop()

    assert h.breaker.state == CircuitState.OPEN
    assert h.polls_between("poll#1", "bad")
    ((seen, seq),) = marks
    later = [n for n, _ in h.records[seen:] if n.startswith("poll#")]
    assert h.poll_seq > seq + 5
    assert later in ([], [f"poll#{seq}"])


async def test_order_triggered_by_poll_price_records_its_failure(
    vclock: tuple[_SplitClock, _VirtualTime],
) -> None:
    """폴링의 가격으로 발동한 주문의 제출의 실패는 차단기에 기록된다."""
    _, vtime = vclock
    h = _Harness()
    h.quotes[_SYMBOLS[0]] = 40.0
    h.failing.add("stop-order")

    async def _submit(event: OrderRequestEvent) -> None:
        await _swallow(h.request("stop-order", _ORDER_TR))

    h.eventbus.subscribe(OrderRequestEvent, _submit)

    async def _until_submitted() -> None:
        for _ in range(200):
            if any(n == "stop-order" for n, _ in h.records):
                break
            await asyncio.sleep(0.5)

    await h.start_polling()
    try:
        await vtime.run([(0.0, _until_submitted)])
    finally:
        await h.integration.stop()

    assert h.breaker.failure_count == 1


async def _swallow(call: Awaitable[Any]) -> None:
    try:
        await call
    except APIError:
        pass
