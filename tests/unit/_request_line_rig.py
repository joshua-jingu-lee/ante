"""조회가 줄에 선 동안 주문이 증권사에 닿는 때를 가상의 시계로 재는 틀 (#4010).

봇과 감독자와 규칙과 자금과 게이트웨이와 추적기와 국내 어댑터와 두 한도가 실제이고
증권사의 답과 시계만 가짜다. 때는 보낸 쪽이 아니라 증권사가 받은 때다. 고치기 전의
소스에서도 돌아서 새 이름을 쓰지 않는다. ``tests/fixtures/request_line_before.json`` 을
다시 뜨려면 고치기 전의 ``src`` 를 앞에 둔 ``PYTHONPATH`` 로
``python -m tests.unit._request_line_rig <낼 파일>`` 을 돌린다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from itertools import product
from pathlib import Path
from typing import Any

from ante import main
from ante.core import clock
from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderRejectedEvent,
    OrderValidatedEvent,
)
from ante.rule.strategy_rules import PositionSizeRule
from tests.conftest import ManualClock
from tests.unit import _cancel_times
from tests.unit._halt_lanes import HALTS, OK, Order, _Cell, _Slow
from tests.unit._stop_limit_rig import LIMIT, NO, SYMBOL, TEN, Hands, signal, within
from tests.unit.kis_overseas_replies import holding_row
from tests.unit.kis_overseas_wallet import Wallet
from tests.unit.test_kis_order_outcome_unknown import _Resp

NONE, POLL, DAY, BALANCE, PRICE, PAGES, MIXED, CROWD, READY = (
    *("none", "poll", "day", "balance", "price", "pages", "mixed", "crowd", "ready"),
)
"""조회의 종류. ``crowd`` 는 섞인 조회에 다른 봇의 새 주문이 끊이지 않는 창이다.
``ready`` 는 거기서 그 주문이 매도이고, 모든 매도가 해외의 매도처럼 보유를 묻고 나간다.
해외 어댑터는 취소를 아직 보내지 않아, 실제의 준비만 국내 어댑터의 줄에 함께 세운다."""
CROWDS = (CROWD, READY)
READS = (POLL, DAY, BALANCE, PRICE, PAGES)
LOADS = (NONE, *READS, MIXED, *CROWDS)
LIMITS = (1, 3, 100)
"어댑터의 창의 한도. 모의와 실전과, 게이트웨이의 한도만 남는 넓은 창이다."
MANY = {POLL: 1, DAY: 4, BALANCE: 4, PRICE: 8, PAGES: 2}
"그 종류를 쉬지 않고 묻는 태스크의 수."
LAST_PAGE = 5
HORIZON = 400.0
ANSWER = 0.1
CROWD_LOT = 3.0
"창을 채우는 봇의 수량. 증권사가 거부해 열린 주문으로 남지 않는다."
_READING: ContextVar[bool] = ContextVar("reading", default=False)


@dataclass
class Line:
    """줄 하나에 온 요청과 나간 요청. 참이면 조회다."""

    inside: dict[int, tuple[bool, int]] = field(default_factory=dict)
    gone: list[bool] = field(default_factory=list)
    most: int = 0
    "주문 하나가 줄에 선 동안 그 앞에 나간 조회의 최대."
    apart: float | None = None
    """조회가 둘 이상 끼어든 주문에서, 첫째 뒤의 조회 하나마다 앞에 나간 주문의 수의
    최소. 그런 주문이 없으면 없다."""

    def watched(self, wait: Callable[[], Awaitable[None]]) -> Any:
        async def waited() -> None:
            reading, before = _READING.get(), len(self.gone)
            await wait()
            passed = sum(self.gone[before:])
            orders = len(self.gone) - before - passed
            self.gone.append(reading)
            if not reading:
                self.most = max(self.most, passed)
                if passed > 1:
                    apart = orders / (passed - 1)
                    self.apart = min(apart, self.apart or apart)

        return waited


@dataclass
class Times:
    """칸 하나에서 본 것. 때는 초이고 없으면 그런 일이 없었다."""

    done: list[float | None]
    "정지가 거둔 주문마다 증권사가 취소를 받은 때."
    passed: list[int] = field(default_factory=list)
    "게이트웨이의 줄과 어댑터의 줄에서 주문 하나의 앞에 끼어든 조회의 최대."
    apart: list[float | None] = field(default_factory=list)


def waiting(sleeps: _cancel_times.Sleeps) -> Any:
    """기한만 있는 기다림을 가상의 시계로 세는 ``asyncio.wait``."""

    async def wait(waited: Any, *, timeout: float | None = None, **given: Any) -> Any:
        if timeout is None:
            return await _cancel_times._WAIT(waited, **given)
        assert not given
        return await sleeps.wait(waited, timeout=timeout)

    return wait


def resolver(desk: Any) -> Callable[[str], Awaitable[float]]:
    """서버가 규칙과 자금에 주는 시세. 고치기 전에는 게이트웨이를 그냥 부른다."""
    made = getattr(main, "_order_price_resolver", None)
    if made is not None:
        return made(desk.gateway, desk.account.account_id)  # type: ignore[no-any-return]

    async def plain(symbol: str) -> float:
        return float(
            await desk.gateway.get_current_price(
                symbol, account_id=desk.account.account_id
            )
        )

    return plain


def answers(url: str, params: Any) -> _Resp:
    """조회의 답. 체결 내역은 ``LAST_PAGE`` 쪽이다."""
    body: dict[str, Any] = {"rt_cd": "0", "output": {"stck_prpr": f"{LIMIT:g}"}}
    page = ""
    if url.endswith("inquire-daily-ccld"):
        number = int(params["CTX_AREA_NK100"] or 1)
        body = {"rt_cd": "0", "output1": [], "msg_cd": "KIOK0560"}
        if number < LAST_PAGE:
            page = "F" if number == 1 else "M"
            body |= {"ctx_area_fk100": "k", "ctx_area_nk100": str(number + 1)}
            body["output1"] = [{}]
        else:
            page = "D"
    elif url.endswith("inquire-balance"):
        body = {"rt_cd": "0", "output1": [], "output2": [dict.fromkeys(MONEY, "1000")]}
    made = _Resp(200, json.dumps(body))
    made.headers["tr_cont"] = page
    return made


MONEY = (
    *("dnca_tot_amt", "prvs_rcdl_excc_amt", "nxdy_excc_amt", "tot_evlu_amt"),
    *("scts_evlu_amt", "pchs_amt_smtl_amt", "evlu_pfls_smtl_amt", "nass_amt"),
)


class LineCell(_Cell):
    """정지의 표의 칸에 쉬지 않는 조회와 줄의 기록을 더한다."""

    def __init__(
        self, desk: Any, manual: ManualClock, how: str, orders: list[Order], load: str
    ) -> None:
        super().__init__(desk, manual, how, orders)
        self.load, self.asked = load, 0
        self.lines = Line(), Line()
        self.placed: list[tuple[float, str]] = []
        self.crowd: Any = None
        self.abroad: Any = None
        self.prepared = 0

    def now(self) -> float:
        return round(clock.monotonic() - self.began, 2)

    async def ready(self, limit: int) -> None:
        await self.arrange(None, 0.0)
        if self.load in CROWDS:
            self.crowd = self.bots.pop()
            self.seen.done[-1] = 0.0
        desk = self.desk
        broker, gateway = desk.broker, desk.gateway
        broker._rate_limit_per_window = limit
        broker._rate_limit_wait = self.lines[1].watched(broker._rate_limit_wait)
        limiter = gateway._get_rate_limiter(desk.account.account_id)
        limiter.acquire = self.lines[0].watched(limiter.acquire)  # type: ignore[method-assign]
        if self.load == READY:
            broker.prepare_order = self._abroad(broker)
        price = resolver(desk)
        desk.engine.set_market_price_resolver(price)
        desk.treasury._order_reserve_price_resolver = price
        desk.gateway._cache.set = lambda *_, **__: None  # type: ignore[method-assign]

    def _abroad(self, broker: Any) -> Any:
        """그 줄에 서는 해외의 준비. 목록에 없는 종목이라 매도가 보유를 묻는다."""
        held = [holding_row(s, ovrs_excg_cd="NASD") for s in (SYMBOL, "000660")]
        wallet = Wallet(held, listed=False)
        abroad: Any = wallet.adapter
        self.abroad = abroad
        abroad._rate_limit_wait = broker._rate_limit_wait
        real = abroad._send_http

        async def slow(*args: Any) -> Any:
            await self.sleeps.sleep(ANSWER)
            self.prepared += 1
            return await real(*args)

        abroad._send_http = slow

        async def prepare(symbol: str, side: str) -> bool:
            # 매수의 거래소는 목록이 안다고 본다
            return side == "sell" and await abroad.prepare_order(symbol, side)

        return prepare

    def _watch(self) -> None:
        super()._watch()
        exchange, cancelling = self.desk.exchange, self.desk.exchange.post

        def post(url: str, headers: Mapping[str, str], json: Any, **_: Any) -> Any:
            if "ORGN_ODNO" in json:
                if json["ORGN_ODNO"] in self.numbers:
                    return cancelling(url, headers, json)
                return _Slow(self.sleeps, exchange._cancel(json), ANSWER)
            side = "buy" if headers["tr_id"].endswith("12U") else "sell"
            if float(json["ORD_QTY"]) == CROWD_LOT:
                return _Slow(self.sleeps, NO, ANSWER)
            self.placed.append((self.now(), side))
            exchange.sent.append((headers["tr_id"], dict(json)))
            return _Slow(self.sleeps, exchange._place(json), ANSWER)

        def get(url: str, headers: Mapping[str, str], params: Any = None) -> Any:
            self.asked += 1
            return _Slow(self.sleeps, lambda: answers(url, params), ANSWER)

        exchange.post = post  # type: ignore[method-assign, assignment]
        exchange.get = get  # type: ignore[method-assign]

    async def _read(self, kind: str, number: int) -> None:
        """그 종류의 조회 하나."""
        desk = self.desk
        if kind == POLL:
            await desk.poller._poll_and_apply()
        elif kind == DAY:
            await desk.broker.get_order_history("20260303", "20260303")
        elif kind == PAGES:
            await desk.broker.get_order_history()
        elif kind == BALANCE:
            await desk.broker.get_account_balance()
        else:
            await desk.gateway.get_current_price(
                f"{number:06d}", account_id=desk.account.account_id
            )

    async def _reader(self, kind: str) -> None:
        _READING.set(True)
        for number in range(100_000):
            await self._read(kind, number)

    async def _buyer(self) -> None:
        """멈추지 않는 다른 봇이 지정가의 주문을 하나씩 끊이지 않고 낸다."""
        side = "sell" if self.load == READY else "buy"
        bot, buying = self.crowd, signal("limit", side, quantity=CROWD_LOT)
        buying = replace(buying, symbol="000660")
        while True:
            await bot._publish_signals([buying], run=bot._run)
            await self.sleeps.sleep(0.25)

    def loads(self) -> list[asyncio.Task[None]]:
        kinds = [self.load] if self.load in READS else []
        if self.load in (MIXED, *CROWDS):
            kinds = list(READS)
        works = [self._reader(kind) for kind in kinds for _ in range(MANY[kind])]
        if self.load in CROWDS:
            works += [self._buyer() for _ in range(2)]
        return [asyncio.ensure_future(work) for work in works]

    async def work(self, act: Callable[[], Awaitable[Any]]) -> None:
        """조회가 줄을 채운 뒤에 ``act`` 를 하고, 거둘 주문이 끝날 때까지 본다."""
        loads = self.loads()
        doing: asyncio.Future[Any] | None = None
        try:
            if loads:
                await self.sleeps.sleep(3.0)
            self.began = clock.monotonic()
            self.placed.clear()
            doing = asyncio.ensure_future(act())
            await doing
            while None in self.seen.done and self.now() < HORIZON:
                await self.sleeps.sleep(1.0)
        finally:
            for task in [*loads, *([doing] if doing else [])]:
                task.cancel()
            ends = await asyncio.gather(*loads, return_exceptions=True)
            if self.abroad is not None and self.abroad._asking is not None:
                # 제품은 도는 조회를 끊지 않는다
                self.abroad._asking[1].cancel()
                await asyncio.gather(self.abroad._asking[1], return_exceptions=True)
        if self.load == READY:
            assert self.prepared
        broken = [end for end in ends if not isinstance(end, asyncio.CancelledError)]
        assert broken == []

    async def drive(self, act: Callable[[], Awaitable[Any]]) -> None:
        kept = [owner._sleep for owner in self.timed]
        real, asyncio.sleep = asyncio.sleep, self.sleeps.sleep  # type: ignore[assignment]
        asyncio.wait = waiting(self.sleeps)  # type: ignore[assignment]
        for owner in self.timed:
            owner._sleep = self.sleeps.sleep
        try:
            await self.sleeps.drive(self.work(act))
        finally:
            asyncio.sleep, asyncio.wait = real, _cancel_times._WAIT
            for owner, sleep in zip(self.timed, kept, strict=True):
                owner._sleep = sleep

    def times(self) -> Times:
        return Times(
            done=list(self.seen.done),
            passed=[line.most for line in self.lines],
            apart=[line.apart for line in self.lines],
        )


# ── 정지의 표 ──

SHAPES: dict[str, tuple[Order, ...]] = {
    "L2": (("L", OK, 0),) * 2,
    "L8": (("L", OK, 0),) * 8,
    "LS4": (("L", OK, 0), ("S", OK, 0)) * 2,
    "two": (("L", OK, 0),) * 3 + (("L", OK, 1),) * 3,
}
"열린 주문의 수와 유형과 봇."


def halts() -> list[tuple[str, str, str, int]]:
    return list(product(HALTS, SHAPES, LOADS, LIMITS))


async def halted(path: Path, how: str, shape: str, load: str, limit: int) -> Times:
    """조회가 줄을 채운 동안 그 길로 멈춘다."""
    hands, orders = Hands(path), list(SHAPES[shape])
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            if load in CROWDS:
                orders.append(("L", OK, 1 + max(bot for *_, bot in orders)))
            cell = LineCell(desk, manual, how, orders, load)
            await cell.ready(limit)
            await cell.drive(cell._halt)
            made = cell.times()
            made.done = made.done[: len(SHAPES[shape])]
            return made
        finally:
            await within(desk.shut())


# ── 한 스텝의 여러 주문 ──

STEPS = ("market", "limit", "ruled")
"""같은 스텝에 먼저 낸 매수: 시장가, 지정가, 규칙이 막을 시장가. 매도 하나와 취소
하나가 뒤따른다."""


@dataclass
class Step:
    """스텝 하나의 끝. 매수와 매도는 증권사가 받은 때와 사유다."""

    sent: list[tuple[float, str]]
    cancelled: float | None
    rejected: list[str]
    passed: list[int]
    apart: list[float | None]


async def stepped(path: Path, first: str, load: str, limit: int) -> Step:
    """조회가 줄을 채운 동안 스텝 하나가 매수, 매도, 취소를 낸다."""
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            await desk.hold()
            many = 2 if load in CROWDS else 1
            orders: list[Order] = [("L", OK, bot) for bot in range(many)]
            cell = LineCell(desk, manual, "strategy", orders, load)
            await cell.ready(limit)
            if first == "ruled":
                desk.engine.add_account_rule(
                    PositionSizeRule("cap", {"max_position_amount": 1.0})
                )
            kind = "limit" if first == "limit" else "market"
            desk.script.signals = [
                signal(kind, quantity=2.0),
                signal("limit", "sell", quantity=1.0),
            ]
            desk.script.cancels = [cell.ids[0]]
            steps = desk.script.steps

            async def act() -> None:
                desk.script.step.set()
                while desk.script.steps == steps:
                    await cell.sleeps.sleep(0.05)

            desk.forget()
            await cell.drive(act)
            rejected = [
                u["reason"] for u in desk.script.updates if u["status"] == "rejected"
            ]
            return Step(
                cell.placed,
                cell.seen.done[0],
                rejected,
                cell.times().passed,
                cell.times().apart,
            )
        finally:
            await within(desk.shut())


def steps() -> list[tuple[str, str, int]]:
    return list(product(STEPS, LOADS, LIMITS))


# ── 예산의 회수를 앞둔 매수 ──

RECLAIM = "reclaim"


@dataclass
class Bought:
    """시장가 매수 하나의 끝. ``steps`` 는 그 매수가 지난 자리를 차례로 적은 것이다."""

    sent: int
    rejected: list[str]
    steps: list[str]
    passed: list[int]


async def reclaimed(path: Path, _: str, load: str, limit: int) -> Bought:
    """조회가 줄을 채운 동안 봇이 시장가로 사고, 얼마 뒤 그 봇의 예산이 회수된다."""
    hands = Hands(path)
    manual = hands.clock = ManualClock(TEN)
    with clock.use_clock(manual):
        desk = await hands.boot()
        try:
            cell = LineCell(desk, manual, "delete", [("L", OK, 0)], load)
            await cell.ready(limit)
            buying = replace(signal("market", quantity=2.0), symbol="000660")
            steps: list[str] = []
            gateway: Any = desk.gateway
            account, bot = gateway._readiness_gate, gateway._ask_bot_gate

            async def account_gate(*args: Any, **given: Any) -> None:
                await account(*args, **given)
                steps.append("계좌의 관문")

            def bot_gate(*args: Any) -> None:
                bot(*args)
                steps.append("봇의 관문")

            def reserved(event: Any) -> None:
                held = desk.reserved().get(event.order_id, 0.0)
                steps.append("예산의 예약" if held > 0 else "예약 없음")

            gateway._readiness_gate, gateway._ask_bot_gate = account_gate, bot_gate
            desk.bus.subscribe(
                OrderValidatedEvent, lambda _: steps.append("규칙의 판정"), priority=999
            )
            desk.bus.subscribe(OrderApprovedEvent, reserved, priority=999)

            async def act() -> None:
                run = desk.bot._run
                asked = asyncio.ensure_future(
                    desk.bot._publish_signals([buying], run=run)
                )
                try:
                    await cell.sleeps.sleep(3.0)
                    await cell._halt()
                    await asked
                finally:
                    asked.cancel()

            desk.forget()
            await cell.drive(act)
            rejected = [e.reason for e in desk.seen[OrderRejectedEvent]]
            sent = sum(side == "buy" for _, side in cell.placed)
            return Bought(sent, rejected, steps, cell.times().passed)
        finally:
            await within(desk.shut())


async def measure(path: Path, chosen: list[tuple[Any, ...]]) -> dict[str, Any]:
    """칸마다 새 DB로 돌린다. 이름은 축의 값을 이은 것이다."""
    seen: dict[str, Any] = {}
    for number, cell in enumerate(chosen):
        file = path / f"{number}.db"
        run: Any = stepped if cell[0] in STEPS else halted
        run = reclaimed if cell[0] == RECLAIM else run
        seen["/".join(map(str, cell))] = asdict(await run(file, *cell))
        for made in path.glob(f"{number}.db*"):
            made.unlink()
    return seen


async def _write(target: Path) -> None:
    with tempfile.TemporaryDirectory() as made:
        seen = await measure(Path(made), [*halts(), *steps(), (RECLAIM, MIXED, 3)])
    rows = [
        f"{json.dumps(name)}: {json.dumps(cell, ensure_ascii=False)}"
        for name, cell in seen.items()
    ]
    target.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(_write(Path(sys.argv[1])))
