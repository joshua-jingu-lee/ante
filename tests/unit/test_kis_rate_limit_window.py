"""KIS 어댑터 요청 창(창당 한도)과 토큰 쿨다운의 시계 단위 테스트 (#2784).

- 요청 창은 깬 뒤의 단조 시각을 기록하고, 판정·대기·기록을 잠금 하나로 묶는다.
- 쿨다운은 단조 마감으로 재고, 예외의 ``cooldown_until``은 raise 시점의 잔여로 만든다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import pytest

import ante.broker.kis as kis_module
from ante.broker import KISAdapter
from ante.broker.kis import (
    TOKEN_RATE_LIMIT_COOLDOWN_SECONDS,
    _record_token_cooldown,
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
    return adapter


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
    return KISAdapter(
        {
            "app_key": "rate_key",
            "app_secret": "secret",
            "account_no": "1111111101",
            "is_paper": is_paper,
        }
    )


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
