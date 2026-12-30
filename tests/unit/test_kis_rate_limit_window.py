"""KIS 어댑터 요청 창(창당 한도)과 토큰 쿨다운의 시계 단위 테스트 (#2784).

- 요청 창은 깬 뒤의 단조 시각을 기록하고, 판정·대기·기록을 잠금 하나로 묶는다.
- 쿨다운은 단조 마감으로 재고, 예외의 ``cooldown_until``은 raise 시점의 잔여로 만든다.
"""

from __future__ import annotations

import asyncio
import heapq
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import pytest

import ante.broker.kis as kis_module
from ante.broker import KISAdapter
from ante.broker.exceptions import (
    APIError,
    AuthenticationError,
    TokenRateLimitError,
)
from ante.broker.kis import (
    TOKEN_RATE_LIMIT_COOLDOWN_SECONDS,
    _raise_token_rate_limit,
    _record_token_cooldown,
    _reset_token_cache,
    _token_cooldown_until,
)
from ante.core import clock

_WINDOW = 1.15
_LIMIT = 2
_WALL_AT = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)


class _SplitClock:
    """벽시계와 단조 값을 따로 움직일 수 있는 시계 대역."""

    def __init__(self) -> None:
        self._at = _WALL_AT
        self._monotonic = 1000.0

    def now(self, tz: tzinfo | None) -> datetime:
        if tz is None:
            return self._at.astimezone().replace(tzinfo=None)
        return self._at.astimezone(tz)

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        assert seconds >= 0
        self._at += timedelta(seconds=seconds)
        self._monotonic += seconds

    def shift_wall(self, seconds: float) -> None:
        self._at += timedelta(seconds=seconds)


@pytest.fixture
def split_clock() -> Iterator[_SplitClock]:
    with clock.use_clock(_SplitClock()) as installed:
        yield installed


@pytest.fixture
def yielding_sleep(
    split_clock: _SplitClock, monkeypatch: pytest.MonkeyPatch
) -> list[float]:
    """시계를 잔 만큼 나아가게 한 뒤 실제로 한 번 양보하는 가짜 sleep."""
    original_sleep = asyncio.sleep
    slept: list[float] = []

    async def _fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        slept.append(delay)
        split_clock.advance(delay)
        await original_sleep(0)

    monkeypatch.setattr(kis_module.asyncio, "sleep", _fake_sleep)
    return slept


def _make_adapter() -> KISAdapter:
    adapter = KISAdapter(
        {
            "app_key": "rate_key",
            "app_secret": "secret",
            "account_no": "1111111101",
            "is_paper": True,
        }
    )
    adapter._rate_limit_per_window = _LIMIT
    _fill_far_token(adapter)
    return adapter


def _fill_far_token(adapter: KISAdapter) -> None:
    adapter.access_token = "fake-far-token"
    adapter.token_expires_at = clock.now(UTC) + timedelta(hours=24)


async def _send(adapter: KISAdapter) -> float:
    await adapter._rate_limit_wait()
    return clock.monotonic()


def _advance_to(split_clock: _SplitClock, base: float, offset: float) -> None:
    target = base + offset
    if split_clock.monotonic() < target:
        split_clock.advance(target - split_clock.monotonic())


def _max_in_any_window(sends: list[float]) -> int:
    return max(sum(1 for s in sends if t - _WINDOW < s <= t) for t in sends)


