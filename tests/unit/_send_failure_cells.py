"""새 주문의 끝을 실패의 갈래마다 글로 적는다 (#3945).

토큰의 확인과 요청의 창까지 실제 어댑터이고 증권사의 HTTP만 가짜다. 같은 칸을 고치기
전의 코드에서도 돌린다. 고치기 전의 글은 ``fixtures/send_failure_before.json`` 에 있다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, timedelta
from typing import Any

import aiohttp

from ante.bot.signal_channel import SignalChannel
from ante.broker.kis import _reset_token_cache
from ante.broker.models import StopLimitTerms
from ante.core import clock
from ante.core.request_line import RequestLine
from tests.unit._async_test_utils import until
from tests.unit._ending_rig import KINDS, NEW, SIDES, SITUATIONS, Ends
from tests.unit._kis_wire import refused
from tests.unit._stop_limit_rig import LIMIT, STOP, SYMBOL
from tests.unit.test_kis_order_outcome_unknown import _Ctx, _Resp, _status

type Answer = Callable[[], Any]

ISSUED = _status(200, '{"access_token": "fake-token"}')
SPOTS = ("outside", "window")
"토큰을 확인하는 두 자리: 요청의 재시도의 바깥과 요청의 창."


class _Turn(RequestLine):
    """요청의 줄. 들어올 때마다 ``enter`` 를 부른다."""

    def __init__(self) -> None:
        super().__init__()
        self.enter: Callable[[], None] = lambda: None
        self.parked = False
        self.reached = asyncio.Event()

    async def take(self, *given: Any) -> None:
        self.enter()
        if self.parked:
            self.reached.set()
            await asyncio.Event().wait()
        await super().take(*given)


class Line:
    """어댑터의 세션. 토큰의 요청은 여기서 답하고 나머지는 가짜 증권사에 넘긴다."""

    def __init__(self, exchange: Any) -> None:
        self.exchange = exchange
        self.token: Answer = ISSUED
        self.tokens = 0
        self.closed = False
        self.unreachable = False
        self.hang = False
        self.reached = asyncio.Event()

    def post(self, url: str, **given: Any) -> Any:
        if self.closed:
            raise RuntimeError("Session is closed")
        if url.endswith("/oauth2/tokenP"):
            self.tokens += 1
            return self if self.hang else _Ctx(self.token())
        if self.unreachable:
            return _Ctx(aiohttp.ClientOSError(61, "Connection refused"))
        return self.exchange.post(url, **given)

    def get(self, url: str, **given: Any) -> Any:
        return self.exchange.get(url, **given)

    async def __aenter__(self) -> None:
        self.reached.set()
        await asyncio.Event().wait()

    async def __aexit__(self, *_: object) -> None:
        return None


def _unreadable(error: Exception) -> Answer:
    """답이 왔으나 본문을 읽다가 그 예외가 난다."""

    def fail() -> Exception:
        return error

    return lambda: _Resp(200, "", fail)


class Wired:
    """실제의 토큰의 확인과 요청의 창을 되살린 자리. 칸마다 처음으로 돌린다."""

    def __init__(self, made: Ends) -> None:
        self.made, self.broker = made, made.desk.broker
        for name in ("_ensure_authenticated", "_rate_limit_wait"):
            self.broker.__dict__.pop(name)
        self.broker._rate_limit_per_window = 1000
        self.told: list[dict[str, Any]] = []
        bot, context = made.desk.bot, made.desk.bot._ctx
        channel = SignalChannel(bot, made.desk.bus, context, sink=self.told.append)
        channel._subscribe_events()
        self.fresh()

    def fresh(self) -> None:
        _reset_token_cache()
        self.told.clear()
        self.line = self.broker._session = Line(self.made.desk.exchange)
        self.turn = self.broker._request_line = _Turn()
        self.broker._request_times.clear()
        self.broker.access_token = "fake-old"
        self.broker.token_expires_at = clock.now(UTC) + timedelta(hours=12)

    def expire(self) -> None:
        self.broker.token_expires_at = clock.now(UTC)

    def close(self) -> None:
        self.line.closed = True

    def drop(self) -> None:
        self.broker._session = None

    def answering(self, answer: Answer) -> Callable[[], None]:
        def set_token() -> None:
            self.line.token = answer

        return set_token

    @property
    def broken(self) -> dict[str, Callable[[], None]]:
        """토큰의 확인이 실패하는 갈래."""
        on = self.answering
        return {
            "timeout": on(TimeoutError),
            "connect": on(lambda: aiohttp.ClientOSError(61, "Connection refused")),
            "reset": on(lambda: ConnectionResetError("reset")),
            "disconnected": on(aiohttp.ServerDisconnectedError),
            "payload": on(_unreadable(aiohttp.ClientPayloadError("cut"))),
            "closed": self.close,
            "gone": self.drop,
        }

    @property
    def answered(self) -> dict[str, Callable[[], None]]:
        """토큰의 확인이 전부터 ``BrokerError`` 로 끝나는 갈래."""
        on = self.answering
        return {
            "limited": on(_status(403, '{"error_code": "EGW00133"}')),
            "denied": on(_status(403, '{"error_code": "EGW00002"}')),
            "html": on(_status(200, "<html>")),
        }

    def at(self, spot: str, fail: Callable[[], None]) -> None:
        """그 자리에서 토큰이 낡아 다시 받게 하고 ``fail`` 을 건다."""

        def stale() -> None:
            self.expire()
            fail()

        if spot == "outside":
            stale()
        else:
            self.turn.enter = stale

    def again(self, fail: Callable[[], None], first: Answer) -> None:
        """첫 요청은 분명한 한도의 거부를 받고, 다시 보내기 전에 실패한다."""

        def answer() -> Any:
            self.expire()
            fail()
            return first()

        self.made.desk.exchange.refusals.append(answer)

    def unbuildable(self) -> None:
        def fail(*_: Any) -> Any:
            raise ValueError("본문을 만들지 못함")

        self.broker._build_order_data = fail

    def unreachable(self) -> None:
        self.line.unreachable = True


RAISED: dict[str, Answer] = {
    "raised-value": lambda: ValueError("raw"),
    "raised-runtime": lambda: RuntimeError("raw"),
    "raised-client": lambda: aiohttp.ClientError("raw"),
    "raised-reading": _unreadable(TypeError("raw")),
}
"증권사를 부른 뒤의, 어댑터가 접수 여부 미상으로 읽지 않는 예외."

ANSWERS: dict[str, Answer] = {
    "disconnected": aiohttp.ServerDisconnectedError,
    "payload": _unreadable(aiohttp.ClientPayloadError("cut")),
    "reset": lambda: ConnectionResetError("reset"),
    "html": _status(200, "<html>"),
    "empty": _status(200, ""),
    "no-rt-cd": _status(200, "{}"),
    "no-number": _status(200, '{"rt_cd": "0", "output": {}}'),
    "302": _status(302),
    "400": _status(400),
    "429": _status(429),
    "500": _status(500),
    "504": _status(504),
    "500-known": refused("APBK0919", 500),
    "500-other": refused("ZZZZ0000", 500),
    "limit": refused("EGW00201"),
    "token": refused("EGW00133"),
    "unsure": refused("EGW00301"),
    "unsure-too": refused("EGW00302"),
    "busy": refused("APBK0600"),
    "other": refused("ZZZZ0000"),
}
"증권사의 답."
AGAIN = ("limit", "429", "busy")
"다시 보내는 분명한 거부의 답."


def situations(wired: Wired) -> dict[str, Callable[[], Any]]:
    """새 주문의 갈래의 이름과 준비."""
    made, exchange = wired.made, wired.made.desk.exchange
    found: dict[str, Callable[[], Any]] = {
        name: lambda prepare=prepare: prepare(made)
        for name, prepare in SITUATIONS[NEW].items()
    }
    for spot in SPOTS:
        for name, fail in {**wired.broken, **wired.answered}.items():
            found[f"{spot}-{name}"] = lambda s=spot, f=fail: wired.at(s, f)
    for first in AGAIN:
        for name, fail in wired.broken.items():
            answer = ANSWERS[first]
            found[f"again-{first}-{name}"] = lambda f=fail, a=answer: wired.again(f, a)
    for name, answer in {**RAISED, **ANSWERS}.items():
        if name not in RAISED:
            name = f"answer-{name}"
        found[name] = lambda a=answer: exchange.refusals.extend([a] * 8)
    return found | {
        "order-closed": wired.close,
        "order-gone": wired.drop,
        "order-unreachable": wired.unreachable,
        "unbuildable": wired.unbuildable,
    }


CUTS = ("cut-token", "cut-line", "cut-sent")
"정지가 끊는 어댑터 안의 자리: 토큰의 답, 요청의 창의 줄, 증권사의 답."


async def _cut(wired: Wired, event: Any, name: str) -> Any:
    """어댑터 안의 그 자리에서 기다리는 주문을 취소하고 본 것을 준다."""
    made, exchange = wired.made, wired.made.desk.exchange
    before = len(exchange.sent)
    if name == "cut-token":
        wired.expire()
        wired.line.hang = True
        there: Callable[[], object] = wired.line.reached.is_set
    elif name == "cut-line":
        wired.turn.parked = True
        there = wired.turn.reached.is_set
    else:
        exchange.gate.clear()
        there = lambda: exchange.waiting  # noqa: E731
    made.events.clear()
    made.desk.script.updates.clear()
    going = asyncio.ensure_future(made.desk.bus.publish(event))
    try:
        await until(there, name)
        going.cancel()
        await asyncio.wait({going}, timeout=10.0)
        assert going.done()
    finally:
        exchange.gate.set()
        going.cancel()
    return await made.seen(NEW, event, before, going.cancelled())


def _written(wired: Wired, seen: Any) -> str:
    breaker = wired.broker.circuit_breaker
    told = [f"{t['status']}: {t['reason']}" for t in wired.told]
    return "\n".join(
        [
            *seen.trace(),
            f"채널: {told}",
            f"제출의 기록: {'남음' if seen.submission else '없음'}",
            f"제출 중: {seen.pending}",
            f"취소: {seen.cancelled}",
            f"차단기: {breaker._state.value} {breaker._failure_count}",
            f"토큰의 요청: {wired.line.tokens}",
        ]
    )


async def cells(wired: Wired) -> dict[str, str]:
    """유형, 방향, 갈래의 곱의 글."""
    made, found = wired.made, {}
    for kind in KINDS:
        for side in SIDES:
            for name in (*situations(wired), *CUTS):
                event = await made.ready(NEW, kind, side)
                wired.fresh()
                made.desk.exchange.orders.clear()
                try:
                    if name in CUTS:
                        seen = await _cut(wired, event, name)
                    else:
                        done = situations(wired)[name]()
                        if done is not None:
                            await done
                        seen = await made.publish(NEW, event)
                finally:
                    wired.broker.__dict__.pop("_build_order_data", None)
                found[f"{kind}/{side}/{name}"] = _written(wired, seen)
    return found


NUMBER = "0000000001"
TERMS = StopLimitTerms(LIMIT, STOP)


def others(broker: Any) -> dict[str, Callable[[], Any]]:
    """새 주문이 아닌 요청."""
    return {
        "cancel": lambda: broker.cancel_order(NUMBER),
        "cancel-once": lambda: broker.cancel_order(NUMBER, once=True),
        "cancel-stop": lambda: broker.cancel_order(NUMBER, stop_limit=TERMS),
        "cancel-stop-once": lambda: broker.cancel_order(
            NUMBER, stop_limit=TERMS, once=True
        ),
        "modify": lambda: broker.modify_order(NUMBER, quantity=1.0, price=LIMIT),
        "balance": broker.get_account_balance,
        "positions": broker.get_positions,
        "price": lambda: broker.get_current_price(SYMBOL),
        "buyable": lambda: broker.get_buyable(SYMBOL, LIMIT),
        "history": broker.get_order_history,
        "living": broker.living_orders,
    }


def packed(tables: dict[str, dict[str, str]]) -> dict[str, Any]:
    """되풀이되는 줄을 한 번만 적은 표."""
    rows = [text.splitlines() for cells in tables.values() for text in cells.values()]
    lines = sorted({line for row in rows for line in row})
    at = {line: number for number, line in enumerate(lines)}
    return {
        "lines": lines,
        "cells": {
            f"{table}:{cell}": " ".join(str(at[x]) for x in text.splitlines())
            for table, cells in tables.items()
            for cell, text in cells.items()
        },
    }


def unpacked(written: dict[str, Any], table: str) -> dict[str, str]:
    """``packed`` 가 적은 표 하나."""
    lines, start = written["lines"], f"{table}:"
    return {
        cell.removeprefix(start): "\n".join(lines[int(n)] for n in row.split())
        for cell, row in written["cells"].items()
        if cell.startswith(start)
    }


async def other_cells(wired: Wired) -> dict[str, str]:
    """새 주문이 아닌 요청에서 토큰의 확인이 실패한 칸의 예외의 글."""
    found, exchange = {}, wired.made.desk.exchange
    for name, ask in others(wired.broker).items():
        for spot in SPOTS:
            for why in (*wired.broken, *wired.answered):
                await wired.made.reset()
                wired.fresh()
                wired.broker._cache_krx_fwdg_orgno(NUMBER, "00950")
                before = len(exchange.sent) + exchange.queries
                wired.at(spot, {**wired.broken, **wired.answered}[why])
                try:
                    answer = repr(await ask())
                except Exception as error:
                    code = getattr(error, "error_code", None)
                    again = getattr(error, "retryable", None)
                    answer = f"{type(error).__name__}({error}) {code} {again}"
                count = wired.broker.circuit_breaker._failure_count
                asked = len(exchange.sent) + exchange.queries - before
                found[f"{name}/{spot}/{why}"] = f"{answer} 차단기 {count} 요청 {asked}"
    return found
