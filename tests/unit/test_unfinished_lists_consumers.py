"""끝까지 오지 않은 목록을 읽는 자리마다 일어나는 일 (#3933).

대사, 잔고의 동기화, IPC의 세 명령과 ``--fix``, 서버 없는 CLI를 국내 어댑터와 가짜
세션으로 태운다. 폴링과 기동은 ``test_unfinished_lists_polls`` 와
``test_unfinished_lists_unchanged`` 에 있다.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from ante.account.service import AccountService
from ante.bot.reconcile_scheduler import ReconcileScheduler
from ante.broker.exceptions import APIError, IncompleteListError
from ante.broker.kis import KISDomesticAdapter
from ante.cli.main import cli
from ante.contracts.ipc_client_errors import IPCServerNotRunningError
from ante.core import Database, clock
from ante.core.price import SYNCED_PRICE_MISSING
from ante.eventbus import EventBus
from ante.eventbus.events import BalanceSyncedEvent
from ante.trade.reconciler import PositionReconciler
from tests.unit._async_test_utils import until
from tests.unit._readiness_gate_helpers import make_account
from tests.unit._stop_limit_rig import SYMBOL, Desk, Hands, hands
from tests.unit._unfinished_rig import (
    ACCOUNT,
    CUTS,
    HISTORY,
    HOLDINGS,
    KEY_NOT_TEXT,
    LAST_PAGE,
    LOT,
    NEXT_KEY_NOT_TEXT,
    NO_KEYS,
    NOTICE,
    RECOVERED,
    UNSAID,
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


@pytest.mark.parametrize("shape", CUTS)
@pytest.mark.parametrize("actual", [LOT, 7.0, 0.0])
async def test_a_reconcile_without_the_whole_holdings_corrects_nothing(
    tmp_path: Path, hands: Hands, shape: str, actual: float
) -> None:
    """봇의 종목은 받지 못했고, 받은 쪽에는 미귀속 보유가 있다."""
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
    received = [] if shape == KEY_NOT_TEXT else [MISMATCH]
    unfinished = [*received * 2, NOTICE, *received]
    assert desk.titles() == unfinished

    exchange.cut = {}
    await scheduler.run_once()
    assert await books(desk) == expected
    assert (expected == before) is (actual == LOT)
    assert desk.titles() == [*unfinished, RECOVERED, *mismatches]


# ── 잔고의 동기화 ──


def _valuation(desk: Desk) -> dict[str, Any]:
    """규칙이 읽는 평가의 입력: 종목의 시세, 다룬 종목, 외부 보유, 합계."""
    treasury = desk.treasury
    coverage = treasury.get_last_sync_coverage()
    return {
        "prices": {s: treasury.get_synced_price(s) for s in (SYMBOL, OTHER)},
        "covered": None if coverage is None else coverage[1],
        "outside": (treasury._external_eval_amount, treasury._external_purchase_amount),
        "total": treasury._eval_amount,
    }


async def _synced(hands: Hands, shape: str) -> tuple[Desk, CutExchange, Any]:
    """온전한 동기화 뒤에 외부 보유가 줄고 시세가 내린 계좌."""
    desk, exchange = await holding(hands)
    desk.treasury._sync_interval_seconds = 300
    await desk.treasury._do_sync(desk.broker, desk.positions)
    first = _valuation(desk), desk.treasury.last_synced_at
    hands.clock.advance(300)
    exchange.positions[OTHER] = 1.0
    exchange.prices = {OTHER: 500.0, SYMBOL: 800.0}
    exchange.cut = {HOLDINGS: shape} if shape else {}
    return desk, exchange, first


@pytest.mark.parametrize("shape", [NO_KEYS, LAST_PAGE, *UNSAID, NEXT_KEY_NOT_TEXT])
async def test_the_received_rows_value_the_account_and_end_nothing(
    tmp_path: Path, hands: Hands, shape: str
) -> None:
    """평가의 입력은 받은 행이 보유의 전부인 것과 같고, 장부는 그대로다."""
    twin = Hands(tmp_path / "twin.db")
    twin.clock = hands.clock
    try:
        desk, exchange, _ = await _synced(twin, "")
        whole = exchange._rows
        exchange._rows = lambda name: [  # type: ignore[method-assign]
            row for row in whole(name) if row.get("pdno") != SYMBOL
        ]
        await desk.treasury._do_sync(desk.broker, desk.positions)
        expected = _valuation(desk)
    finally:
        for opened in twin.opened:
            await opened.shut()

    desk, exchange, (_, synced_at) = await _synced(hands, shape)
    heard: list[Any] = []
    desk.bus.subscribe(BalanceSyncedEvent, heard.append)
    before = await books(desk)
    for _ in range(3):
        with pytest.raises(APIError):
            await desk.treasury._do_sync(desk.broker, desk.positions)
        await desk.treasury._release_expired_reservations()
    assert _valuation(desk) == expected
    coverage = desk.treasury.get_last_sync_coverage()
    assert coverage is not None
    assert coverage[0] == clock.now(UTC)
    assert expected["prices"] == {
        SYMBOL: (None, SYNCED_PRICE_MISSING),
        OTHER: (500.0, None),
    }
    assert expected["outside"] == (500.0, 1000.0)
    assert await books(desk) == before
    assert desk.treasury.last_synced_at == synced_at
    assert heard == []
    assert desk.titles() == [NOTICE]

    exchange.cut = {}
    await desk.treasury._do_sync(desk.broker, desk.positions)
    assert desk.treasury.get_synced_price(SYMBOL) == (800.0, None)
    assert len(heard) == 1
    assert desk.titles() == [NOTICE, RECOVERED]


async def test_the_valuation_of_the_received_rows_survives_a_restart(
    hands: Hands,
) -> None:
    """서버를 다시 띄우면 DB에서 고친 외부 평가액과 매입 금액과 합계를 읽는다."""
    desk, _, (first, _) = await _synced(hands, NO_KEYS)
    with pytest.raises(APIError):
        await desk.treasury._do_sync(desk.broker, desk.positions)
    valued = _valuation(desk)
    assert valued["outside"] == (500.0, 1000.0) != first["outside"]

    again = _valuation(await hands.reboot())
    assert (again["outside"], again["total"]) == (valued["outside"], valued["total"])


@pytest.mark.parametrize(
    ("shape", "said"),
    [
        (NO_KEYS, "받은 보유로 평가만 고침"),
        (KEY_NOT_TEXT, "이전 값 유지"),
        ("request", "이전 값 유지"),
    ],
)
async def test_the_log_of_a_failed_sync_says_what_it_did(
    hands: Hands, caplog: pytest.LogCaptureFixture, shape: str, said: str
) -> None:
    desk, exchange, _ = await _synced(hands, "" if shape == "request" else shape)
    if shape == "request":
        exchange.failures = [APIError("가짜 거부")]
    loop = asyncio.create_task(
        desk.treasury._sync_loop(desk.broker, desk.positions, 3600)
    )
    try:
        await until(lambda: "잔고 동기화 실패 -- " in caplog.text, "실패의 로그")
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    assert f"잔고 동기화 실패 -- {said} (account={ACCOUNT})" in caplog.text


async def test_a_response_with_a_broken_key_values_nothing(hands: Hands) -> None:
    """다음 쪽이 있다는데 키가 깨진 응답은 전처럼 실패한 동기화다. 합계만 새 값이다."""
    desk, _, (first, synced_at) = await _synced(hands, KEY_NOT_TEXT)
    with pytest.raises(APIError):
        await desk.treasury._do_sync(desk.broker, desk.positions)
    assert _valuation(desk) == {**first, "total": LOT * 800.0 + 500.0}
    assert desk.treasury.last_synced_at == synced_at


async def test_a_broken_key_on_an_unmarked_page_still_values_the_received_rows(
    hands: Hands,
) -> None:
    """끝을 밝히지 않은 응답은 뒤의 키가 문자열이 아니어도 평가를 고친다."""
    desk, _, (first, synced_at) = await _synced(hands, NEXT_KEY_NOT_TEXT)
    with pytest.raises(IncompleteListError) as caught:
        await desk.treasury._do_sync(desk.broker, desk.positions)
    assert "tr_cont=없음, 앞의 키 없음, 뒤의 키 문자열 아님" in str(caught.value)
    assert caught.value.cursor_broken is False
    valued = _valuation(desk)
    assert valued["prices"][OTHER] == (500.0, None) != first["prices"][OTHER]
    assert valued["outside"] == (500.0, 1000.0) != first["outside"]
    assert desk.treasury.last_synced_at == synced_at


# ── IPC ──

COMMANDS: dict[str, tuple[str, dict[str, Any], str]] = {
    "positions": ("broker.positions", {}, HOLDINGS),
    "order-history": ("broker.order_history", {}, HISTORY),
    "reconcile": ("broker.reconcile", {"fix": False}, HOLDINGS),
    "reconcile-fix": ("broker.reconcile", {"fix": True}, HOLDINGS),
}


@pytest.mark.parametrize("shape", CUTS)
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
