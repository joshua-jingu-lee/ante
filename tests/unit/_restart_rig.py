"""서버를 끄고 다시 띄우는 틀 (#3945 PR 3c-1의 X4).

``main.main()`` 이 제 차례로 띄운다. 가짜는 증권사, 시계, 업데이트의 확인, 로그의
설정이고, 회복의 루프는 돌지 않아 회복은 몸이 부른다. 텔레그램과 IPC의 자리는 그때의
표지와 보유의 조회의 수만 적는다. ``_run`` 의 자리에서 테스트의 몸이 돌고
``_shutdown`` 이 끈다. 고치기 전의 소스에서도 돌아서 새 이름을 쓰지 않는다.

``fixtures/restart_rests_before.json`` 을 다시 뜨려면 고치기 전의 ``src/ante`` 를 두고
``PYTHONPATH=src:. python -m tests.unit._restart_rig <낼 파일>`` 을 쓴다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

import ante.account.service as service_module
import ante.core.log as core_log
import ante.db.migrations as migrations
import ante.main as main_module
import ante.update.checker as checker
from ante.bot.config import BotConfig
from ante.broker.exceptions import IncompleteListError
from ante.broker.kis import NAMELESS_FILLS
from ante.broker.mock import MockBrokerAdapter
from ante.core import clock
from ante.eventbus.events import (
    NotificationEvent,
    OrderApprovedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
    PositionMismatchEvent,
    ReconcileEvent,
)
from ante.rule.global_rules import TotalExposureLimitRule
from ante.rule.strategy_rules import PositionSizeRule
from ante.strategy import StrategyMeta
from ante.strategy.loader import StrategyLoader
from tests.conftest import ManualClock
from tests.unit._account_day import store
from tests.unit._account_day_orders import live
from tests.unit._stop_limit_rig import TEN

DOUBTED, PLAIN = "kr-a", "kr-b"
"까닭이 남는 계좌와 까닭이 없는 계좌."
SYMBOL, ELSEWHERE = "005930", "000660"
HELD = 10.0
"장부의 수량."
UNANSWERED, NAMELESS = "접수 여부를 모름", "번호 없는 체결"
HOLD, UNSEEN, UNREAD = "보류", "기동 뒤 못 읽음", "마지막 이력"
FAILED = "기동의 폴이 실패함"
WHYS = (UNANSWERED, NAMELESS, HOLD, UNSEEN, FAILED, UNREAD)
PENDING = "fills_unsettled: reconcile_pending"
HEARD = (NotificationEvent, PositionMismatchEvent, ReconcileEvent)

_SOURCE = """
from ante.strategy import Strategy, StrategyMeta


class Quiet(Strategy):
    meta = StrategyMeta(name="NAME", version="1.0.0", description="x", exchange="KRX")

    async def on_step(self, context):
        return []
