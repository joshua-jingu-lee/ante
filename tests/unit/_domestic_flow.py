"""계좌의 시장과 하루가 닿는 길 전부를 제품의 배선 위에서 흘리는 틀 (#3953).

``flow`` 는 새 주문, 거부, 정정, 가상 체결이나 증권사의 체결, 취소, 만료, 보정,
일일 손실의 창을 지나 이벤트와 거래의 행과 추적의 행과 예산을 글로 준다.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
import zoneinfo
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC
from importlib import resources
from pathlib import Path
from typing import Any
from uuid import UUID

import ante.core.time as time_module
import ante.eventbus.events as events_module
import ante.main as main_module
from ante.account.models import Account, TradingMode
from ante.core import clock
from ante.eventbus.events import (
    Event,
    OrderCancelEvent,
    OrderModifyEvent,
    OrderRequestEvent,
)
from ante.rule.base import RuleContext
from tests.unit._account_day import ACCT, BOT, SEOUL, STRATEGY, Recorded, utc
from tests.unit._account_day_orders import Daemon, at, live, row
from tests.unit._async_test_utils import until

LONDON = "Europe/London"
OPENING = utc("2026-07-15T01:00")
"한국 시각으로 7월 15일(수) 10시."

_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CLOCK_COLUMNS = {"created_at", "updated_at", "published_at"}


def domestic(name: str) -> Account:
    """국내의 계좌. ``stale`` 은 세 값이 어긋난 채 저장된 실전 계좌다."""
    broker_type, mode = {
        "kis-live": ("kis-domestic", TradingMode.LIVE),
        "kis-stale": ("kis-domestic", TradingMode.LIVE),
        "kis-virtual": ("kis-domestic", TradingMode.VIRTUAL),
        "test": ("test", TradingMode.VIRTUAL),
        "mock": ("mock", TradingMode.VIRTUAL),
    }[name]
    given = live(ACCT, "kis-domestic")
    given.broker_type, given.trading_mode = broker_type, mode
    given.trading_hours_start = "09:00"
    if broker_type != "kis-domestic":
        given.exchange = "TEST"
    if name == "kis-stale":
        given.exchange, given.currency, given.timezone = "US", "USD", LONDON
        given.trading_hours_start, given.trading_hours_end = "00:00", "23:59"
    return given


DOMESTIC = ("kis-live", "kis-stale", "kis-virtual", "test", "mock")


class Tape:
    """버스에 나간 이벤트와 룰이 받은 문맥을 차례로 적는다."""

    def __init__(self, made: Daemon) -> None:
        self.made = made
        self.lines: list[str] = []
        self._ids: dict[str, str] = {}
        self.rule = Recorded()
        self.live = ACCT in made.services.fill_schedulers
        made.services.rule_engine_manager.get(ACCT).add_account_rule(self.rule)
        for kind in vars(events_module).values():
            if isinstance(kind, type) and issubclass(kind, Event):
                made.bus.subscribe(kind, self._see, priority=-2000)

    def _plain(self, text: str) -> str:
        return _ID.sub(
            lambda m: self._ids.setdefault(m[0], f"<{len(self._ids)}>"), text
        )

    def say(self, *words: Any) -> None:
        self.lines.append(self._plain(" ".join(map(str, words))))

    def _see(self, event: Event) -> None:
        given = {
            f.name: getattr(event, f.name)
            for f in dataclasses.fields(event)
            if f.name not in ("event_id", "timestamp")
        }
        if given.get("retry") is False:
            del given["retry"]  # 고정한 뒤에 생긴 칸(#3957) — 참이면 줄에 남아 드러난다
        self.say(type(event).__name__, json.dumps(given, default=str, sort_keys=True))

    def contexts(self, *, modify: bool = False) -> None:
        """룰이 받은 문맥 가운데 계좌에서 온 칸과 손익의 칸.

        표를 뜬 뒤에 생긴 칸(``LATER``)은 줄에 적지 않고 값을 여기서 본다.
        """
        for seen in self.rule.contexts:
            judged = self.live and seen.side == "buy" and not modify
            assert {name: getattr(seen, name) for name in LATER} == {
                "exposure_unavailable": NO_SYNC_YET if judged else ""
            }
            self.say("문맥", *(getattr(seen, name) for name in CONTEXT))
        self.rule.contexts.clear()

    async def table(self, name: str) -> None:
        for given in await self.made.services.db.fetch_all(
            f"SELECT * FROM {name} ORDER BY rowid"
        ):
            kept = {k: v for k, v in dict(given).items() if k not in _CLOCK_COLUMNS}
            self.say(name, json.dumps(kept, ensure_ascii=False, sort_keys=True))


# 고정 표는 고치기 전의 소스가 낸 글이라 뒤에 생긴 칸을 담을 수 없다 (#3955).
LATER = ("exposure_unavailable",)
NO_SYNC_YET = "no complete balance sync since startup"
"이 흐름은 잔고 동기화를 돌리지 않는다. 실전의 새 매수는 판정할 수 없는 때다."

CONTEXT = tuple(
    f.name
    for f in dataclasses.fields(RuleContext)
    if f.name not in ("bot_id", "account_id", "strategy_id", "metadata", *LATER)
)


def request(number: int, side: str, qty: float = 10.0, **more: Any) -> Any:
    return OrderRequestEvent(
        **{
            "event_id": UUID(int=number),
            "account_id": ACCT,
            "bot_id": BOT,
            "strategy_id": STRATEGY,
            "symbol": "000001",
            "side": side,
            "quantity": qty,
            "order_type": "limit",
            "price": 100.0,
            "exchange": "KRX",
            **more,
        }
    )


async def flow(made: Daemon, manual: Any) -> list[str]:
    """그 계좌 하나의 하루 반을 흘린다."""
    tape = Tape(made)
    is_live = ACCT in made.services.fill_schedulers
    if is_live:
        made.broker().rows = []
    else:
        made.services.virtual_executor.register_bot(BOT)

    async def order(number: int, side: str, **more: Any) -> str:
        tape.say(f"── 주문 {number} {side} {clock.now(UTC).isoformat()}")
        event = request(number, side, **more)
        await made.bus.publish(event)
        await made.services.fill_outbox_publisher.catch_up_once()
        tape.contexts()
        return str(event.event_id)

    async def poll() -> None:
        if is_live:
            tape.say("폴", await made.poll())

    async def polled_meanwhile() -> None:
        """시계를 건너뛰는 동안에도 폴은 돌았다. 적지 않는다."""
        if is_live:
            await made.scheduler()._poll_and_apply()

    async def modify(order_id: str, side: str) -> None:
        tape.say(f"── 정정 {side}")
        await made.bus.publish(
            OrderModifyEvent(
                account_id=ACCT,
                bot_id=BOT,
                strategy_id=STRATEGY,
                order_id=order_id,
                symbol="000001",
                side=side,
                quantity=10.0,
                price=90.0,
            )
        )
        tape.contexts(modify=True)

    async def cancel(order_id: str) -> None:
        tape.say("── 취소")
        await made.bus.publish(
            OrderCancelEvent(
                account_id=ACCT,
                order_id=order_id,
                bot_id=BOT,
                strategy_id=STRATEGY,
                reason="test",
            )
        )

    first = await order(1, "buy")
    await modify(first, "buy")
    if is_live:
        record = await made.read(first)
        made.broker().rows = [row(record, 4.0, record.submitted_date)]
        await poll()
        await modify(first, "buy")
        await cancel(first)
    second = await order(2, "sell", qty=2.0, price=90.0)
    await modify(second, "sell")
    if is_live:
        record = await made.read(second)
        made.broker().rows = [row(record, 2.0, record.submitted_date, price=90.0)]
        await poll()
    await order(4, "buy", qty=1e9)
    # 한국 시각으로 19시. 거래 시간의 밖이다
    at(manual, utc("2026-07-15T10:00"))
    await polled_meanwhile()
    await order(5, "buy")
    await order(6, "sell", qty=1.0)
    # 한국의 자정의 앞과 뒤. 뒤에서는 앞의 날의 주문이 만료되고 취소는 가지 않는다
    at(manual, utc("2026-07-15T14:59:59"))
    await poll()
    if is_live:
        made.refused.clear()
        resting = await made.submit()
        at(manual, utc("2026-07-15T15:00"))
        await cancel(resting.order_id)
        await poll()
    at(manual, utc("2026-07-16T02:00"))
    await polled_meanwhile()
    await order(7, "buy", qty=1.0)
    await made.services.trade_service.correct_position(
        BOT, "000001", 9.0, account_id=ACCT, reason="reconciliation"
    )
    await order(8, "sell", qty=1.0)
    await poll()
    for name in ("trades", "order_tracker", "positions", "position_history"):
        await tape.table(name)
    await tape.table("fill_outbox")
    tape.say("장부", (await made.books())["budget"])
    return tape.lines


async def settle_flow(
    made: Daemon, manual: Any, after_boot: Callable[[], None] = lambda: None
) -> list[str]:
    """실전 계좌의 폴, 체결의 반영, 취소, 정지, 대사, 만료. 룰은 지나지 않는다."""
    tape = Tape(made)
    after_boot()
    broker, services = made.broker(), made.services
    broker.rows = []

    async def poll() -> None:
        tape.say("폴", await made.poll())

    first = await made.submit()
    broker.rows = [row(first, 4.0, first.submitted_date)]
    await poll()
    await made.cancel(first)
    tape.say("── 계좌의 정지")
    await made.submit()
    await services.account_service.suspend(ACCT, reason="t", suspended_by="t")
    manager = services.bot_manager
    await until(
        lambda: not manager._settling and not manager._suspension_cleanups,
        "계좌의 정리",
    )
    await services.account_service.activate(ACCT, activated_by="t")
    tape.say("── 대사")
    tape.say(
        await main_module._build_reconciler(services).reconcile(
            BOT,
            [{"symbol": "000001", "quantity": 3.0, "avg_price": 100.0}],
            account_id=ACCT,
        )
    )
    at(manual, utc("2026-07-15T14:59:59"))
    resting = await made.submit()
    late = await made.submit()
    broker.rows = [row(late, 1.0, late.submitted_date)]
    at(manual, utc("2026-07-15T15:00"))
    await poll()
    broker.rows.append(row(resting, 0.0, resting.submitted_date))
    await poll()
    for name in ("trades", "order_tracker", "positions", "position_history"):
        await tape.table(name)
    tape.say("장부", (await made.books())["budget"])
    return tape.lines


# ── 시간대의 자료 ──


def zone_bytes(name: str) -> bytes:
    """온전한 시간대의 파일. 시스템의 것이고 없으면 ``tzdata`` 의 것이다."""
    for root in zoneinfo.TZPATH:
        if (path := Path(root, name)).is_file():
            return path.read_bytes()
    return Path(str(resources.files("tzdata").joinpath("zoneinfo", name))).read_bytes()


WHOLE = {name: zone_bytes(name) for name in (SEOUL, "America/New_York", LONDON)}
_SECOND = WHOLE[SEOUL].index(b"TZif", 4)
"둘째 머리의 자리."
MISSING, DENIED = "missing", "denied"
BROKEN_FORMS: dict[str, bytes | str] = {
    MISSING: MISSING,
    DENIED: DENIED,
    "empty": b"",
    "header only": WHOLE[SEOUL][:44],
    "cut in the second header": WHOLE[SEOUL][: _SECOND + 30],
    "cut before the footer": WHOLE[SEOUL][: WHOLE[SEOUL].rindex(b"\n", 0, -1)],
    "cut at the end": WHOLE[SEOUL][:-1],
    "another file": b"<!DOCTYPE html>" * 9,
}


@contextmanager
def zone_files(root: Path, broken: dict[str, bytes | str]) -> Iterator[None]:
    """시간대의 자료가 ``root`` 뿐이게 한다. ``broken`` 의 것은 그 꼴이다.

    읽은 시간대의 기억도 비우고, 끝나면 모두 되돌린다.
    """
    for name, whole in WHOLE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        form = broken.get(name, whole)
        path.unlink(missing_ok=True)
        if form == MISSING:
            continue
        path.write_bytes(whole if isinstance(form, str) else form)
        if form == DENIED:
            path.chmod(0)
    before = zoneinfo.TZPATH
    kept = {k: v for k, v in sys.modules.items() if k.split(".")[0] == "tzdata"}
    for name in kept:
        del sys.modules[name]
    sys.modules["tzdata"] = None  # type: ignore[assignment]
    zoneinfo.reset_tzpath(to=[str(root)])
    forget_zones()
    try:
        yield
    finally:
        zoneinfo.reset_tzpath(to=before)
        del sys.modules["tzdata"]
        sys.modules.update(kept)
        forget_zones()


def forget_zones() -> None:
    """프로세스가 기억하는 시간대와 한 번뿐인 경고를 비운다."""
    zoneinfo.ZoneInfo.clear_cache()
    getattr(time_module, "_zones", {}).clear()
    time_module._warn_unreadable_zone.cache_clear()
