"""끝까지 오지 않은 목록을 읽는 자리마다 일어나는 일 (#3933).

대사, 잔고의 동기화, IPC의 세 명령과 ``--fix``, 서버 없는 CLI를 국내 어댑터와 가짜
세션으로 태운다. 폴링과 기동은 ``test_unfinished_lists_polls`` 와
``test_unfinished_lists_unchanged`` 에 있다.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from ante.account.service import AccountService
from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.broker.exceptions import APIError
from ante.broker.kis import KISDomesticAdapter
from ante.cli.main import cli
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core import Database
from ante.eventbus import EventBus
from ante.trade.reconciler import PositionReconciler
from tests.unit._readiness_gate_helpers import make_account
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, hands
from tests.unit._unfinished_rig import (
    ACCOUNT,
    HISTORY,
    HOLDINGS,
    LOT,
    NOTICE,
    RECOVERED,
    SHAPES,
    CutExchange,
    bind,
    books,
    cut_hands,
)
from tests.unit.ipc.test_broker_commands import _Harness
from tests.unit.test_broker_reconcile_virtual_account import _set_master

__all__ = ["hands"]

OTHER = "000660"
MISMATCH = "포지션 불일치"


def reconciler(desk: Desk) -> PositionReconciler:
    return PositionReconciler(
        trade_service=desk.trades,
        eventbus=desk.bus,
        order_tracker=desk.tracker,
        account_service=desk.accounts,
    )


def reconciling(desk: Desk, **over: Any) -> ReconcileScheduler:
    assert desk.manager is not None
    return ReconcileScheduler(
        reconciler(desk),
        desk.broker,
        desk.manager,
        desk.bus,
        broker_account_id=ACCOUNT,
        **over,
    )


async def holding(hands: Hands, actual: float = LOT) -> tuple[Desk, CutExchange]:
    """열 주를 산 봇과, 증권사에 ``actual`` 주와 다른 종목이 있는 계좌."""
    exchange = cut_hands(hands)
    desk = await hands.boot()
    bind(desk)
    await desk.hold()
    exchange.positions = {OTHER: 3.0, SYMBOL: actual}
    exchange.hidden = {SYMBOL}
    return desk, exchange


async def _straight(
    tmp_path: Path, hands: Hands, actual: float
) -> tuple[dict[str, Any], list[str]]:
    """처음부터 온전한 보유로 대사한 뒤의 장부와 알림."""
    made = Hands(tmp_path / "straight.db")
    made.clock = hands.clock
    try:
        desk, _ = await holding(made, actual)
        await reconciling(desk).run_once()
        return await books(desk), desk.titles()
    finally:
        for opened in made.opened:
            await opened.shut()


# ── 대사 ──


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("actual", [LOT, 7.0, 0.0])
async def test_a_reconcile_without_the_whole_holdings_corrects_nothing(
    tmp_path: Path, hands: Hands, shape: str, actual: float
) -> None:
    expected, mismatches = await _straight(tmp_path, hands, actual)
    assert MISMATCH in mismatches
    desk, exchange = await holding(hands, actual)
    if not actual:
        del exchange.positions[SYMBOL]
    before = await books(desk)
    exchange.cut = {HOLDINGS: shape}
    scheduler = reconciling(desk)
    for _ in range(3):
        assert await scheduler.run_once() == []
    assert await books(desk) == before
    assert desk.titles() == [NOTICE]

    exchange.cut = {}
    await scheduler.run_once()
    assert await books(desk) == expected
    assert (expected == before) is (actual == LOT)
    assert desk.titles() == [NOTICE, RECOVERED, *mismatches]


# ── 잔고의 동기화 ──


@pytest.mark.parametrize("shape", SHAPES)
async def test_a_sync_without_the_whole_holdings_keeps_what_holdings_gave(
    hands: Hands, shape: str
) -> None:
    desk, exchange = await holding(hands)
    treasury = desk.treasury
    treasury._sync_interval_seconds = 300
    await treasury._do_sync(desk.broker, desk.positions)
    synced = treasury._external_eval_amount, treasury._external_purchase_amount
    assert synced == (3000.0, 3000.0)
    assert treasury.get_synced_price(SYMBOL) == (1000.0, None)

    exchange.cut = {HOLDINGS: shape}
    exchange.positions[OTHER] = 5.0
    for _ in range(3):
        with pytest.raises(APIError):
            await treasury._do_sync(desk.broker, desk.positions)
    assert (
        treasury._external_eval_amount,
        treasury._external_purchase_amount,
    ) == synced
    assert treasury.get_synced_price(SYMBOL) == (1000.0, None)
    assert desk.titles() == [NOTICE]

    exchange.cut = {}
    await treasury._do_sync(desk.broker, desk.positions)
    assert treasury._external_eval_amount == 5000.0
    assert desk.titles() == [NOTICE, RECOVERED]


# ── IPC ──

COMMANDS: dict[str, tuple[str, dict[str, Any], str]] = {
    "positions": ("broker.positions", {}, HOLDINGS),
    "order-history": ("broker.order_history", {}, HISTORY),
    "reconcile": ("broker.reconcile", {"fix": False}, HOLDINGS),
    "reconcile-fix": ("broker.reconcile", {"fix": True}, HOLDINGS),
}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("command", COMMANDS)
async def test_the_ipc_commands_end_in_the_error(
    hands: Hands, command: str, shape: str
) -> None:
    desk, exchange = await holding(hands, 7.0)
    harness = _Harness(
        bots=[{"bot_id": desk.bot.bot_id, "account_id": ACCOUNT}],
        reconciler=reconciler(desk),  # type: ignore[arg-type]
    )
    harness.account.get_broker = AsyncMock(return_value=desk.broker)
    before = await books(desk)
    name, args, listed = COMMANDS[command]
    exchange.cut = {listed: shape}

    answer = await harness.send(name, {"account_id": ACCOUNT, **args})
    assert answer["status"] == "error"
    assert answer["error"]["code"] == "BROKER_API_ERROR"
    assert "연속 조회를 끝까지 받지 못했다" in answer["error"]["message"]
    assert await books(desk) == before
    assert desk.titles() == []

    exchange.cut = {}
    answer = await harness.send(name, {"account_id": ACCOUNT, **args})
    assert answer["status"] == "ok"
    assert (await books(desk) != before) is (command == "reconcile-fix")


# ── 서버 없는 CLI ──


@pytest.mark.parametrize("command", ["positions", "order-history", "reconcile"])
@pytest.mark.parametrize("cut", [True, False])
def test_the_cli_without_a_server_ends_in_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, cut: bool
) -> None:
    exchange = CutExchange()
    if cut:
        exchange.cut = dict.fromkeys((HISTORY, HOLDINGS), "no_keys")

    async def connect(self: Any) -> None:
        self._session = exchange

    async def nothing(self: Any) -> None:
        self._session = None

    async def ready(self: Any) -> None:
        return None

    async def seed() -> None:
        db = Database(str(tmp_path / "db" / "ante.db"))
        await db.connect()
        try:
            service = AccountService(db=db, eventbus=EventBus())
            await service.initialize()
            account = make_account("acc-1", broker_config={"is_paper": False})
            account.credentials = {
                "app_key": "fake",
                "app_secret": "fake",
                "account_no": "1234567801",
            }
            await service.create(account)
        finally:
            await db.close()

    monkeypatch.setattr(KISDomesticAdapter, "connect", connect)
    monkeypatch.setattr(KISDomesticAdapter, "disconnect", nothing)
    monkeypatch.setattr(KISDomesticAdapter, "_ensure_authenticated", ready)
    monkeypatch.setattr(KISDomesticAdapter, "_rate_limit_wait", ready)
    (tmp_path / "db").mkdir()
    asyncio.run(seed())
    down = AsyncMock(side_effect=IPCServerNotRunningError("server down"))
    with (
        patch("ante.cli.main.authenticate_member", side_effect=_set_master),
        patch("ante.cli.commands.ipc_helpers.ipc_send", new=down),
    ):
        result = CliRunner(mix_stderr=False).invoke(
            cli,
            [
                "--config-dir",
                str(tmp_path),
                "--format",
                "json",
                "broker",
                command,
                "--account",
                "acc-1",
            ],
        )
    assert exchange.queries == 1
    answer = json.loads(result.stdout or result.stderr)
    if cut:
        assert result.exit_code == 1
        assert answer["code"] == "BROKER_API_ERROR"
    else:
        assert result.exit_code == 0, (result.stdout, result.stderr)
        assert answer["status"] == "ok"
