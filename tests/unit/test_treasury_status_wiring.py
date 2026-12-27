"""서버의 조립을 지난 자금 관리자가 모두 삭제 중인 봇의 예산 갱신을 거부한다 (#3748).

``ante.main`` 의 실제 조립 함수(``_init_core``, ``_init_services``, ``_init_account``,
``_init_trading``)를 차례로 부른다. 서버는 띄우지 않는다. 봇의 삭제와 겹친 늦은 편집의
예산은 자금 관리자의 거부만이 막으므로, 조립에서 상태 확인 콜백을 잇는 호출이 빠지면
여기서 드러난다.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

import ante.core.log as core_log_mod
import ante.main as main_module
from ante.account.models import Account, TradingMode
from ante.account.service import AccountService
from ante.bot import BotConfig
from ante.config import Config
from ante.core import Database
from ante.strategy import StrategyContext
from ante.treasury.exceptions import BotNotStoppedError
from tests.unit._async_test_utils import until
from tests.unit.test_bot_manager_supervised import (
    FakeDataProvider,
    FakeOrderView,
    FakePortfolioView,
    Idle,
)

ACCOUNTS = ("acc-first", "acc-second")
BALANCE = 1_000_000.0
BUDGET = 300_000.0


class HeldDelete:
    """삭제의 저장(``bots`` 의 상태의 UPDATE)을 ``gate`` 까지 붙든다."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.gate = asyncio.Event()
        self.held: list[str] = []
        self.original = db.execute
        db.execute = self._execute  # type: ignore[method-assign]

    async def _execute(self, sql: str, params: Any = ()) -> None:
        if sql.lstrip().startswith("UPDATE bots SET status"):
            self.held.append(params[-1])
            await self.gate.wait()
        await self.original(sql, params)

    def release(self) -> None:
        self.gate.set()
        self.db.__dict__.pop("execute", None)


async def _seed_accounts(s: main_module.Services) -> None:
    """서버가 뜨기 전에 만든 계좌 둘(계좌의 생성은 서버를 멈추고 한다)."""
    assert s.db is not None and s.eventbus is not None
    cold = AccountService(db=s.db, eventbus=s.eventbus)
    await cold.initialize()
    for account_id in ACCOUNTS:
        await cold.create(
            Account(
                account_id=account_id,
                name=account_id,
                exchange="KRX",
                currency="KRW",
                trading_mode=TradingMode.VIRTUAL,
                broker_type="test",
                credentials={"app_key": "test", "app_secret": "test"},
            )
        )


@pytest.fixture
async def services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[main_module.Services]:
    """계좌 둘로 조립한 서버의 구성요소(서버의 태스크와 소켓은 없다)."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "system.toml").write_text(
        "[audit]\nretention_days = 0\n\n[db]\nevent_log_retention_days = 0\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(cfg))
    monkeypatch.setattr(core_log_mod, "setup_logging", lambda config: None)
    s = main_module.Services(config=Config.load(config_dir=cfg))
    try:
        await main_module._init_core(s)
        await main_module._init_services(s)
        await _seed_accounts(s)
        await main_module._init_account(s)
        await main_module._init_trading(s)
        yield s
    finally:
        try:
            if s.bot_manager is not None:
                await asyncio.wait_for(s.bot_manager.stop_all(), 15.0)
        finally:
            if s.db is not None:
                await asyncio.wait_for(s.db.close(), 5.0)


async def _create(s: main_module.Services, bot_id: str, account_id: str) -> None:
    ctx = StrategyContext(
        bot_id=bot_id,
        data_provider=FakeDataProvider(),
        portfolio=FakePortfolioView(),
        order_view=FakeOrderView(),
    )
    config = BotConfig(bot_id=bot_id, strategy_id=f"s-{bot_id}", account_id=account_id)
    await s.bot_manager.create_bot(config, Idle, ctx)


async def test_every_assembled_treasury_refuses_the_budget_of_a_deleting_bot(
    services: main_module.Services,
) -> None:
    s = services
    assert s.db is not None
    treasuries = s.treasury_manager.list_all()
    assert sorted(t.account_id for t in treasuries) == sorted(ACCOUNTS)
    bots = {t.account_id: f"bot-{n}" for n, t in enumerate(treasuries)}
    for treasury in treasuries:
        await treasury.set_account_balance(BALANCE)
        await _create(s, bots[treasury.account_id], treasury.account_id)
    held = HeldDelete(s.db)
    deleting = [
        asyncio.ensure_future(s.bot_manager.delete_bot(bot_id))
        for bot_id in bots.values()
    ]
    try:
        await until(lambda: sorted(held.held) == sorted(bots.values()), seconds=10.0)
        accepted = []
        for treasury in treasuries:
            bot_id = bots[treasury.account_id]
            assert s.bot_manager.is_bot_deleting(bot_id)
            try:
                await asyncio.wait_for(treasury.update_budget(bot_id, BUDGET), 5.0)
            except BotNotStoppedError:
                continue
            accepted.append(treasury.account_id)
        assert accepted == []
    finally:
        held.release()
        await asyncio.wait_for(asyncio.gather(*deleting, return_exceptions=True), 10.0)
    for treasury in treasuries:
        assert s.bot_manager.get_bot(bots[treasury.account_id]) is None
        assert treasury.get_budget(bots[treasury.account_id]) is None
        assert treasury.unallocated == pytest.approx(BALANCE)
