"""BotStepCompletedEvent 의 signal_count/duration_ms 발행 검증 (#2155).

spec(`docs/specs/bot/04-eventbus-integration.md` §BotStepCompletedEvent)이 계약한
`signal_count`/`duration_ms` 가 4 result(success/timeout/signal_overflow/
error) 발행 경로 모두에서 채워지는지 검증한다. 봇은 새 길의 관리자
(``tests.unit.test_bot_manager_supervised`` 의 틀)로 시작한다.

`duration_ms > 0` 은 wall-clock 에 의존하면 flaky 하므로
``ante.core.clock`` 의 현재 시계를 고정 시계로 바꿔(``use_clock``) 결정적으로
검증한다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import polars as pl
import pytest

from ante.bot import Bot, BotConfig, BotStatus
from ante.core import Database, clock
from ante.eventbus.events import BotStepCompletedEvent, OrderRequestEvent
from ante.strategy import (
    DataProvider,
    OrderView,
    PortfolioView,
    Signal,
    Strategy,
    StrategyContext,
    StrategyMeta,
)
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import ACCT, BOT, COOLDOWN, RUN_TIMEOUT, Rig

# ── Fake 구현체 ──────────────────────────────────


class FakeDataProvider(DataProvider):
    async def get_ohlcv(self, symbol, timeframe="1d", limit=100):
        return pl.DataFrame({"close": [100.0]})

    async def get_current_price(self, symbol):
        return 100.0

    async def get_indicator(self, symbol, indicator, params=None):
        return {}


class FakePortfolioView(PortfolioView):
    def get_positions(self, bot_id):
        return {}

    def get_balance(self, bot_id):
        return {"total": 1000000.0, "available": 500000.0}


class FakeOrderView(OrderView):
    def get_open_orders(self, bot_id):
        return []


def _signal(symbol="005930"):
    return Signal(symbol=symbol, side="buy", quantity=10.0, reason="test")


class Steps:
    """전략의 스텝 횟수(테스트마다 비운다)."""

    calls = 0


async def _rest() -> list[Signal]:
    """놓지 않는 사건을 기다리며 멈춘다(첫 스텝 뒤의 스텝, 시간 초과의 스텝)."""
    await asyncio.Event().wait()
    return []


class TwoSignalStrategy(Strategy):
    """첫 step 에 2개 시그널을 반환한 뒤 쉰다."""

    meta = StrategyMeta(name="two_signal", version="1.0.0", description="test")

    async def on_step(self, context) -> list[Signal]:
        Steps.calls += 1
        if Steps.calls > 1:
            return await _rest()
        return [_signal(), _signal()]


class EmptyStrategy(Strategy):
    """첫 step 에 시그널 없이 정상 반환한 뒤 쉰다."""

    meta = StrategyMeta(name="empty", version="1.0.0", description="test")

    async def on_step(self, context) -> list[Signal]:
        Steps.calls += 1
        if Steps.calls > 1:
            return await _rest()
        return []


class OverflowStrategy(Strategy):
    """max_signals_per_step 를 초과하는 시그널(5개)을 반환."""

    meta = StrategyMeta(name="overflow", version="1.0.0", description="test")

    async def on_step(self, context) -> list[Signal]:
        Steps.calls += 1
        return [_signal() for _ in range(5)]


class TimeoutStrategy(Strategy):
    """on_step 에서 실제로 멈춰 타임아웃을 유발."""

    meta = StrategyMeta(name="timeout", version="1.0.0", description="test")

    async def on_step(self, context) -> list[Signal]:
        Steps.calls += 1
        return await _rest()


class RaiseStrategy(Strategy):
    """on_step 에서 예외를 발생시켜 outer except(error) 경로 진입."""

    meta = StrategyMeta(name="raise", version="1.0.0", description="test")

    async def on_step(self, context) -> list[Signal]:
        Steps.calls += 1
        raise RuntimeError("boom")


# ── Fixtures ──────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_steps() -> Iterator[None]:
    Steps.calls = 0
    yield
    Steps.calls = 0


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(str(tmp_path / "manager.db"))
    await db.connect()
    made = Rig(db, tmp_path)
    try:
        await made.setup()
        yield made
    finally:
        await made.close()


def _ctx(portfolio: PortfolioView | None = None) -> StrategyContext:
    return StrategyContext(
        bot_id=BOT,
        data_provider=FakeDataProvider(),
        portfolio=portfolio or FakePortfolioView(),
        order_view=FakeOrderView(),
    )


async def _start(
    rig: Rig,
    strategy_cls: type[Strategy],
    *,
    ctx: StrategyContext | None = None,
    step_timeout: float | None = None,
    max_failures: int | None = None,
    **config: Any,
) -> Bot:
    """spec 범위 통과값으로 만든 봇의 실행 간격(과 시간 제한)을 짧게 swap 해 시작한다.

    (invariant validation 은 통과시키고 실제 timeout/interval 비교만 짧게.)
    """
    made = BotConfig(
        bot_id=BOT,
        strategy_id=f"s-{BOT}",
        account_id=ACCT,
        interval_seconds=60,
        step_timeout_seconds=RUN_TIMEOUT,
        restart_cooldown_seconds=COOLDOWN,
        **config,
    )
    bot = await rig.manager.create_bot(made, strategy_cls, ctx or _ctx())
    bot.config.interval_seconds = 0
    if step_timeout is not None:
        bot.config.step_timeout_seconds = step_timeout  # type: ignore[assignment]
    if max_failures is not None:
        bot._max_consecutive_failures = max_failures
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    return bot


def _captured(rig: Rig) -> list[BotStepCompletedEvent]:
    return rig.of(BotStepCompletedEvent)


async def _run_ended(rig: Rig) -> None:
    """실행이 실패로 끝나 재시작의 잠에 들기를 기다린다."""
    await until(lambda: rig.clock.live(COOLDOWN) == 1, seconds=5)


class _ScriptedClock:
    """단조 값을 정한 순서로 돌려주는 시계(벽시계는 manual_clock에 맡긴다).

    값이 다 떨어지면 마지막 값을 계속 돌려준다. duration 계산을 flake 없이
    검증한다.
    """

    def __init__(self, base) -> None:
        self._base = base
        self._seq = iter(())
        self._last = base.monotonic()

    def script(self, values) -> None:
        self._seq = iter(values)
        self._last = values[-1]

    def now(self, tz):
        return self._base.now(tz)

    def monotonic(self) -> float:
        try:
            self._last = next(self._seq)
        except StopIteration:
            pass
        return self._last


@pytest.fixture
def step_clock(manual_clock):
    with clock.use_clock(_ScriptedClock(manual_clock)) as scripted:
        yield scripted


# ── Tests ─────────────────────────────────────


class TestBotStepCompletedFields:
    async def test_success_with_signals(self, rig, step_clock):
        """success: signal_count == 발행 signal 수, duration_ms > 0."""
        # on_step 직전(t0), wait_for 정상 반환 직후(t0+0.5)
        step_clock.script([10.0, 10.5])

        await _start(rig, TwoSignalStrategy)
        await until(lambda: Steps.calls == 2, seconds=5)

        success = [e for e in _captured(rig) if e.result == "success"]
        assert len(success) == 1
        evt = success[0]
        assert evt.signal_count == 2
        assert evt.duration_ms == 500
        assert evt.duration_ms > 0

    async def test_success_no_signals(self, rig, step_clock):
        """success(시그널 없음): signal_count == 0, duration_ms > 0."""
        step_clock.script([1.0, 1.25])

        await _start(rig, EmptyStrategy)
        await until(lambda: Steps.calls == 2, seconds=5)

        success = [e for e in _captured(rig) if e.result == "success"]
        assert len(success) == 1
        assert success[0].signal_count == 0
        assert success[0].duration_ms == 250
        assert success[0].duration_ms > 0

    async def test_signal_overflow(self, rig, step_clock):
        """signal_overflow: signal_count == 실제 시그널 수, duration_ms > 0."""
        # delta=0.125 → 이진수로 정확히 표현 가능(부동소수점 floor 안전)
        step_clock.script([100.0, 100.125])

        # 첫 overflow 에서 실행이 끝나도록 max_consecutive_failures=1
        await _start(rig, OverflowStrategy, max_signals_per_step=2, max_failures=1)
        await _run_ended(rig)

        overflow = [e for e in _captured(rig) if e.result == "signal_overflow"]
        assert len(overflow) == 1
        evt = overflow[0]
        assert evt.signal_count == 5
        assert evt.duration_ms == 125
        assert evt.duration_ms > 0

    async def test_timeout(self, rig, step_clock):
        """timeout: signal_count == 0, duration_ms > 0."""
        # step_start(t0), timeout emit 시점(t0+0.0625 — 이진수 정확값)
        step_clock.script([50.0, 50.0625])

        # 실제로 멈춘 스텝을 짧은 시간 제한이 끊는다. 첫 timeout 에서 실행이 끝난다.
        await _start(rig, TimeoutStrategy, step_timeout=0.01, max_failures=1)
        await _run_ended(rig)

        timeout = [e for e in _captured(rig) if e.result == "timeout"]
        assert len(timeout) == 1
        evt = timeout[0]
        assert evt.signal_count == 0
        assert evt.duration_ms == 62
        assert evt.duration_ms > 0

    async def test_error(self, rig, step_clock):
        """error(outer except): signal_count == 0, duration_ms > 0."""
        # step_start(t0), error emit 시점(t0+0.75)
        step_clock.script([200.0, 200.75])

        bot = await _start(rig, RaiseStrategy)
        await _run_ended(rig)

        assert bot.status == BotStatus.ERROR
        error = [e for e in _captured(rig) if e.result == "error"]
        assert len(error) == 1
        evt = error[0]
        assert evt.signal_count == 0
        assert evt.duration_ms == 750
        assert evt.duration_ms > 0


# ── duration_ms 의 측정 구간 ──────────────────────


class _FailOnSecondPositions(FakePortfolioView):
    def __init__(self) -> None:
        self.calls = 0

    def get_positions(self, bot_id):
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("positions down")
        return {}


class TestBotStepDurationWindow:
    async def test_success_duration_excludes_signal_publish_time(
        self, rig, manual_clock
    ):
        """success 의 duration_ms 는 on_step 실행 시간만 잰다(시그널 발행 시간 제외)."""
        published: list[OrderRequestEvent] = []

        async def _slow_order_handler(event: OrderRequestEvent) -> None:
            published.append(event)
            manual_clock.advance(2.0)

        rig.bus.subscribe(OrderRequestEvent, _slow_order_handler)

        class _TimedStrategy(Strategy):
            meta = StrategyMeta(name="timed", version="1.0.0", description="test")

            async def on_step(self, context) -> list[Signal]:
                Steps.calls += 1
                if Steps.calls > 1:
                    return await _rest()
                manual_clock.advance(0.5)
                return [_signal()]

        await _start(rig, _TimedStrategy)
        await until(lambda: Steps.calls == 2, seconds=5)

        assert len(published) == 1
        success = [e for e in _captured(rig) if e.result == "success"]
        assert len(success) == 1
        assert success[0].duration_ms == 500

    async def test_error_before_on_step_reports_zero_duration(self, rig, manual_clock):
        """앞 반복의 step 시작 시각이 다음 반복의 error duration_ms 에 새지 않는다."""
        portfolio = _FailOnSecondPositions()

        class _QuickStrategy(Strategy):
            meta = StrategyMeta(name="quick", version="1.0.0", description="test")

            async def on_step(self, context) -> list[Signal]:
                Steps.calls += 1
                manual_clock.advance(0.5)
                return []

        bot = await _start(rig, _QuickStrategy, ctx=_ctx(portfolio))
        await _run_ended(rig)

        assert portfolio.calls == 2
        assert bot.status == BotStatus.ERROR
        captured = _captured(rig)
        assert [e.result for e in captured] == ["success", "error"]
        error = captured[1]
        assert error.message == "positions down"
        assert error.duration_ms == 0
