"""Bot Runtime Guard 테스트 — on_step 타임아웃 및 Signal 수 상한.

새 길의 관리자(``tests.unit.test_bot_manager_supervised`` 의 틀)로 시작한다. 시간
초과는 실제로 멈춘 스텝을 짧은 시간 제한이 끊어서 만든다 — 설정의 검증을 통과한
뒤 스텝의 시간 제한을 실제 시간 ``STALL`` 초로 바꿔 끼운다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from ante.bot.bot import Bot
from ante.bot.config import BotConfig, BotStatus
from ante.bot.lifecycle import RunEnd, Stage
from ante.core import Database
from ante.eventbus.events import (
    BotErrorEvent,
    BotStepCompletedEvent,
    OrderRequestEvent,
)
from ante.strategy.base import Signal, Strategy, StrategyMeta
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import ACCT, BOT, COOLDOWN, RUN_TIMEOUT, Rig

STALL = 0.05


class Guarded(Strategy):
    """``plan`` 의 차례대로 스텝을 돈다. 계획이 끝난 뒤의 스텝은 쉰다.

    ``stall`` 은 놓지 않는 사건을 기다리며 멈추고, ``ok`` 는 곧바로 끝나며 스텝의
    시간 제한을 넉넉한 값으로 되돌린다(뒤의 쉬는 스텝이 시간 초과로 세지 않게).
    ``one`` 은 시그널 하나, ``mass`` 는 시그널 백 개를 돌려준다. 스텝에 들어갈
    때마다 그 실행의 연속 실패 수를 ``seen`` 에 적는다.
    """

    meta = StrategyMeta(name="guard", version="1.0.0", description="guard")
    plan: list[str] = []
    seen: list[int] = []
    calls = 0
    bot: Bot | None = None

    async def on_step(self, context: dict) -> list[Signal]:
        Guarded.calls += 1
        assert Guarded.bot is not None
        Guarded.seen.append(Guarded.bot._run.consecutive_failures)
        kind = (
            Guarded.plan[Guarded.calls - 1]
            if Guarded.calls <= len(Guarded.plan)
            else ""
        )
        if kind == "ok":
            Guarded.bot.config.step_timeout_seconds = RUN_TIMEOUT  # type: ignore[assignment]
            return []
        if kind == "one":
            return [Signal(symbol="005930", side="buy", quantity=1.0)]
        if kind == "mass":
            return [
                Signal(symbol=f"0{i:05d}", side="buy", quantity=1.0) for i in range(100)
            ]
        await asyncio.Event().wait()
        return []


def _clear() -> None:
    Guarded.plan = []
    Guarded.seen = []
    Guarded.calls = 0
    Guarded.bot = None


@pytest.fixture(autouse=True)
def _reset_guarded() -> Iterator[None]:
    _clear()
    yield
    _clear()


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


async def _run(
    rig: Rig, plan: list[str], *, stall: bool = False, max_signals: int = 50
) -> Bot:
    """계획을 건 전략으로 봇을 만들어 시작한다(실행 간격은 0초로 바꿔 끼운다)."""
    Guarded.plan = plan
    bot = await rig.create(Guarded, max_signals_per_step=max_signals)
    Guarded.bot = bot
    bot.config.interval_seconds = 0
    if stall:
        bot.config.step_timeout_seconds = STALL  # type: ignore[assignment]
    await asyncio.wait_for(rig.manager.start_bot(BOT), 5)
    return bot


def _steps(rig: Rig) -> list[tuple[str, str]]:
    return [(e.result, e.message) for e in rig.of(BotStepCompletedEvent)]


def _timeouts(*numbers: int) -> list[tuple[str, str]]:
    return [("timeout", f"on_step timeout ({n}/3)") for n in numbers]


# ── US-1: on_step 타임아웃 ──────────────────────


class TestStepTimeout:
    """on_step 타임아웃 테스트."""

    async def test_timeout_skips_step(self, rig: Rig) -> None:
        """타임아웃 발생 시 해당 주기 스킵 + 카운터 증가, 다음 주기는 다시 돈다."""
        bot = await _run(rig, ["stall", "ok"], stall=True)
        await until(lambda: Guarded.calls == 3, seconds=5)

        # 1회 타임아웃 → 다음 주기 → 2회차 on_step 이 정상으로 끝남
        assert _steps(rig) == [*_timeouts(1), ("success", "signals=0")]
        assert Guarded.seen[:2] == [0, 1]
        # OrderRequestEvent 발행 없음 (타임아웃으로 Signal 미수집)
        assert rig.of(OrderRequestEvent) == []
        assert bot._run.consecutive_failures == 0

    async def test_consecutive_timeout_transitions_to_error(self, rig: Rig) -> None:
        """연속 3회 타임아웃 시 실행이 실패로 끝나 ERROR 표시 + BotErrorEvent 발행."""
        bot = await _run(rig, ["stall"] * 3, stall=True)
        await until(lambda: rig.clock.live(COOLDOWN) == 1, seconds=5)

        assert bot.status == BotStatus.ERROR
        assert bot._run.consecutive_failures == 3
        assert bot._run.end is RunEnd.TIMEOUT_LIMIT
        assert Guarded.seen == [0, 1, 2]
        assert _steps(rig) == _timeouts(1, 2, 3)
        # BotErrorEvent 발행 검증
        [error] = rig.of(BotErrorEvent)
        assert (error.bot_id, error.account_id) == (BOT, ACCT)
        assert error.error_message == "연속 타임아웃 한도 초과 (3/3)"

    async def test_normal_execution_resets_counter(self, rig: Rig) -> None:
        """정상 실행 시 카운터 리셋(앞의 연속 실패 2회는 실제 시간 초과로 만든다)."""
        bot = await _run(rig, ["stall", "stall", "ok"], stall=True)
        await until(lambda: Guarded.calls == 4, seconds=5)

        # 이전에 2회 실패 상태에서 정상 실행 후 카운터 리셋
        assert Guarded.seen[:3] == [0, 1, 2]
        assert _steps(rig) == [*_timeouts(1, 2), ("success", "signals=0")]
        assert bot._run.consecutive_failures == 0
        assert rig.sup().state.stage is Stage.RUNNING


# ── US-2: Signal 수 상한 ──────────────────────


class TestSignalLimit:
    """Signal 수 상한 테스트."""

    async def test_excess_signals_discarded(self, rig: Rig) -> None:
        """Signal 수 초과 시 전체 폐기 + signal_overflow 스텝 결과(오류 이벤트 없음)."""
        bot = await _run(rig, ["mass"], max_signals=10)
        await until(lambda: Guarded.calls == 2, seconds=5)

        # signal_overflow 스텝 결과 발행됨 (Signal count exceeded)
        assert _steps(rig) == [("signal_overflow", "Signal count exceeded: 100 > 10")]
        assert rig.of(BotErrorEvent) == []
        # OrderRequestEvent는 발행되지 않음 (전체 폐기)
        assert rig.of(OrderRequestEvent) == []
        assert bot._run.consecutive_failures == 1
        assert rig.sup().state.stage is Stage.RUNNING

    async def test_consecutive_excess_stops_bot(
        self, rig: Rig, caplog: pytest.LogCaptureFixture
    ) -> None:
        """연속 3회 Signal 초과는 1, 2, 3으로 세어지고 3에서 실행이 실패로 끝난다.

        옛 길은 봇을 스스로 정지했다. 새 길은 실행의 실패로 끝나 재시작을 기다린다
        (bot 03 「스텝당 시그널 수 상한」과 「봇 자동 재시작 정책」).
        """
        caplog.set_level(logging.WARNING, logger="ante.bot.bot")
        bot = await _run(rig, ["mass"] * 3, max_signals=10)
        await until(lambda: rig.clock.live(COOLDOWN) == 1, seconds=5)

        message = "Signal count exceeded: 100 > 10"
        assert Guarded.seen == [0, 1, 2]
        assert Guarded.calls == 3
        assert _steps(rig) == [("signal_overflow", message)] * 3
        counted = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("Signal 수 초과:")
        ]
        assert counted == [
            f"Signal 수 초과: {BOT} (100 > 10, 연속 {n}/3)" for n in (1, 2, 3)
        ]
        assert bot._run.consecutive_failures == 3
        assert bot._run.end is RunEnd.SIGNAL_LIMIT
        assert bot.status == BotStatus.ERROR
        assert bot.error_message == message
        assert rig.sup().state.stage is Stage.RESTART_WAIT
        [error] = rig.of(BotErrorEvent)
        assert error.error_message == message
        assert rig.of(OrderRequestEvent) == []

    async def test_within_limit_passes(self, rig: Rig) -> None:
        """Signal 수 상한 이내면 정상 처리."""
        bot = await _run(rig, ["one"], max_signals=50)
        await until(lambda: Guarded.calls == 2, seconds=5)

        # OrderRequestEvent가 발행됨 (1개 Signal)
        assert len(rig.of(OrderRequestEvent)) == 1
        assert _steps(rig) == [("success", "signals=1")]
        assert bot._run.consecutive_failures == 0


# ── BotConfig 필드 테스트 ──────────────────────


class TestBotConfigGuardFields:
    """BotConfig guard 필드 기본값 테스트."""

    def test_default_step_timeout(self) -> None:
        """step_timeout_seconds 기본값 30."""
        config = BotConfig(bot_id="t", strategy_id="s", account_id="acc-test")
        assert config.step_timeout_seconds == 30

    def test_default_max_signals(self) -> None:
        """max_signals_per_step 기본값 50."""
        config = BotConfig(bot_id="t", strategy_id="s", account_id="acc-test")
        assert config.max_signals_per_step == 50

    def test_custom_values(self) -> None:
        """커스텀 값 설정."""
        config = BotConfig(
            bot_id="t",
            strategy_id="s",
            account_id="acc-test",
            step_timeout_seconds=60,
            max_signals_per_step=100,
        )
        assert config.step_timeout_seconds == 60
        assert config.max_signals_per_step == 100
