"""미국 통장의 시나리오가 CLI의 실제 출력을 읽는다 (#3997). 데몬 없이 돈다.

시나리오의 함수를 그대로 끝까지 부른다. 데몬이 꺼져 있어도 도는 명령은 하네스가 실제
CLI로 돌린다. 데몬이 있어야 하는 명령(``RUNTIME``)은 대역이 받아, 하네스의 DB 위에
제품의 조립(``_us_account.server``)을 띄우고 시나리오의 전략을 실제 봇으로 흘린다.
증권사의 연결만 가짜다.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ante.account.presets import BROKER_PRESETS
from ante.bot.config import BotConfig
from ante.contracts.cli_registry import all_contracts
from ante.core import clock
from ante.eventbus.events import (
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
)
from tests.conftest import ManualClock
from tests.e2e import harness
from tests.e2e import test_us_virtual_account as scenario
from tests.e2e.harness import DaemonHarness
from tests.e2e.strategies.us_orders_once import ORDERS, UsOrdersOnce
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._budget_overlap_rig import within
from tests.unit._us_account import server

RUNTIME = {
    ("bot", "create"),
    ("bot", "start"),
    ("bot", "stop"),
    ("treasury", "allocate"),
}
ENDS = (OrderFilledEvent, OrderRejectedEvent, OrderFailedEvent)
KEY = "ANTE_DB_ENCRYPTION_KEY"


def _options(args: tuple[str, ...]) -> dict[str, str]:
    """``--이름 값``의 짝."""
    return {
        name: value
        for name, value in zip(args, args[1:], strict=False)
        if name.startswith("--")
    }


async def _run_the_bot(
    env: DaemonHarness,
    patch: pytest.MonkeyPatch,
    manual: ManualClock,
    calls: dict[tuple[str, ...], tuple[str, ...]],
) -> list[str]:
    """받아 둔 인자대로 봇을 만들고 할당하고 시작해, 주문 셋의 끝까지 돌린다.

    그동안 증권사로 보낸 요청을 준다. 기다리는 동안 시계를 흘린다. 멈춘 시계에서는
    시세를 묻는 주문이 호출의 창을 지나지 못해 끝나지 않는다.
    """
    created = _options(calls["bot", "create"])
    bot_id, amount = calls["treasury", "allocate"][2:4]
    account_id = _options(calls["treasury", "allocate"])["--account"]
    config = BotConfig(
        bot_id=created["--id"],
        strategy_id=created["--strategy"],
        account_id=created["--account"],
        interval_seconds=int(created["--interval"]),
    )
    async with server(env.db_path, patch) as made:
        manager = made.services.bot_manager
        await manager.create_bot(config, UsOrdersOnce)
        await made.treasury(account_id).allocate(bot_id, float(amount))
        await manager.start_bot(calls["bot", "start"][2])
        await until(
            lambda: sum(len(made.of(end)) for end in ENDS) >= len(ORDERS),
            "주문 셋의 끝",
            each=lambda: manual.advance(0.001),
        )
        await hooks_done(manager)
        await within(manager.stop_bot(bot_id))
        return made.net.sent


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[DaemonHarness, list[str]]]:
    """데몬만 대역인 하네스와, 증권사로 보낸 요청.

    ``cleanup``은 신호를 다루므로 부르지 않는다.
    """
    monkeypatch.delenv(harness.INSTALLED_BIN_ENV, raising=False)
    monkeypatch.delenv(harness.RECORD_DIR_ENV, raising=False)
    made = DaemonHarness.create()
    real_cli = made.cli
    calls: dict[tuple[str, ...], tuple[str, ...]] = {}
    sent: list[str] = []

    def _cli(*args: str, **kwargs: Any) -> Any:
        if args[:2] not in RUNTIME:
            return real_cli(*args, **kwargs)
        calls[args[:2]] = args
        if args[:2] == ("bot", "start"):
            secrets = (made.config_dir / "secrets.env").read_text(encoding="utf-8")
            pairs = dict(
                line.split("=", 1) for line in secrets.splitlines() if "=" in line
            )
            manual = ManualClock(made.now())
            with monkeypatch.context() as patch, clock.use_clock(manual):
                patch.setenv(KEY, pairs[KEY])
                sent.extend(asyncio.run(_run_the_bot(made, patch, manual, calls)))
        return {}

    monkeypatch.setattr(made, "cli", _cli)
    monkeypatch.setattr(made, "start", lambda: 0.0)
    monkeypatch.setattr(made, "stop", lambda: 0)
    monkeypatch.setattr(scenario, "WAIT_SECONDS", 0.0)
    try:
        yield made, sent
    finally:
        shutil.rmtree(made.root)


def test_the_scenario_reads_what_the_cli_prints(
    env: tuple[DaemonHarness, list[str]],
) -> None:
    """기다림의 기한은 0이다. 행은 첫 읽기의 앞에 이미 있다."""
    made, sent = env
    scenario.test_a_us_account_settles_in_dollars_without_asking_outside(made)
    assert made.clock_pids()
    assert sent == []


def test_only_commands_that_need_the_daemon_are_faked() -> None:
    execution = {c.path: c.execution for c in all_contracts()}
    assert {execution[path] for path in RUNTIME} == {"runtime_ipc"}


@pytest.mark.parametrize("summer", [True, False], ids=["summer", "winter"])
def test_noon_in_new_york_is_open_and_already_tomorrow_in_korea(summer: bool) -> None:
    """서머타임의 안과 밖의 하루씩. 날은 올해의 전환에서 셈한다."""
    first = date(datetime.now(UTC).year, 1, 1)
    days = (first + n * scenario.DAY for n in range(365))
    noon = next(
        at for day in days if bool((at := scenario.new_york_noon(day)).dst()) is summer
    )
    preset = BROKER_PRESETS["kis-overseas"]
    local = noon.astimezone(ZoneInfo(preset.timezone))
    assert preset.trading_hours_start <= f"{local:%H:%M}" <= preset.trading_hours_end
    korea = noon.astimezone(ZoneInfo("Asia/Seoul"))
    assert korea.date() == noon.date() + scenario.DAY
