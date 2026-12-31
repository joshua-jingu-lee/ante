"""실전의 설정으로 띄운 서버에서 미국의 매수 하나를 한 흐름으로 지난다 (#4031, 스펙 09).

``main`` 의 조립과 실제 해외 어댑터, 폴러, 추적기, 자금, 규칙 엔진, 대사, DB다. 증권사와
시계만 가짜이고, 가상 전용의 집합과 접수의 시각의 스위치는 이 파일의 시험에서만 바꾼다.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import ante.account.service as service_module
from ante.account.models import TradingMode
from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES
from ante.broker.exceptions import IncompleteListError
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.core import clock
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderCancelledEvent,
    PositionMismatchEvent,
)
from ante.trade.reconciler import REASON_SELF_SUBMITTED
from tests.conftest import ManualClock
from tests.unit._unfinished_rig import NOTICE
from tests.unit._unfit_rig import HELD
from tests.unit._unseen_orders import WORLDS, local_day
from tests.unit._us_account import (
    BOT,
    STRATEGY,
    US,
    Server,
    replies,
    server,
    us_account,
)
from tests.unit.kis_overseas_adapter_kit import (
    BALANCE_PATH,
    BUYABLE_PATH,
    CANCEL_PATH,
    FILLS_PATH,
    LIVE,
    OPEN_ORDERS_PATH,
    ORDER_PATH,
)
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.kis_overseas_replies import NEW_YORK, buyable_output, holding_row
from tests.unit.kis_overseas_wire import Reply

ROOT = Path(__file__).parents[2]
PLAIN = "공개 자료대로"
DATED = {PLAIN: (local_day, local_day), **WORLDS}
"증권사마다의 (행에 적는 날짜, 질의가 거르는 날짜)."
BEFORE = "겨울, 한국의 자정의 앞"
STARTS = {
    BEFORE: datetime(2026, 12, 28, 14, 40, tzinfo=UTC),
    "겨울, 한국의 자정의 뒤": datetime(2026, 12, 28, 16, 0, tzinfo=UTC),
    "서머타임, 한국의 자정의 뒤": datetime(2027, 3, 15, 16, 0, tzinfo=UTC),
    "서머타임이 드는 날": datetime(2027, 3, 14, 16, 0, tzinfo=UTC),
}
PRICE, RATE, LOT = 100.0, 0.0025, 10


@dataclass
class Order:
    symbol: str
    made: datetime
    filled: float = 0.0
    alive: bool = True
    cancel: str = ""


@dataclass
class Street:
    """증권사의 참 상태와 두 목록과 보유와 현금의 답."""

    world: str
    gap: timedelta
    orders: dict[str, Order] = field(default_factory=dict)
    sent: list[str] = field(default_factory=list)
    twin: bool = False
    "같은 번호를 받은, 값이 같고 접수의 시각이 다른 주문의 행을 함께 보인다."
    cut: bool = False
    "체결 내역이 행 없이 끊긴다."
    told: set[str] = field(default_factory=set)
    apart: set[str] = field(default_factory=set)
    "대사가 낸 어긋남의 까닭."
    glance: Callable[[], None] = lambda: None
    "요청마다 부른다. 폴과 취소가 증권사를 기다리는 순간이다."

    def replies(self) -> dict[str, Any]:
        given = {
            ORDER_PATH: self.buy,
            CANCEL_PATH: self.cancel,
            FILLS_PATH: self.fills,
            OPEN_ORDERS_PATH: lambda _: self.listed([*self.orders]),
            BALANCE_PATH: self.balance,
            BUYABLE_PATH: lambda _: Reply.of(
                {"rt_cd": "0", "output": buyable_output(ovrs_ord_psbl_amt="100000")}
            ),
        }
        return {**replies(), **{f"{LIVE}{path}": one for path, one in given.items()}}

    def buy(self, body: dict[str, str]) -> Reply:
        self.glance()
        now = clock.now(UTC)
        number = f"{len(self.orders) + 101:010d}"
        self.orders[number] = Order(body["PDNO"], now)
        self.sent.append(f"buy {body['ORD_QTY']}")
        told = f"{now.astimezone(NEW_YORK):%H%M%S}"
        return Reply.of({"rt_cd": "0", "output": {"ODNO": number, "ORD_TMD": told}})

    def cancel(self, body: dict[str, str]) -> Reply:
        self.glance()
        order = self.orders[body["ORGN_ODNO"].zfill(10)]
        order.alive, order.cancel = False, "0000000901"
        self.sent.append(f"cancel {body['ORD_QTY']}")
        return Reply.of({"rt_cd": "0", "output": {"ODNO": order.cancel}})

    def fills(self, asked: dict[str, str]) -> Reply:
        self.glance()
        if self.cut:
            return Reply.of({"rt_cd": "0", "output": []}, tr_cont="F")
        filed = DATED[self.world][1]
        start, end = asked["ORD_STRT_DT"], asked["ORD_END_DT"]
        return self.listed(
            [n for n, o in self.orders.items() if start <= filed(o.made) <= end]
        )

    def listed(self, numbers: list[str]) -> Reply:
        rows = []
        for number in numbers:
            one = self.orders[number]
            told = {
                "pdno": one.symbol,
                "ovrs_excg_cd": {"KO": "NYSE", "SPY": "AMEX"}.get(one.symbol, "NASD"),
                "ord_dt": DATED[self.world][0](one.made),
                "ord_tmd": f"{one.made.astimezone(NEW_YORK) + self.gap:%H%M%S}",
            }
            left = LOT - one.filled if one.alive else 0
            rows.append(fill_row(number, LOT, one.filled, left, **told))
            if self.twin:
                away = one.made.astimezone(NEW_YORK) + self.gap + timedelta(minutes=11)
                rows.append(
                    fill_row(number, LOT, LOT, **{**told, "ord_tmd": f"{away:%H%M%S}"})
                )
            if one.cancel:
                told |= {"rvse_cncl_dvsn": "02", "orgn_odno": number}
                rows.append(fill_row(one.cancel, 0, 0, 0, **told))
        return Reply.of({"rt_cd": "0", "output": rows}, tr_cont="D")

    def balance(self, _: dict[str, str]) -> Reply:
        self.glance()
        rows = [
            holding_row(
                one.symbol,
                ovrs_excg_cd="NASD",
                ovrs_cblc_qty=f"{one.filled:g}",
                pchs_avg_pric="100",
                now_pric2="100",
                frcr_pchs_amt1=f"{one.filled * PRICE:g}",
                ovrs_stck_evlu_amt=f"{one.filled * PRICE:g}",
                frcr_evlu_pfls_amt="0",
            )
            for one in self.orders.values()
            if one.filled
        ]
        return Reply.of({"rt_cd": "0", "output1": rows}, tr_cont="D")


def cost(quantity: float) -> float:
    """그만큼을 100달러에 사는 값과 수수료."""
    return round(quantity * PRICE * (1 + RATE), 4)


class Flow:
    """띄운 서버 하나. 살핌은 메모리와 DB를 기다림 없이 한 순간에 본다."""

    def __init__(self, at: Server, street: Street, path: Path, hand: Any) -> None:
        self.at, self.street, self.path, self.hand = at, street, path, hand
        self.services: Any = at.services
        street.glance = self.glance

    def read(self, query: str) -> list[Any]:
        with sqlite3.connect(self.path) as db:
            return db.execute(query).fetchall()

    def glance(self) -> None:
        """두 번 든 체결, 모르는 체결의 풀린 예약, 닫힌 산 주문이 없다."""
        kept = self.services.treasury_manager.get(US)._reservations
        rows = self.read(
            "SELECT t.broker_order_id, t.order_id, t.status, t.recorded_filled_qty,"
            " (SELECT COALESCE(SUM(quantity), 0) FROM trades"
            "  WHERE order_id = t.order_id)"
            " FROM order_tracker t"
        )
        for number, order_id, status, done, traded in rows:
            true = self.street.orders[number]
            assert done == traded <= true.filled, (number, done, traded)
            owed = (LOT if true.alive else true.filled) - done
            have = kept.get(order_id, ("", 0.0))[1]
            assert have >= cost(owed) - 1e-6, (number, "예약", have, owed)
            opened = status in ("open", "partially_filled", "submitted")
            assert opened or not true.alive or done == LOT, (number, status)

    def look(self) -> tuple[str, float, float, str, int]:
        """주문마다의 상태의 앞 글자, 예약, 쓴 돈, 보유, 보류의 수."""
        self.glance()
        treasury = self.services.treasury_manager.get(US)
        kept = {name: left for name, (_, left) in treasury._reservations.items()}
        saved = self.read("SELECT order_id, remaining FROM treasury_reservations")
        assert dict(saved) == kept
        states = self.read("SELECT status FROM order_tracker ORDER BY rowid")
        held = self.read("SELECT symbol, quantity FROM positions WHERE quantity != 0")
        return (
            "".join(status[0] for (status,) in states),
            round(sum(kept.values()), 4),
            round(treasury.get_budget(BOT).spent, 4),
            ", ".join(f"{symbol} {quantity:g}" for symbol, quantity in held),
            len(self.services.order_tracker.held_fills(US)),
        )

    async def poll(self, times: int = 1) -> None:
        for _ in range(times):
            self.hand.advance(60)
            with suppress(IncompleteListError):
                await self.services.fill_schedulers[US]._poll_and_apply()
            await self.services.fill_outbox_publisher.catch_up_once()

    async def poll_with_a_late_order(self) -> None:
        """폴이 내역을 읽은 뒤에 어제의 주문 하나가 늦게 적힌다. 낸 때는 두 날짜가
        같은 한국의 자정의 앞이다."""
        broker = await self.services.account_service.get_broker(US)
        real = broker.get_order_history

        async def late(**given: Any) -> Any:
            found = await real(**given)
            before = self.hand.now(UTC) - timedelta(hours=14.5)
            with clock.use_clock(ManualClock(before, self.hand.monotonic())):
                assert await self.buy("SPY") == ""
            self.street.orders[max(self.street.orders)].alive = False
            return found

        broker.get_order_history = late
        try:
            await self.poll()
        finally:
            broker.get_order_history = real

    async def buy(self, symbol: str) -> str:
        """새 매수 하나의 끝. 나갔으면 빈 글이고 막혔으면 사유의 앞이다."""
        self.at.seen.clear()
        await self.at.bus.publish(self.at.request(symbol=symbol))
        ends = [e for e in self.at.seen if not isinstance(e, NotificationEvent)]
        [end] = [getattr(e, "reason", "") for e in ends]
        return str(end).partition(":")[0]

    async def cancel(self) -> str:
        """첫 주문의 취소가 싣고 나간 수량. 나가지 않았으면 실패의 사유다."""
        [first, *_] = self.read("SELECT order_id FROM order_tracker ORDER BY rowid")
        self.at.seen.clear()
        before = len(self.street.sent)
        ids = {"account_id": US, "bot_id": BOT, "strategy_id": STRATEGY}
        await self.at.bus.publish(OrderCancelEvent(order_id=first[0], **ids))
        async with asyncio.timeout(10):
            while not self.at.of((OrderCancelFailedEvent, OrderCancelledEvent)):
                await asyncio.sleep(0.001)
        [end] = self.at.of((OrderCancelFailedEvent, OrderCancelledEvent))
        why = str(getattr(end, "error_message", "")).partition(":")[0]
        return " ".join(self.street.sent[before:]) or why

    async def reconcile(self) -> None:
        """잔고의 동기화와 대사 한 회. 고친 것이 없다."""
        treasury, services = self.at.treasury(), self.services
        broker = await services.account_service.get_broker(US)
        await treasury._do_sync(broker, services.position_history)
        await treasury._release_expired_reservations()
        assert await self.services.reconcile_schedulers[US].run_once() == []

    async def midnight(self) -> None:
        """현지의 자정의 앞의 1분까지."""
        now = self.hand.now(NEW_YORK)
        end = now.replace(hour=23, minute=58, second=30).astimezone(UTC)
        self.hand.advance((end - self.hand.now(UTC)).total_seconds())


@asynccontextmanager
async def booted(
    path: Path, patch: Any, street: Street, hand: Any, *given: Any
) -> AsyncIterator[Flow]:
    """서버를 띄우고 주기의 일을 멈춘다. 걸음은 손으로 돌린다."""
    async with server(path, patch, *given, answers=street.replies()) as at:
        s: Any = at.services
        at.count = 100 * len(street.sent)
        for one in (*s.fill_schedulers.values(), *s.reconcile_schedulers.values()):
            await one.stop()
        await s.treasury_manager.get(US).stop_sync()
        info = {"bot_id": BOT, "account_id": US, "status": "running"}
        run = SimpleNamespace(stopped=False)
        s.bot_manager._bots[BOT] = SimpleNamespace(
            deleting=False, _run=run, get_info=lambda: info
        )

        at.bus.subscribe(NotificationEvent, lambda e: street.told.add(e.title))

        at.bus.subscribe(OrderCancelledEvent, at.seen.append)
        at.bus.subscribe(PositionMismatchEvent, lambda e: street.apart.add(e.reason))

        async def nap(seconds: float) -> None:
            hand.advance(seconds)
            await asyncio.sleep(0)

        s.api_gateway.cancel_confirm._sleep = nap
        try:
            yield Flow(at, street, path, hand)
        finally:
            street.glance = lambda: None
            s.bot_manager._bots.clear()


async def flow(path: Path, patch: Any, street: Street, start: str, switch: bool) -> Any:
    """걸음의 이름마다 그 뒤의 살핌."""
    hand, seen = ManualClock(STARTS[start]), {}
    live = VIRTUAL_ONLY_BROKER_TYPES - {"kis-overseas"}
    patch.setattr(service_module, "VIRTUAL_ONLY_BROKER_TYPES", live)
    patch.setattr(KISOverseasAdapter, "time_switch", switch)

    async def at_once(self: Any) -> None:
        await self._ensure_authenticated()

    patch.setattr(KISOverseasAdapter, "_rate_limit_wait", at_once)
    with clock.use_clock(hand):
        account = us_account(trading_mode=TradingMode.LIVE)
        async with booted(path, patch, street, hand, account) as at:
            broker = await at.services.account_service.get_broker(US)
            assert (broker.is_paper, broker.splits_by_time) == (False, switch)
            assert broker.history_proofs == frozenset()
            treasury = at.at.treasury()
            treasury.set_bot_status_checker(lambda _: "stopped")
            await treasury.allocate(BOT, 50_000.0)
            assert await at.buy("AAPL") == ""
            await at.poll()
            seen["냈다"] = at.look()
            street.orders["0000000101"].filled = 4
            await at.poll(2)
            seen["넷이 체결됐다"] = at.look()
            street.twin = True
            await at.poll()
            street.twin = False
            seen["같은 번호의 다른 주문이 보였다"] = at.look()
            await at.reconcile()
            seen["대사했다"] = at.look()
            seen["같은 종목을 더 산다"] = await at.buy("AAPL")
            seen["다른 종목을 산다"] = await at.buy("KO")
            seen["취소가 나갔다"] = await at.cancel()
            await at.poll()
            seen["취소했다"] = at.look()
        async with booted(path, patch, street, hand) as at:
            await at.poll(3)
            seen["다시 띄웠다"] = at.look()
            seen["다시 띄우고 취소했다"] = await at.cancel()
            street.orders[max(street.orders)].filled = LOT
            await at.midnight()
            for one in street.orders.values():
                one.alive = False
            street.cut = True
            await at.poll(2)
            street.cut = False
            seen["자정 뒤에 끊겼다"] = at.look()
            await at.poll_with_a_late_order()
            seen["폴이 읽은 뒤에 적혔다"] = at.look()
            await at.poll()
            await at.reconcile()
            seen["온전히 읽었다"] = at.look()
        async with booted(path, patch, street, hand) as at:
            await at.poll(2)
            seen["다음 날에 다시 띄웠다"] = at.look()
            await at.midnight()
            await at.poll(3)
            await at.reconcile()
            seen["그 다음 날"] = at.look()
    return seen


FOUR = ("p", cost(6), cost(4), "AAPL 4", 0)
MORE = ("poo", cost(26), cost(4), "AAPL 4", 0)
DONE = ("eefe", 0, cost(14), "AAPL 4, KO 10", 0)
EMPTY, LOST = "남은 수량이 없습니다", "취소할 주문의 거래소를 모릅니다"
"나가지 않은 취소의 사유."
NONE, GUARD = ("o", cost(10), 0, "", 0), "Unrecovered buy guard"
SHOWN = {
    "냈다": NONE,
    "넷이 체결됐다": FOUR,
    "같은 번호의 다른 주문이 보였다": FOUR,
    "대사했다": FOUR,
    "같은 종목을 더 산다": "",
    "다른 종목을 산다": "",
    "취소가 나갔다": "cancel 6",
    "취소했다": MORE,
    "다시 띄웠다": MORE,
    "다시 띄우고 취소했다": EMPTY,
    "자정 뒤에 끊겼다": MORE,
    "폴이 읽은 뒤에 적혔다": ("eefo", cost(26), cost(14), "AAPL 4, KO 10", 0),
    "온전히 읽었다": DONE,
    "다음 날에 다시 띄웠다": DONE,
    "그 다음 날": DONE,
}
"행의 날짜와 시각이 맞는 흐름. 취소한 뒤에도 주문과 예약은 만료까지 남는다."
KEPT, BLIND = ("o", cost(10), 0, "", 1), ("oo", cost(20), 0, "", 2)
LEFT = ("ooe", cost(20), 0, "", 2)
HIDDEN = {
    **dict.fromkeys(SHOWN, BLIND),
    **dict.fromkeys([*SHOWN][1:4], KEPT),
    **dict.fromkeys([*SHOWN][-3:], LEFT),
    "폴이 읽은 뒤에 적혔다": ("ooo", cost(30), 0, "", 2),
    "냈다": NONE,
    "같은 종목을 더 산다": GUARD,
    "다른 종목을 산다": "",
    "취소가 나갔다": "cancel 10",
    "다시 띄우고 취소했다": LOST,
    "취소했다": ("oo", cost(20), 0, "", 1),
}
"행의 날짜가 우리의 날짜로 오지 않는 흐름. 보류되고 모르는 체결의 예약이 남는다."
LATER = ("efe", 0, cost(14), "AAPL 4, KO 10", 0)
LATE = {**HIDDEN, **dict.fromkeys([*SHOWN][-3:], LATER)}
"응답은 현지이고 거름은 한국이면 어제의 다른 주문이 연 본 조회가 반영한다."
OPEN = ("po", cost(16), cost(4), "AAPL 4", 0)
APART = {
    **HIDDEN,
    **dict.fromkeys([*SHOWN][1:4], NONE),
    "취소했다": ("oo", cost(20), 0, "", 0),
    "다시 띄우고 취소했다": EMPTY,
    **dict.fromkeys(["다시 띄웠다", "자정 뒤에 끊겼다"], OPEN),
    "폴이 읽은 뒤에 적혔다": ("efo", cost(16), *LATER[2:]),
    **dict.fromkeys([*SHOWN][-3:], LATER),
}
"켠 스위치에서 답과 행의 시각이 30분 다르다. 다시 띄우면 적은 시각이 없어 반영한다."


BLOCKED = {"취소가 나갔다": EMPTY, "다시 띄우고 취소했다": "cancel 6"}
"""스펙 09 「취소」의 대가: 같은 날에 번호와 값이 같은 다른 주문의 체결된 행을 읽으면
다시 띄우지 않아도 우리 취소가 나가지 않고 실패로 알려진다. 그 행 없이 다시 읽으면
나간다. 접수의 시각이 켜지면 표를 바꾸지 않아 처음부터 나간다(``SHOWN`` 의 6주)."""


@pytest.mark.parametrize("world", DATED)
async def test_one_flow_ends_as_counted_by_hand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world: str
) -> None:
    """날짜의 세계와 때마다, 스위치를 끈 것과 켠 것에서 걸음마다 손으로 센 값이다."""
    flows = [*product(STARTS, (0, 13), (False, True))]
    flows += [(start, 0.5, True) for start in STARTS] if world == PLAIN else []
    for at, (start, gap, switch) in enumerate(flows):
        street = Street(world, timedelta(hours=gap))
        found = await flow(tmp_path / f"{at}.db", monkeypatch, street, start, switch)
        shown = world == PLAIN or start == BEFORE
        late, foreign = (world == name for name in [*WORLDS][1:])
        want = SHOWN if shown else LATE if late else HIDDEN
        want = APART if gap == 0.5 else want
        if (shown and not switch) or (foreign and not shown):
            want = {**want, **BLOCKED}
        assert found == want, (world, start, gap, switch)
        assert (HELD in street.told) is not shown
        assert (NOTICE in street.told) is (gap == 0.5)
        assert "포지션 불일치" not in street.told
        blind = not shown or gap == 0.5
        assert street.apart == ({REASON_SELF_SUBMITTED} if blind else set())


def test_the_spec_says_when_our_cancel_does_not_go_out() -> None:
    """``BLOCKED`` 의 짝이다."""
    spec = ROOT / "docs/specs/broker-adapter/09-kis-overseas-adapter.md"
    said = spec.read_text("utf-8")
    assert "다시 띄우지 않아도 그 행의 남은 수량이 표에 적힌다" in said
    assert "우리 주문의 취소가 나가지 않고 실패로 알려진다" in said
    assert "그 행 없이 우리 행을 다시 읽으면 다음 취소는 나간다" in said
    assert "접수의 시각이 켜지면 시각이 다른 행은 표를 바꾸지 않는다" in said


def test_the_live_account_is_still_shut() -> None:
    assert "kis-overseas" in VIRTUAL_ONLY_BROKER_TYPES
    assert KISOverseasAdapter.time_switch is False
