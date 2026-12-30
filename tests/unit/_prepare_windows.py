"""새 주문이 보낼 준비에서 기다리는 사이에 정지가 온 칸 (#3963).

게이트웨이, 추적기, 자금, 봇 관리자가 실제다. 준비와 보내기는 실제 해외 어댑터가 하고
그 목록의 받기, 보유의 조회, 토큰의 발급을 붙든다. 나간 요청은 가짜 연결이 받아 틀의
증권사에 적는다. 해외의 취소는 없어 취소는 국내 어댑터가 낸다. ``connect`` 는 기다리지
않는 준비의 바로 앞(어댑터의 획득)을 붙든 칸이고 국내 어댑터가 보낸다. 고치기 전의
코드의 답은 ``fixtures/prepare_windows_before.json`` 에 있다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC
from pathlib import Path
from typing import Any

from ante.account.models import AccountStatus
from ante.broker.kis import _reset_token_cache
from ante.core import clock
from ante.eventbus.events import AccountSuspendedEvent, OrderFailedEvent
from tests.unit._async_test_utils import hooks_done, until
from tests.unit._ending_rig import BOT
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    SYMBOL,
    Desk,
    Hands,
    an_external_signal,
    signal,
)
from tests.unit._stop_windows import Held
from tests.unit.kis_overseas_adapter_kit import LIVE, ORDER_PATH
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.kis_overseas_wire import Reply

AT = ("running", "stopping:cancel", "stopping:reclaim", "stopped")
"게이트웨이가 주문을 받을 때의 봇."
DURING = (
    "none",
    "still",
    "stop",
    "stop:cancel",
    "stop:reclaim",
    "start",
    "stop_start",
    "suspend",
    "suspend_resume",
    "halt",
    "delete",
    "cut",
)
"""기다리는 사이의 일. 단계가 붙은 정지는 그 단계의 도중에 주문을 놓는다. ``still`` 은
받을 때의 정지가 그 단계에 머문 채 주문을 놓는다."""
WAITS = {"buy": ("listing",), "sell": ("listing", "held", "token")}
"준비가 기다리는 자리."


def cells(*places: str) -> list[str]:
    """칸의 이름 전부. 멈춘 봇의 새 주문은 체결의 후속 주문뿐이다."""
    found = []
    for at in AT:
        for during in DURING:
            if at != "running" and ":" in during:
                continue
            if during == "still" and "stopping" not in at:
                continue
            for entry in ("step", "fill", "external") if at == "running" else ("fill",):
                for side in ("buy", "sell"):
                    for place in places or WAITS[side]:
                        found.append("/".join((at, during, entry, side, place)))
    return found


def before(cell: str) -> str:
    """같은 칸의 기다리지 않는 준비의 이름."""
    return cell.rsplit("/", 1)[0] + "/connect"


def place_overseas(desk: Desk, wallet: Wallet) -> list[Any]:
    """새 주문의 준비와 보내기를 통장의 해외 어댑터에 맡긴다. 나간 바디를 준다."""
    seas, exchange = wallet.adapter, desk.exchange
    bodies: list[Any] = []

    def answer(body: dict[str, str]) -> Reply:
        bodies.append(body)
        selling = body["SLL_TYPE"] == "00"
        told = {
            "PDNO": SYMBOL,
            "ORD_QTY": body["ORD_QTY"],
            "ORD_UNPR": body["OVRS_ORD_UNPR"],
        }
        exchange.sent.append(("TTTC0011U" if selling else "TTTC0012U", told))
        exchange._place(told)
        return Reply.of({"rt_cd": "0", "output": {"ODNO": list(exchange.orders)[-1]}})

    async def prepare_order(symbol: str, side: str) -> bool:
        return bool(await seas.prepare_order("AAPL", side))

    async def place_order(*, symbol: str, **order: Any) -> str:
        return await seas.place_order("AAPL", **order)

    wallet.wire.replies[f"{LIVE}{ORDER_PATH}"] = answer
    desk.broker.prepare_order = prepare_order
    desk.broker.place_order = place_order
    return bodies


async def _hold(desk: Desk, place: str) -> tuple[Held, Any]:
    """준비의 그 자리를 붙든다. 해외의 어댑터가 준비를 맡는다."""
    held = Held()
    gateway: Any = desk.gateway
    if place == "connect":
        gateway._get_broker = held.before(gateway._get_broker)
        return held, None
    listed = place == "listing"
    wallet = Wallet([] if listed else [holding_row("AAPL")], listed=listed)
    seas: Any = wallet.adapter
    if listed:
        seas._listing._fetch = held.before(seas._listing._fetch)
    elif place == "held":
        seas._balance = held.before(seas._balance)
    else:
        _reset_token_cache()
        seas.access_token = ""

        async def issue() -> tuple[str, Any]:
            return "fake-token", clock.now(UTC).replace(year=2099)

        seas._issue_token = held.before(issue)
        seas._rate_limit_wait = seas._ensure_authenticated
    seas.bodies = place_overseas(desk, wallet)
    return held, seas


def _hold_step(desk: Desk, step: str) -> Held:
    held = Held()
    owner: Any = desk.tracker if step == "cancel" else desk.treasury
    name = "get_open_orders" if step == "cancel" else "reclaim_bot_reservations"
    setattr(owner, name, held.before(getattr(owner, name)))
    return held


async def _halt(desk: Desk, released: asyncio.Event) -> None:
    """전체 정지: 모든 계좌의 상태가 먼저 바뀌고 이벤트는 뒤에 온다."""
    desk.account.status = AccountStatus.SUSPENDED
    await released.wait()
    event = AccountSuspendedEvent(account_id=ACCOUNT, reason="t", suspended_by="t")
    await desk.bus.publish(event)
    await desk.swept()


async def _do(desk: Desk, during: str, released: asyncio.Event) -> None:
    manager: Any = desk.manager
    if during.startswith("stop"):
        await manager.stop_bot(BOT)
    if during in ("start", "stop_start"):
        await manager.start_bot(BOT)
    if during.startswith("suspend"):
        await desk.suspend()
    if during == "suspend_resume":
        desk.account.status = AccountStatus.ACTIVE
    if during == "halt":
        await _halt(desk, released)
    if during == "delete":
        await manager.delete_bot(BOT)


async def window(desk: Desk, cell: str) -> str:
    """칸 하나: 「나감」이거나, 나가지 않은 주문의 끝의 오류 코드와 남은 것."""
    at, during, entry, side, place = cell.split("/")
    manager: Any = desk.manager
    if side == "sell":
        await desk.hold()
    sent = len(desk.exchange.orders)
    first: asyncio.Future[Any] | None = None
    asked: asyncio.Future[Any] | None = None
    doing: asyncio.Future[Any] | None = None
    released = asyncio.Event()
    steps: list[Held] = []
    held, seas = await _hold(desk, place)
    try:
        if at == "stopped":
            await desk.stop()
        elif at != "running":
            steps.append(_hold_step(desk, at.split(":")[1]))
            first = asyncio.ensure_future(manager.stop_bot(BOT))
            await until(steps[0].reached.is_set, "정지의 단계")
        desk.forget()
        desk.script.signals = [signal("limit", side, 1.0)]
        done = desk.script.steps
        if entry == "step":
            desk.script.step.set()
        elif entry == "fill":
            asked = asyncio.ensure_future(desk.bot.on_order_filled(desk.a_fill()))
        else:
            told = desk.bot.on_external_signal(an_external_signal())
            asked = asyncio.ensure_future(told)
        await until(held.reached.is_set, f"{place}에 닿음")
        if during != "still":
            for step in steps:
                step.gate.set()
            if first is not None:
                await first
        if ":" in during:
            steps.append(_hold_step(desk, during.split(":")[1]))
        if during == "cut":
            if entry == "external":
                assert asked is not None
                asked.cancel()
            elif entry == "fill":
                desk.bot.cut_hooks(())
            else:
                desk.bot._run.request_cancel()
        doing = asyncio.ensure_future(_do(desk, during, released))
        if ":" in during:
            await until(steps[-1].reached.is_set, "정지의 단계")
        elif during != "halt":
            await asyncio.wait({doing}, timeout=0.05)
        if during in ("none", "start"):
            await until(doing.done, "사이의 일")
        if ":" in during or during == "still":
            held.gate.set()
            ended = desk.seen[OrderFailedEvent]
            await until(lambda: ended or len(desk.exchange.orders) > sent, "주문의 끝")
    finally:
        held.gate.set()
        released.set()
        for step in steps:
            step.gate.set()
    going = [task for task in (asked, first, doing) if task is not None]
    await asyncio.wait_for(asyncio.gather(*going, return_exceptions=True), 30.0)
    if entry == "step" and during in ("none", "start"):
        await until(lambda: desk.script.steps > done, "스텝의 끝")
    await hooks_done(desk.bot)
    if seas is not None and seas._asking is not None:
        await asyncio.wait({seas._asking[1]}, timeout=5.0)
        assert seas._asking[1].exception() is None
    if seas is not None:
        assert len(seas.bodies) == len(desk.exchange.orders) - sent
    if len(desk.exchange.orders) > sent:
        assert desk.codes() == []
        return "나감"
    await until(lambda: len(desk.seen[OrderFailedEvent]) > 0, "실패의 끝")
    rows = await desk.db.fetch_all("SELECT * FROM order_submissions")
    [code] = desk.codes()
    left = [name for name, it in (("예약", desk.reserved()), ("기록", rows)) if it]
    return " ".join(["안 나감", code or "코드 없음", *left])


async def windows(folder: Path, chosen: list[str]) -> dict[str, str]:
    """칸마다 새 DB와 새 서비스에서 돌린다."""
    found = {}
    for number, cell in enumerate(chosen):
        hands = Hands(folder / f"{number}.db")
        with clock.use_clock(hands.clock):
            desk = await hands.boot()
            try:
                found[cell] = await window(desk, cell)
            finally:
                await desk.shut()
    return found


__all__ = ["SYMBOL", "before", "cells", "place_overseas", "window", "windows"]
