"""다시 띄운 뒤 봇을 시작하기 앞에 미룬 종목의 표지가 선다 (#3945 PR 3c-1의 X4).

스펙 trade/03-07 「대사가 미룬 종목의 표지」. 기동의 차례는 ``main.main()`` 의 것이다.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.main as main_module
from ante.ipc.registry import _handle_broker_reconcile
from ante.ipc.requests import BrokerReconcileRequest
from ante.main import Services
from ante.trade.order_tracker import FillDoubt
from tests.unit._restart_rig import (
    CELLS,
    DOUBTED,
    FAILED,
    HELD,
    HOLD,
    NAMELESS,
    ODD,
    PLAIN,
    SETTLED,
    SYMBOL,
    UNANSWERED,
    UNREAD,
    UNSEEN,
    UP,
    WHYS,
    Restart,
    Shop,
    book,
    bot_of,
    down,
    judged,
    leave,
    make_bot,
    poll,
    put,
    restart,
    settle,
    walked,
)

BEFORE: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "restart_rests_before.json").read_text(
        encoding="utf-8"
    )
)
REASONS = {
    UNANSWERED: FillDoubt.UNANSWERED,
    NAMELESS: FillDoubt.NAMELESS,
    HOLD: FillDoubt.HELD,
    UNSEEN: FillDoubt.UNSEEN,
    FAILED: FillDoubt.UNSEEN,
    UNREAD: FillDoubt.UNREAD,
}
PENDING = "fills_unsettled: reconcile_pending"


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Restart]:
    with restart(tmp_path, monkeypatch) as made:
        yield made


def after(cell: str) -> dict[str, Any]:
    """고치기 전의 칸에 바뀌는 것만 얹은 기대.

    까닭이 있는 계좌는 보유를 한 번 묻는다. 거기에 차이가 있으면 까닭이 끝난 뒤에도
    봇이 도는 대사까지 매수가 막히고, 까닭의 사유의 이벤트가 하나 난다. 매도와 까닭이
    없는 계좌와 장부와 ERROR 로그는 그대로다.
    """
    why, outside, _ = cell.split(" / ")
    made: dict[str, Any] = json.loads(json.dumps(BEFORE[cell]))
    if why not in WHYS:
        return made
    changed = made[DOUBTED]
    changed["asked"] = 1
    if outside != "외부 없음":
        for when in (UP, SETTLED):
            changed[when][0] = changed[when][0].replace("oo", "MM", 1)
        changed["said"].append(REASONS[why].value)
    return made


def test_the_table_has_every_cell() -> None:
    assert list(BEFORE) == CELLS
    assert len(CELLS) == 4 * (len(WHYS) + 1)


@pytest.mark.parametrize("cell", CELLS)
async def test_only_the_buys_of_a_doubted_symbol_differ_from_before(
    server: Restart, cell: str
) -> None:
    assert await walked(server, cell) == after(cell)


@pytest.mark.parametrize("why", WHYS)
async def test_the_mark_stands_before_any_command_is_heard(
    server: Restart, why: str
) -> None:
    """복원의 뒤이고 텔레그램과 IPC의 앞이다. 봇은 아무것도 시작하지 않았다."""
    await down(server, why, 13.0)

    async def body(s: Services) -> None:
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        assert (await judged(s, DOUBTED)).startswith(("fills_un", "account_not_ready"))
        assert [await book(s, a) for a in server.shops] == [HELD, HELD]

    await server.up(body)
    mark = (DOUBTED, bot_of(DOUBTED), SYMBOL, REASONS[why].value)
    assert (server.at["before"]["marks"], server.at["before"]["bots"]) == (set(), [])
    for heard in ("_init_telegram_receiver", "_init_ipc"):
        assert server.at[heard]["marks"] == {mark}
        assert server.at[heard]["asked"] == {DOUBTED: 1, PLAIN: 0}
        assert {status for _, status in server.at[heard]["bots"]} == {"stopped"}


@pytest.mark.parametrize("holdings", ["down", "hung", *ODD])
async def test_a_boot_that_cannot_read_the_holdings_goes_on_without_the_mark(
    server: Restart, monkeypatch: pytest.MonkeyPatch, holdings: str
) -> None:
    """받아들이는 대가: 보유를 읽지 못하거나 답이 없어도 기동은 제한 시간 안에 이어지고,
    다음 대사까지 판정대로다."""
    await down(server, UNANSWERED, 13.0)
    monkeypatch.setattr(main_module, "RESTART_RECONCILE_SECONDS", 0.05)
    server.shops[DOUBTED].holdings = holdings

    async def body(s: Services) -> None:
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        server.shops[DOUBTED].holdings = ""
        await settle(s, server.shops[DOUBTED], DOUBTED)
        assert await judged(s, DOUBTED, "buy", 12_000.0) == ""
        await s.reconcile_schedulers[DOUBTED].run_once()
        assert "exceed" in await judged(s, DOUBTED, "buy", 12_000.0)

    await server.up(body)
    assert server.at["_init_ipc"]["marks"] == set()
    assert server.at["_init_ipc"]["asked"] == {DOUBTED: 1, PLAIN: 0}


async def test_a_restart_after_the_reason_ended_forgets_the_mark(
    server: Restart,
) -> None:
    """받아들이는 대가: 까닭이 끝나고 대사가 다시 판정하기 앞에 다시 띄우면 표지가 없다.
    봇이 도는 첫 대사까지 판정대로다. 까닭이 없던 계좌와 가를 수 없다."""
    server.shops[DOUBTED] = shop = Shop()

    async def rested(s: Services) -> None:
        await make_bot(server, s, DOUBTED)
        await put(s, DOUBTED)
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        await leave(s, shop, DOUBTED, UNANSWERED)
        shop.held = {SYMBOL: 13.0}
        await s.reconcile_schedulers[DOUBTED].run_once()
        await settle(s, shop, DOUBTED)
        assert await judged(s, DOUBTED) == PENDING

    await server.up(rested)

    async def body(s: Services) -> None:
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        assert await judged(s, DOUBTED, "buy", 12_000.0) == ""
        await s.reconcile_schedulers[DOUBTED].run_once()
        assert "exceed" in await judged(s, DOUBTED, "buy", 12_000.0)

    await server.up(body)
    assert server.at["_init_ipc"]["marks"] == set()
    assert server.at["_init_ipc"]["asked"] == {DOUBTED: 0}


async def _unread_at_the_end(server: Restart) -> None:
    """마지막 이력의 까닭이 선 채, 표지가 선 채 꺼진다. 사람이 산 것이 장부에 없다."""
    server.shops[DOUBTED] = shop = Shop()

    async def body(s: Services) -> None:
        await make_bot(server, s, DOUBTED)
        await put(s, DOUBTED)
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        await leave(s, shop, DOUBTED, UNREAD)
        shop.held, shop.history = {SYMBOL: 13.0}, "down"
        with pytest.raises(ConnectionError):
            await poll(s, DOUBTED)
        await s.reconcile_schedulers[DOUBTED].run_once()
        assert await judged(s, DOUBTED) == PENDING

    await server.up(body)


def _without_the_round(monkeypatch: pytest.MonkeyPatch) -> None:
    """복원 뒤의 대사가 없던 때의 기동."""

    async def nothing(_: Services) -> None:
        return None

    monkeypatch.setattr(main_module, "_rest_restored", nothing, raising=False)


async def _passes_until_the_first_round(s: Services) -> None:
    await s.bot_manager.start_bot(bot_of(DOUBTED))
    assert await judged(s, DOUBTED, "buy", 12_000.0) == ""
    await s.reconcile_schedulers[DOUBTED].run_once()
    assert "exceed" in await judged(s, DOUBTED, "buy", 12_000.0)


@pytest.mark.parametrize("before", [False, True])
async def test_a_reason_the_boot_itself_ends_leaves_no_mark(
    server: Restart, monkeypatch: pytest.MonkeyPatch, before: bool
) -> None:
    """받아들이는 대가: 까닭이 선 채 꺼졌어도 기동의 첫 폴이 이력을 다 읽어 까닭을
    끝내면 표지가 없다. 복원 뒤의 대사가 없던 때(``before``)와 같다."""
    await _unread_at_the_end(server)
    server.shops[DOUBTED].history = ""
    if before:
        _without_the_round(monkeypatch)
    await server.up(_passes_until_the_first_round)
    assert server.at["_init_ipc"]["marks"] == set()
    assert server.at["_init_ipc"]["asked"] == {DOUBTED: 0}


@pytest.mark.parametrize("before", [False, True])
async def test_a_reason_ended_while_the_boot_round_asks_leaves_no_mark(
    server: Restart, monkeypatch: pytest.MonkeyPatch, before: bool
) -> None:
    """받아들이는 대가: 기동의 대사가 보유를 묻는 사이에 폴이 까닭을 끝내도 표지가
    없다. 그 폴이 돈 뒤의 판정은 복원 뒤의 대사가 없던 때와 같다."""
    await _unread_at_the_end(server)
    shop = server.shops[DOUBTED]
    shop.history = ""

    async def stands(s: Services) -> None:
        shop.history = "down"
        with pytest.raises(ConnectionError):
            await poll(s, DOUBTED)

        async def reads() -> None:
            shop.history = ""
            await poll(s, DOUBTED)

        shop.during = None if before else reads

    server.before_restore = stands
    if before:
        _without_the_round(monkeypatch)

    async def body(s: Services) -> None:
        if before:
            shop.history = ""
            await poll(s, DOUBTED)
        await _passes_until_the_first_round(s)

    await server.up(body)
    assert server.at["_init_ipc"]["marks"] == set()
    assert server.at["_init_ipc"]["asked"] == {DOUBTED: 0 if before else 1}


@pytest.mark.parametrize("why", ["", UNREAD])
async def test_a_manual_fix_before_the_start_closes_what_the_restart_forgot(
    server: Restart, why: str
) -> None:
    """표지가 없는 재기동의 뒤에도, 봇을 시작하기 앞의 ``--fix`` 가 멈춘 봇의 장부를
    맞춘다. 까닭이 아직 서 있으면 맞추지 못하고 표지가 매수를 막는다."""
    await _unread_at_the_end(server)
    shop = server.shops[DOUBTED]
    shop.history = ""

    async def stands(s: Services) -> None:
        shop.history = "down"
        with pytest.raises(ConnectionError):
            await poll(s, DOUBTED)

    server.before_restore = stands if why else None

    async def body(s: Services) -> None:
        services: Any = SimpleNamespace(
            account=s.account_service,
            reconciler=main_module._build_reconciler(s),
            bot_manager=s.bot_manager,
            audit_logger=s.audit_logger,
        )
        request = BrokerReconcileRequest(account_id=DOUBTED, fix=True)
        answer = await _handle_broker_reconcile(services, request, "ops")
        await s.bot_manager.start_bot(bot_of(DOUBTED))
        reason = await judged(s, DOUBTED, "buy", 12_000.0)
        if why:
            assert ([u["symbol"] for u in answer["unfixed"]], reason) == (
                [SYMBOL],
                PENDING,
            )
            return
        assert (answer["corrections"], await book(s, DOUBTED)) == (1, 13.0)
        assert "exceed" in reason

    await server.up(body)


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("before", [False, True])
async def test_a_bot_added_beside_the_mark_waits_for_a_round(
    server: Restart, monkeypatch: pytest.MonkeyPatch, before: bool, gone: bool
) -> None:
    """멈춘 봇이나 지운 봇의 표지가 선 계좌에 봇을 더하면, 계좌의 합을 읽는 규칙의
    매수만 다음 대사까지 막힌다. 복원 뒤의 대사가 없던 때는 막지 않았다."""
    await down(server, UNANSWERED, 13.0)
    if before:
        _without_the_round(monkeypatch)

    async def body(s: Services) -> None:
        if gone:
            await s.bot_manager.delete_bot(bot_of(DOUBTED))
        await make_bot(server, s, DOUBTED, 2)
        await s.bot_manager.start_bot(bot_of(DOUBTED, 2))
        await settle(s, server.shops[DOUBTED], DOUBTED)
        held = "" if before else PENDING
        assert await judged(s, DOUBTED, nth=2, whole=True) == held
        assert await judged(s, DOUBTED, nth=2) == ""
        assert await judged(s, DOUBTED, "sell", nth=2, whole=True) == ""
        await s.reconcile_schedulers[DOUBTED].run_once()
        assert await judged(s, DOUBTED, nth=2, whole=True) == ""

    await server.up(body)


@pytest.mark.parametrize("holdings", ["down", "hung", *ODD])
async def test_an_account_that_fails_does_not_cost_the_next_its_mark(
    server: Restart, monkeypatch: pytest.MonkeyPatch, holdings: str
) -> None:
    """앞의 계좌의 대사가 실패하거나 제한 시간을 넘겨도 뒤의 계좌의 표지는 선다."""
    server.shops.update({DOUBTED: Shop(), PLAIN: Shop()})

    async def first(s: Services) -> None:
        for account_id, shop in server.shops.items():
            await make_bot(server, s, account_id)
            await put(s, account_id)
            await leave(s, shop, account_id, UNSEEN)

    await server.up(first)
    monkeypatch.setattr(main_module, "RESTART_RECONCILE_SECONDS", 0.05)
    for shop in server.shops.values():
        shop.held, shop.history = {SYMBOL: 13.0}, "cut"
    server.shops[DOUBTED].holdings = holdings

    async def body(s: Services) -> None:
        assert list(s.reconcile_schedulers) == [DOUBTED, PLAIN]

    await server.up(body)
    assert server.at["_init_ipc"]["asked"] == {DOUBTED: 1, PLAIN: 1}
    assert {mark[0] for mark in server.at["_init_ipc"]["marks"]} == {PLAIN}


async def test_a_cut_holding_list_still_rests_what_it_names(server: Restart) -> None:
    """끊긴 보유의 받은 행으로도 선다. 줄이는 보정의 예외의 사유도 같다."""
    await down(server, UNSEEN, 13.0)
    server.shops[DOUBTED].holdings = "cut"

    async def body(s: Services) -> None:
        return None

    await server.up(body)
    [mark] = server.at["_init_ipc"]["marks"]
    assert mark[3] == FillDoubt.UNSEEN.value


async def test_a_disabled_reconcile_does_not_run_at_the_boot(server: Restart) -> None:
    await down(server, UNANSWERED, 13.0)
    settings = server.config_dir / "system.toml"
    settings.write_text("[reconcile]\nenabled = false\n", encoding="utf-8")

    async def body(s: Services) -> None:
        assert s.reconcile_schedulers == {}

    await server.up(body)
    assert server.at["_init_ipc"]["marks"] == set()
    assert server.at["_init_ipc"]["asked"] == {DOUBTED: 0, PLAIN: 0}


async def test_an_account_with_two_bots_gets_no_mark_and_no_change(
    server: Restart,
) -> None:
    """봇이 둘인 계좌는 알리기만 한다. 장부와 표지는 그대로다."""
    server.shops[DOUBTED] = Shop()

    async def first(s: Services) -> None:
        await make_bot(server, s, DOUBTED)
        await make_bot(server, s, DOUBTED, 2)
        await put(s, DOUBTED)
        s.order_tracker.saw_nameless(DOUBTED, "20261229", frozenset({SYMBOL}))

    await server.up(first)
    server.shops[DOUBTED].held = {SYMBOL: 13.0}
    server.shops[DOUBTED].history = "nameless"

    async def body(s: Services) -> None:
        assert await book(s, DOUBTED) == HELD
        assert await judged(s, DOUBTED) != PENDING

    await server.up(body)
    assert server.at["_init_ipc"]["marks"] == set()