class TestRequestWindow:
    async def test_sequential_sends_never_exceed_limit_in_any_window(
        self, split_clock: _SplitClock, yielding_sleep: list[float]
    ) -> None:
        """잠들기 전 시각을 기록하면 1.15·1.25·1.75초 송신이 한 창에 셋이 된다."""
        adapter = _make_adapter()
        base = split_clock.monotonic()
        sends: list[float] = []
        for offset in (0.0, 0.1, 0.6, 1.2, 1.25):
            _advance_to(split_clock, base, offset)
            sends.append(await _send(adapter))

        assert _max_in_any_window(sends) <= _LIMIT
        assert [s - base for s in sends] == pytest.approx(
            [0.0, 0.1, 1.15, 1.25, 2.3], abs=1e-9
        )

    async def test_concurrent_sends_on_full_window_keep_limit(
        self, split_clock: _SplitClock, yielding_sleep: list[float]
    ) -> None:
        """창이 찬 상태에서 동시에 든 셋은 든 순서대로 줄을 서서 한도를 지킨다."""
        adapter = _make_adapter()
        base = split_clock.monotonic()
        sends = [await _send(adapter)]
        _advance_to(split_clock, base, 0.1)
        sends.append(await _send(adapter))
        _advance_to(split_clock, base, 0.2)

        sends.extend(await asyncio.gather(*(_send(adapter) for _ in range(3))))

        assert _max_in_any_window(sends) <= _LIMIT
        assert sends == sorted(sends), "먼저 든 요청이 먼저 나가야 한다"
        assert [s - base for s in sends] == pytest.approx(
            [0.0, 0.1, 1.15, 1.25, 2.3], abs=1e-9
        )
        assert yielding_sleep == pytest.approx([0.95, 0.1, 1.05], abs=1e-9)

    async def test_early_wakeup_rechecks_window_before_sending(
        self, split_clock: _SplitClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """요청보다 일찍 깨면 창을 다시 보고 남은 만큼 더 잔다."""
        original_sleep = asyncio.sleep
        slept: list[float] = []

        async def _early_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
            slept.append(delay)
            split_clock.advance(delay - 0.5 if delay > 0.5 else delay)
            await original_sleep(0)

        monkeypatch.setattr(kis_module.asyncio, "sleep", _early_sleep)
        adapter = _make_adapter()
        base = split_clock.monotonic()
        sends = [await _send(adapter)]
        _advance_to(split_clock, base, 0.1)
        sends.append(await _send(adapter))
        _advance_to(split_clock, base, 0.2)

        sends.append(await _send(adapter))

        assert _max_in_any_window(sends) <= _LIMIT
        assert sends[-1] - base == pytest.approx(_WINDOW, abs=1e-9)
        assert slept == pytest.approx([0.95, 0.5], abs=1e-9)

    async def test_wall_clock_going_back_does_not_stretch_wait(
        self, split_clock: _SplitClock, yielding_sleep: list[float]
    ) -> None:
        """벽시계만 한 시간 뒤로 가도 대기는 창의 잔여를 넘지 않는다."""
        adapter = _make_adapter()
        base = split_clock.monotonic()
        await _send(adapter)
        _advance_to(split_clock, base, 0.1)
        await _send(adapter)
        _advance_to(split_clock, base, 0.5)
        split_clock.shift_wall(-3600.0)

        sent = await _send(adapter)

        assert yielding_sleep == pytest.approx([0.65], abs=1e-9)
        assert sent - base == pytest.approx(_WINDOW, abs=1e-9)

    async def test_wall_clock_going_forward_does_not_empty_window(
        self, split_clock: _SplitClock, yielding_sleep: list[float]
    ) -> None:
        """벽시계만 앞으로 가도 창은 비지 않고 한도를 지킨다."""
        adapter = _make_adapter()
        base = split_clock.monotonic()
        sends = [await _send(adapter)]
        _advance_to(split_clock, base, 0.1)
        sends.append(await _send(adapter))
        _advance_to(split_clock, base, 0.5)
        split_clock.shift_wall(3600.0)

        sends.append(await _send(adapter))

        assert _max_in_any_window(sends) <= _LIMIT
        assert sends[-1] - base == pytest.approx(_WINDOW, abs=1e-9)


class TestTokenCooldownMonotonic:
    def test_wall_forward_does_not_release_cooldown_early(
        self, split_clock: _SplitClock
    ) -> None:
        """벽시계가 앞으로 가도 쿨다운은 단조 60초 동안 이어진다."""
        _record_token_cooldown("cool_key")
        split_clock.advance(10.0)
        split_clock.shift_wall(3600.0)

        until = _token_cooldown_until("cool_key")

        assert until is not None
        assert until - clock.now(UTC) == timedelta(seconds=50.0)
        split_clock.advance(TOKEN_RATE_LIMIT_COOLDOWN_SECONDS - 10.0)
        assert _token_cooldown_until("cool_key") is None

    def test_wall_back_does_not_extend_cooldown(self, split_clock: _SplitClock) -> None:
        """벽시계가 뒤로 가도 쿨다운은 단조 60초에 풀린다."""
        _record_token_cooldown("cool_key")
        split_clock.shift_wall(-3600.0)
        split_clock.advance(TOKEN_RATE_LIMIT_COOLDOWN_SECONDS - 0.5)

        until = _token_cooldown_until("cool_key")

        assert until is not None
        assert until - clock.now(UTC) == timedelta(seconds=0.5)
        split_clock.advance(0.5)
        assert _token_cooldown_until("cool_key") is None


_PER_SECOND_WINDOW = 1.15


def _make_real_limit_adapter(*, is_paper: bool) -> KISAdapter:
    adapter = KISAdapter(
        {
            "app_key": "rate_key",
            "app_secret": "secret",
            "account_no": "1111111101",
            "is_paper": is_paper,
        }
    )
    _fill_far_token(adapter)
    return adapter


def _max_in_window(sends: list[float], window: float) -> int:
    return max(sum(1 for s in sends if t - window < s <= t) for t in sends)


class TestPerSecondWindow:
    """#3383: 어댑터의 창은 1.15초에 실전 3회·모의 1회다."""

    def test_constructor_limits_and_window_constant(self) -> None:
        """생성자의 한도와 창의 길이를 잠근다."""
        assert kis_module._RATE_WINDOW_SECONDS == _PER_SECOND_WINDOW
        paper = _make_real_limit_adapter(is_paper=True)
        live = _make_real_limit_adapter(is_paper=False)
        assert paper._rate_limit_per_window == 1
        assert live._rate_limit_per_window == 3

    @pytest.mark.parametrize(("is_paper", "limit"), [(True, 1), (False, 3)])
    async def test_ten_concurrent_sends_keep_per_window_limit(
        self,
        split_clock: _SplitClock,
        yielding_sleep: list[float],
        is_paper: bool,
        limit: int,
    ) -> None:
        """동시 요청 열 건이 어느 1.15초 구간에도 한도 이하로 든 순서대로 나간다."""
        adapter = _make_real_limit_adapter(is_paper=is_paper)
        base = split_clock.monotonic()
        order: list[int] = []

        async def _numbered(i: int) -> float:
            sent = await _send(adapter)
            order.append(i)
            return sent

        sends = list(await asyncio.gather(*(_numbered(i) for i in range(10))))

        assert _max_in_window(sends, _PER_SECOND_WINDOW) <= limit
        assert order == list(range(10)), "먼저 든 요청이 먼저 나가야 한다"
        assert sends == sorted(sends)
        assert sends[limit - 1] == base
        for i in range(limit, 10):
            assert sends[i - limit] <= sends[i] - _PER_SECOND_WINDOW
            assert sends[i] - sends[i - limit] == pytest.approx(
                _PER_SECOND_WINDOW, abs=1e-9
            )
        if is_paper:
            assert sends[0] <= sends[1] - _PER_SECOND_WINDOW


_PAPER_ORDER_TR = "VTTC0012U"
_QUERY_TR = "FAKEQUERY01"
_FAKE_URL = "https://example.invalid/uapi/fake"


class _RecordingTimes(deque[float]):
    """창에 적힌 시각을 모두 남기는 기록 대역."""

    def __init__(self) -> None:
        super().__init__()
        self.appended: list[float] = []

    def append(self, value: float) -> None:
        self.appended.append(value)
        super().append(value)


class _VirtualTime:
    """깨울 시각의 순서대로 단조 시계를 옮기는 가상 시간 스케줄러(실제 대기 없음)."""

    def __init__(
        self, split_clock: _SplitClock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._clock = split_clock
        self._yield = asyncio.sleep
        self._heap: list[tuple[float, int, asyncio.Future[None]]] = []
        self._seq = 0
        self.slept: list[float] = []
        monkeypatch.setattr(kis_module.asyncio, "sleep", self._sleep)

    def _park(self, wake_at: float) -> asyncio.Future[None]:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (wake_at, self._seq, fut))
        self._seq += 1
        return fut

    async def _sleep(self, delay: float, *args: Any, **kwargs: Any) -> None:
        self.slept.append(delay)
        await self._park(self._clock.monotonic() + delay)

    async def _settle(self) -> None:
        for _ in range(200):
            await self._yield(0)

    async def run(
        self, jobs: list[tuple[float, Callable[[], Awaitable[Any]]]]
    ) -> list[Any]:
        base = self._clock.monotonic()

        async def _start(offset: float, job: Callable[[], Awaitable[Any]]) -> Any:
            await self._park(base + offset)
            return await job()

        tasks = [asyncio.ensure_future(_start(off, job)) for off, job in jobs]
        while True:
            await self._settle()
            if all(t.done() for t in tasks):
                break
            assert self._heap, "깨울 것이 없는데 끝나지 않은 요청이 있다"
            wake_at, _, fut = heapq.heappop(self._heap)
            if wake_at > self._clock.monotonic():
                self._clock.advance(wake_at - self._clock.monotonic())
            fut.set_result(None)
        return [t.exception() or t.result() for t in tasks]


class _SendHarness:
    """송신 시각·차단기 실패·토큰 발급을 가로채는 어댑터 대역."""

    def __init__(
        self,
        *,
        is_paper: bool,
        errors: dict[str, list[BaseException]] | None = None,
        token_left: timedelta = timedelta(hours=24),
        issue_delay: float = 0.0,
        issue_error: Callable[[], None] | None = None,
    ) -> None:
        self.adapter = _make_real_limit_adapter(is_paper=is_paper)
        self.adapter.token_expires_at = clock.now(UTC) + token_left
        self.times = _RecordingTimes()
        self.adapter._request_times = self.times
        self.sends: list[tuple[str, float]] = []
        self.issued = 0
        self.failures = 0
        self._errors = errors or {}

        async def _send_http(
            method: str,
            url: str,
            headers: dict[str, str],
            params: dict[str, str] | None,
            json_data: dict[str, Any] | None,
            timeout: float,
        ) -> tuple[dict[str, Any], str]:
            label = (params or {})["label"]
            self.sends.append((label, clock.monotonic()))
            queued = self._errors.get(label)
            if queued:
                raise queued.pop(0)
            return {"rt_cd": "0"}, ""

        async def _issue_token() -> tuple[str, datetime]:
            self.issued += 1
            if issue_delay:
                await kis_module.asyncio.sleep(issue_delay)
            if issue_error is not None:
                issue_error()
            return "fake-new-token", clock.now(UTC) + timedelta(hours=24)

        breaker = self.adapter._circuit_breaker
        original_record_failure = breaker.record_failure

        def _record_failure() -> None:
            self.failures += 1
            original_record_failure()

        self.adapter._send_http = _send_http  # type: ignore[method-assign]
        self.adapter._issue_token = _issue_token  # type: ignore[method-assign]
        breaker.record_failure = _record_failure  # type: ignore[method-assign]

    def job(self, label: str, tr_id: str = _QUERY_TR) -> Callable[[], Awaitable[Any]]:
        async def _call() -> Any:
            return await self.adapter._request_with_cont(
                "GET", _FAKE_URL, tr_id, params={"label": label}
            )

        return _call

    def times_of(self, label: str) -> list[float]:
        return [at for name, at in self.sends if name == label]


def _rate_exceeded() -> APIError:
    return APIError(
        "KIS API Error [EGW00201]: 초당 거래 건수 초과",
        error_code="EGW00201",
        retryable=True,
    )


@pytest.fixture
def vtime(
    split_clock: _SplitClock, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_VirtualTime]:
    _reset_token_cache()
    yield _VirtualTime(split_clock, monkeypatch)
    _reset_token_cache()


class TestRetryPassesWindow:
    """#3514: 재시도도 새로 온 요청으로 창을 지나고 창의 기록은 인증 확인 뒤다."""

    async def test_paper_retry_queues_behind_later_request(
        self, split_clock: _SplitClock, vtime: _VirtualTime
    ) -> None:
        """모의: 0초 주문이 한도 초과로 재시도하면 0.5초 주문 뒤 2.3초에 나간다."""
        h = _SendHarness(is_paper=True, errors={"order": [_rate_exceeded()]})
        base = split_clock.monotonic()

        await vtime.run(
            [
                (0.0, h.job("order", _PAPER_ORDER_TR)),
                (0.5, h.job("later", _PAPER_ORDER_TR)),
            ]
        )

        sent = [at for _, at in h.sends]
        assert _max_in_window(sent, _PER_SECOND_WINDOW) <= 1
        assert [at - base for at in h.times_of("order")] == pytest.approx(
            [0.0, 2.3], abs=1e-9
        )
        assert [at - base for at in h.times_of("later")] == pytest.approx(
            [1.15], abs=1e-9
        )
        assert h.times.appended == sent

    async def test_an_order_sent_again_goes_before_a_waiting_read(
        self, split_clock: _SplitClock, vtime: _VirtualTime
    ) -> None:
        """모의: 한도 초과로 재시도하는 주문은 줄에 먼저 선 조회의 앞이다 (#4010)."""
        h = _SendHarness(is_paper=True, errors={"order": [_rate_exceeded()]})
        base = split_clock.monotonic()

        await vtime.run([(0.0, h.job("order", _PAPER_ORDER_TR)), (0.5, h.job("query"))])

        assert [(name, round(at - base, 6)) for name, at in h.sends] == [
            ("order", 0.0),
            ("order", 1.15),
            ("query", 2.3),
        ]

    async def test_live_retry_keeps_three_per_window(
        self, split_clock: _SplitClock, vtime: _VirtualTime
    ) -> None:
        """실전: 재시도와 0.2·0.4·0.9초 주문을 합쳐 어느 구간에도 3건 이하다."""
        h = _SendHarness(is_paper=False, errors={"order": [_rate_exceeded()]})
        base = split_clock.monotonic()

        await vtime.run(
            [
                (0.0, h.job("order", "TTTC0012U")),
                (0.2, h.job("q1", "TTTC0012U")),
                (0.4, h.job("q2", "TTTC0012U")),
                (0.9, h.job("q3", "TTTC0012U")),
            ]
        )

        sent = [at for _, at in h.sends]
        assert _max_in_window(sent, _PER_SECOND_WINDOW) <= 3
        assert [at - base for at in h.times_of("order")] == pytest.approx(
            [0.0, 1.35], abs=1e-9
        )
        assert [at - base for at in h.times_of("q3")] == pytest.approx([1.15], abs=1e-9)

    async def test_exhausted_retries_each_pass_window(
        self, split_clock: _SplitClock, vtime: _VirtualTime
    ) -> None:
        """조회의 한도 초과 세 번: 세 번 보내고 마지막 오류와 차단기 실패 3회는 같다."""
        last = _rate_exceeded()
        h = _SendHarness(
            is_paper=True,
            errors={"query": [_rate_exceeded(), _rate_exceeded(), last]},
        )
        base = split_clock.monotonic()

        (result,) = await vtime.run([(0.0, h.job("query"))])

        assert result is last
        sent = h.times_of("query")
        assert [at - base for at in sent] == pytest.approx([0.0, 1.15, 3.15], abs=1e-9)
        assert _max_in_window(sent, _PER_SECOND_WINDOW) <= 1
        assert h.failures == 3
        assert vtime.slept == pytest.approx([1.0, 0.15, 2.0], abs=1e-9)

    async def test_new_order_timeout_is_not_resent(
        self, split_clock: _SplitClock, vtime: _VirtualTime
    ) -> None:
        """신규 주문의 시간 초과는 여전히 한 번만 보내고 접수 여부 미상으로 끝난다."""
        h = _SendHarness(is_paper=True, errors={"order": [TimeoutError()]})

        (result,) = await vtime.run([(0.0, h.job("order", _PAPER_ORDER_TR))])

        assert isinstance(result, APIError)
        assert result.error_code == kis_module.ORDER_OUTCOME_UNKNOWN
        assert len(h.sends) == 1
        assert len(h.times.appended) == 1
        assert h.failures == 1

    @pytest.mark.parametrize("is_paper", [True, False])
    async def test_reissue_while_queued_keeps_window_and_order(
        self, split_clock: _SplitClock, vtime: _VirtualTime, is_paper: bool
    ) -> None:
        """줄에서 기다리는 동안 토큰이 재발급돼도 한도 안에서 도착 순서대로 나간다."""
        h = _SendHarness(
            is_paper=is_paper,
            token_left=timedelta(minutes=5, seconds=0.5),
            issue_delay=2.5,
        )
        base = split_clock.monotonic()
        offsets = [0.0, 0.1, 0.2] if is_paper else [i / 10 for i in range(10)]
        labels = [f"q{i}" for i in range(len(offsets))]

        await vtime.run(
            [(off, h.job(name)) for off, name in zip(offsets, labels, strict=True)]
        )

        sent = [at for _, at in h.sends]
        limit = 1 if is_paper else 3
        assert _max_in_window(sent, _PER_SECOND_WINDOW) <= limit
        assert [name for name, _ in h.sends] == labels
        assert h.times.appended == sent
        assert h.issued == 1
        expected = (
            [0.0, 3.65, 4.8]
            if is_paper
            else [0.0, 0.1, 0.2, 3.0, 3.0, 3.0, 4.15, 4.15, 4.15, 5.3]
        )
        assert [at - base for at in sent] == pytest.approx(expected, abs=1e-9)

    @pytest.mark.parametrize("kind", ["auth", "cooldown"])
    async def test_auth_failure_inside_line_releases_without_record(
        self, split_clock: _SplitClock, vtime: _VirtualTime, kind: str
    ) -> None:
        """줄 안의 인증 확인이 실패하면 보내지 않고 줄에서 빠지며 창에 적지 않는다."""

        def _fail() -> None:
            if kind == "auth":
                raise AuthenticationError("fake 인증 실패")
            _raise_token_rate_limit("rate_key")

        h = _SendHarness(
            is_paper=True,
            token_left=timedelta(minutes=5, seconds=0.5),
            issue_error=_fail,
        )
        h.times.append(split_clock.monotonic())

        (result,) = await vtime.run([(0.0, h.job("query"))])

        expected = AuthenticationError if kind == "auth" else TokenRateLimitError
        assert isinstance(result, expected)
        assert h.sends == []
        assert len(h.times.appended) == 1
        assert h.adapter._request_line._line == []
        assert h.adapter._request_line._awake is None
        assert h.issued == 1