"""

ODD: dict[str, dict[str, Any]] = {
    "종목의 칸이 없음": {"quantity": 1.0},
    "수량의 칸이 없음": {"symbol": SYMBOL},
    "종목이 글이 아님": {"symbol": None, "quantity": 1.0},
    "수량이 목록": {"symbol": SYMBOL, "quantity": []},
}

type Body = Callable[[main_module.Services], Awaitable[None]]


def bot_of(account_id: str, nth: int = 1) -> str:
    return f"bot-{account_id}-{nth}"


@dataclass
class Shop:
    """계좌 하나의 증권사의 사실. 서버를 다시 띄워도 남는다."""

    held: dict[str, float] = field(default_factory=lambda: {SYMBOL: HELD})
    rows: list[dict[str, Any]] = field(default_factory=list)
    history: str = ""
    holdings: str = ""
    during: Callable[[], Awaitable[None]] | None = None
    asked: Counter[str] = field(default_factory=Counter)


class Till(MockBrokerAdapter):
    """``Shop`` 을 읽는 증권사. 이력과 보유의 조회가 ``down`` 이면 실패하고 ``cut``
    이면 끝까지 오지 않고 ``nameless`` 면 번호 없는 체결만 있고 ``hung`` 이면
    답이 없고 ``ODD`` 의 것이면 행을 읽을 수 없다."""

    shops: dict[str, Shop]

    @property
    def shop(self) -> Shop:
        return self.shops[self.config["who"]]

    async def get_positions(self) -> list[dict[str, Any]]:
        return [
            {"symbol": s, "quantity": q, "avg_price": 1000.0, "current_price": 1000.0}
            for s, q in self.shop.held.items()
            if q
        ]

    async def get_account_positions(self) -> list[dict[str, Any]]:
        self.shop.asked["holdings"] += 1
        if self.shop.during is not None:
            during, self.shop.during = self.shop.during, None
            await during()
        return await self._answer(self.shop.holdings, await self.get_positions())

    async def _answer(self, how: str, rows: list[Any]) -> list[Any]:
        if how == "down":
            raise ConnectionError("fake")
        if how in ODD:
            return [ODD[how]]
        if how == "hung":
            await asyncio.Event().wait()
        if how in ("cut", "nameless"):
            lone = how == "nameless"
            query = NAMELESS_FILLS if lone else "q"
            error = IncompleteListError("fake", query=query, received=rows)
            error.whole_rows = True
            error.nameless = frozenset({SYMBOL} if lone else ())
            raise error
        return rows

    async def get_order_history(
        self, from_date: str | None = None, to_date: str | None = None
    ) -> list[dict[str, Any]]:
        self.shop.asked["history"] += 1
        rows = [dict(row) for row in self.shop.rows]
        return await self._answer(self.shop.history, rows)


@dataclass
class Restart:
    """끄고 켤 수 있는 서버 하나."""

    config_dir: Path
    monkeypatch: pytest.MonkeyPatch
    interval: float = 1800.0
    shops: dict[str, Shop] = field(default_factory=dict)
    before_restore: Body | None = None
    at: dict[str, dict[str, Any]] = field(default_factory=dict)
    heard: list[Any] = field(default_factory=list)

    async def up(self, body: Body) -> None:
        """서버를 띄우고 몸을 돌린 뒤 끈다."""
        self.at, self.heard = {}, []
        for shop in self.shops.values():
            shop.asked.clear()

        async def run(s: main_module.Services) -> None:
            self.note("up", s)
            try:
                await body(s)
            finally:
                await asyncio.wait_for(main_module._shutdown(s), 30)

        self.monkeypatch.setattr(main_module, "_run", run)
        await asyncio.wait_for(main_module.main(), 90)

    def note(self, when: str, s: main_module.Services) -> None:
        self.at[when] = {
            "marks": {
                (a, m.bot_id, m.symbol, m.reason)
                for a in self.shops
                for m in s.order_tracker.rests(a)
            },
            "asked": {a: shop.asked["holdings"] for a, shop in self.shops.items()},
            "bots": sorted((b["bot_id"], str(b["status"])) for b in listed(s)),
        }


def listed(s: main_module.Services) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = s.bot_manager.list_bots()
    return found


@contextmanager
def restart(path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Restart]:
    """빈 설정 디렉터리의 서버. 시계는 손으로 민다."""
    made = Restart(path / "cfg", monkeypatch)
    (made.config_dir / "strategies").mkdir(parents=True)
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(made.config_dir))
    monkeypatch.setattr(main_module, "_LEGACY_PID_FALLBACK", path / "legacy.pid")
    monkeypatch.setattr(core_log, "setup_logging", lambda config: None)
    service_module._register_brokers()
    monkeypatch.setitem(service_module._BROKER_REGISTRY, "kis-domestic", Till)
    monkeypatch.setattr(Till, "shops", made.shops, raising=False)

    async def unasked() -> None:
        return None

    monkeypatch.setattr(checker, "check_update_on_startup", unasked)
    real_migrations = migrations.run_migrations

    async def migrated(db: Any, data_path: Path) -> list[str]:
        """계좌의 행은 계좌 서비스가 읽기 앞에 있어야 한다."""
        applied = await real_migrations(db, data_path=data_path)
        await service_module.AccountService(db=db, eventbus=None).initialize()  # type: ignore[arg-type]
        have = {r["account_id"] for r in await db.fetch_all("SELECT * FROM accounts")}
        for account_id in sorted(made.shops.keys() - have):
            await store(db, live(account_id, who=account_id))
        return applied

    monkeypatch.setattr(migrations, "run_migrations", migrated)
    real_trading, real_restore = main_module._init_trading, main_module._restore_bots

    async def trading(s: main_module.Services) -> None:
        for kind in HEARD:
            assert s.eventbus is not None
            s.eventbus.subscribe(kind, made.heard.append, priority=-1000)
        await real_trading(s)

    async def restored(s: main_module.Services) -> None:
        if made.before_restore is not None:
            await made.before_restore(s)
        made.note("before", s)
        await real_restore(s)

    monkeypatch.setattr(main_module, "_start_readiness_self_healing", lambda *_: None)
    monkeypatch.setattr(main_module, "_init_trading", trading)
    monkeypatch.setattr(main_module, "_restore_bots", restored)
    for name in ("_init_telegram_receiver", "_init_ipc"):

        async def noted(s: main_module.Services, name: str = name) -> None:
            made.note(name, s)

        monkeypatch.setattr(main_module, name, noted)
    with clock.use_clock(ManualClock(TEN)):
        yield made


# ── 앞의 실행 ──


async def make_bot(
    made: Restart, s: main_module.Services, account_id: str, nth: int = 1
) -> None:
    treasury, bot_id = s.treasury_manager.get(account_id), bot_of(account_id, nth)
    source = made.config_dir / f"{bot_id}.py"
    source.write_text(_SOURCE.replace("NAME", bot_id), encoding="utf-8")
    meta = StrategyMeta(name=bot_id, version="1.0.0", description="x", exchange="KRX")
    strategy_id = (await s.strategy_registry.register(source, meta)).strategy_id
    await s.strategy_registry.adopt_via_approval(strategy_id)
    if nth == 1:
        await treasury.set_account_balance(10_000_000.0)
    await s.bot_manager.create_bot(
        config=BotConfig(bot_id=bot_id, strategy_id=strategy_id, account_id=account_id),
        strategy_cls=StrategyLoader.load(source),
        source_path=source,
    )
    await treasury.allocate(bot_id, 1_000_000.0)


async def put(s: main_module.Services, account_id: str) -> None:
    await s.trade_service.correct_position(
        bot_id=bot_of(account_id),
        symbol=SYMBOL,
        quantity=HELD,
        avg_price=1000.0,
        reason="test",
        account_id=account_id,
    )


async def book(s: main_module.Services, account_id: str) -> float:
    rows = await s.trade_service.get_positions(
        bot_of(account_id), account_id=account_id
    )
    return float(sum(p.quantity for p in rows if p.symbol == SYMBOL))


def _row(number: str, side: str, filled: float) -> dict[str, Any]:
    """이력의 행. 방향이 주문과 다르면 그 주문의 체결의 반영이 보류된다."""
    return {
        "order_id": number,
        "symbol": SYMBOL,
        "side": side,
        "quantity": 5.0,
        "filled_quantity": filled,
        "price": 1000.0,
        "timestamp": clock.now(UTC).strftime("%Y%m%d"),
        "original_order_id": "",
        "stop_price": None,
        "rejected_quantity": 0.0,
        "cancelled": False,
    }


async def leave(s: main_module.Services, shop: Shop, account_id: str, why: str) -> None:
    """끄기 앞에 그 까닭을 남긴다."""
    tracker, today = s.order_tracker, clock.now(UTC).strftime("%Y%m%d")
    if why == UNANSWERED:
        await tracker.record_submission(
            OrderApprovedEvent(
                account_id=account_id,
                order_id="lost",
                bot_id=bot_of(account_id),
                strategy_id="s1",
                symbol=SYMBOL,
                side="buy",
                quantity=5.0,
                price=1000.0,
                order_type="limit",
                exchange="KRX",
            )
        )
        await tracker.submissions.close("lost", alive=True, number=None)
        return
    if not why:
        return
    await tracker.open(
        order_id=f"known-{account_id}",
        account_id=account_id,
        bot_id=bot_of(account_id),
        strategy_id="s1",
        broker_order_id="0000001",
        symbol=SYMBOL,
        side="buy",
        order_type="limit",
        ordered_qty=5.0,
        submitted_date=today,
        submitted_at=clock.now(UTC).isoformat(),
        order_price=1000.0,
        exchange="KRX",
    )
    await tracker.mark_terminal(f"known-{account_id}", "cancelled")
    if why == HOLD:
        shop.rows.append(_row("0000001", "sell", 2.0))


async def settle(s: main_module.Services, shop: Shop, account_id: str) -> None:
    """까닭을 끝낸다: 모르던 주문은 끝나고, 이력은 온전하고 체결이 없다고 답한다."""
    shop.history = ""
    shop.rows = [_row("0000001", "buy", 0.0)]
    await s.order_tracker.submissions.end(["lost"], clock.now(UTC).isoformat())
    for held in s.order_tracker.held_fills(account_id):
        s.order_tracker.release_fill(held.record.order_id, held.unfit.key)
    await poll(s, account_id)
    account = await s.account_service.get(account_id)
    await main_module._self_healing_recover_account(s, account)


async def poll(s: main_module.Services, account_id: str) -> None:
    await s.fill_schedulers[account_id]._poll_and_apply()


# ── 매수 ──


async def judged(
    s: main_module.Services,
    account_id: str,
    side: str = "buy",
    limit: float = 1e9,
    *,
    nth: int = 1,
    whole: bool = False,
) -> str:
    """한도를 켠 봇의 주문 하나의 거부의 사유. 통과면 빈 글이다. ``whole`` 이면 계좌의
    합을 읽는 규칙이고, 아니면 그 봇과 종목만 읽는 규칙이다."""
    treasury = s.treasury_manager.get(account_id)
    broker = await s.account_service.get_broker(account_id)
    await treasury._do_sync(broker, s.position_history)
    engine = s.rule_engine_manager.get(account_id)
    engine._allow_unrecovered_buy_overlap_default = True
    engine.clear_rules()
    given = {"max_exposure_percent": 1.0, "max_exposure_amount": limit}
    engine.add_account_rule(
        TotalExposureLimitRule("r", given)
        if whole
        else PositionSizeRule("r", {"max_position_amount": limit})
    )
    seen: list[Any] = []

    class _Bus:
        async def publish(self, event: Any) -> None:
            seen.append(event)

    bus, engine._eventbus = engine._eventbus, _Bus()
    try:
        await engine._on_order_request(
            OrderRequestEvent(
                account_id=account_id,
                bot_id=bot_of(account_id, nth),
                strategy_id="s1",
                symbol=SYMBOL,
                side=side,
                quantity=1.0,
                price=1000.0,
                order_type="limit",
            )
        )
    finally:
        engine._eventbus = bus
    refused = [e.reason for e in seen if isinstance(e, OrderRejectedEvent)]
    assert refused or any(isinstance(e, OrderValidatedEvent) for e in seen), seen
    return "".join(refused)


# ── 표 ──

OUTSIDE = {"사람이 삼": 13.0, "사람이 팖": 7.0, "외부 없음": HELD}
"꺼진 동안의 외부의 매매 뒤의 증권사의 수량."
STARTED = ("도는 봇", "멈춘 봇")
CELLS = [
    " / ".join(cell)
    for cell in product((*WHYS, "까닭 없음"), OUTSIDE, STARTED)
    if cell[1:] in (("사람이 삼", "멈춘 봇"), *((o, "도는 봇") for o in OUTSIDE))
]
QUESTIONS = (("buy", 12_000.0), ("buy", 1e9), ("sell", 1e9))
"매수의 앞의 것은 사람이 산 뒤의 보유면 한도를 넘고, 뒤의 것은 어느 보유든 넘지 않는다."
UP, SETTLED, JUDGED = "띄운 뒤", "까닭이 끝난 뒤", "봇이 도는 대사의 뒤"
HISTORY = {UNSEEN: "cut", FAILED: "down", NAMELESS: "nameless"}
"다시 띄울 때의 이력의 조회."
SHORT = {
    "account_not_ready": "-",
    "exceed": "x",
    "held_fill": "H",
    "unseen_day": "S",
    "unowned_fill": "N",
    "unanswered_order": "A",
    "history_overdue": "R",
    "reconcile_pending": "M",
}
"판정의 글자. 통과는 o다."


async def letters(s: main_module.Services, account_id: str) -> str:
    found = ""
    for side, limit in QUESTIONS:
        reason = await judged(s, account_id, side, limit)
        found += "".join(c for word, c in SHORT.items() if word in reason) or "o"
        assert (found[-1] == "o") is (reason == ""), reason
    return found


async def down(made: Restart, why: str, actual: float) -> None:
    """앞의 실행: 두 계좌의 봇이 돌고, 한 계좌에 까닭을 남기고 꺼진다. 꺼진 동안 두
    계좌에서 사람이 매매한다."""
    made.shops.update({DOUBTED: Shop(), PLAIN: Shop()})

    async def body(s: main_module.Services) -> None:
        for account_id in made.shops:
            await make_bot(made, s, account_id)
            await put(s, account_id)
            await s.bot_manager.start_bot(bot_of(account_id))
        await leave(s, made.shops[DOUBTED], DOUBTED, why)

    await made.up(body)
    for shop in made.shops.values():
        shop.held = {SYMBOL: actual}
    made.shops[DOUBTED].history = HISTORY.get(why, "")

    async def unread(s: main_module.Services) -> None:
        made.shops[DOUBTED].history = "down"
        with pytest.raises(ConnectionError):
            await poll(s, DOUBTED)

    made.before_restore = unread if why == UNREAD else None


@contextmanager
def failures() -> Iterator[list[str]]:
    """그동안의 ERROR 로그의 첫 줄."""
    found: list[str] = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = lambda r: found.append(r.getMessage().splitlines()[0])  # type: ignore[method-assign]
    logging.getLogger().addHandler(handler)
    try:
        yield found
    finally:
        logging.getLogger().removeHandler(handler)


async def walked(made: Restart, cell: str) -> dict[str, Any]:
    """그 칸의 재기동 하나. 계좌마다 때마다의 판정과, 띄우는 동안의 조회와 이벤트다."""
    why, outside, started = cell.split(" / ")
    await down(made, why if why in WHYS else "", OUTSIDE[outside])
    seen: dict[str, Any] = {DOUBTED: {}, PLAIN: {}}
    booted: list[Any] = []

    async def look(s: main_module.Services, when: str) -> None:
        for account_id in (DOUBTED, PLAIN):
            found = seen[account_id]
            found[when] = [await letters(s, account_id), await book(s, account_id)]

    async def body(s: main_module.Services) -> None:
        booted.extend(made.heard)
        for account_id in (DOUBTED, PLAIN):
            if started == STARTED[0]:
                await s.bot_manager.start_bot(bot_of(account_id))
        await look(s, UP)
        await settle(s, made.shops[DOUBTED], DOUBTED)
        await look(s, SETTLED)
        for account_id in (DOUBTED, PLAIN):
            if started != STARTED[0]:
                await s.bot_manager.start_bot(bot_of(account_id))
            await s.reconcile_schedulers[account_id].run_once()
        await look(s, JUDGED)

    with failures() as failed:
        await made.up(body)
    seen["errors"] = failed
    for account_id in (DOUBTED, PLAIN):
        found = seen[account_id]
        found["asked"] = made.at["_init_ipc"]["asked"][account_id]
        found["said"] = [
            getattr(e, "title", "") or getattr(e, "reason", "")
            for e in booted
            if account_id in (e.account_id if hasattr(e, "account_id") else e.message)
        ]
    return seen


def _main(path: Path) -> None:
    logging.getLogger().addHandler(logging.NullHandler())
    os.environ["ANTE_DB_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    found: dict[str, Any] = {}
    for cell in CELLS:
        with (
            tempfile.TemporaryDirectory() as folder,
            pytest.MonkeyPatch.context() as patch,
            restart(Path(folder), patch) as made,
        ):
            found[cell] = asyncio.run(walked(made, cell))
    lines = [f"{json.dumps(c)}: {json.dumps(v)}" for c, v in found.items()]
    path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
