"""미국 통장의 계좌를 제품의 배선 위에서 흘리는 틀 (#3954).

``server`` 는 ``main`` 의 계좌와 거래와 게이트웨이의 조립을 부르고 ``_shutdown`` 으로
닫는다. 해외 어댑터는 실제이고 그 아래의 HTTP 세션만 가짜(``kis_overseas_wire``)다.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import aiohttp
import pytest

import ante.account.service as service_module
import ante.main as main_module
from ante.account.models import Account, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.config import Config, DynamicConfigService
from ante.core.database import Database
from ante.eventbus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderCancelFailedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderSubmittedEvent,
)
from ante.gateway.rate_limiter import RateLimitConfig
from ante.instrument import InstrumentService
from tests.unit._account_day_orders import Wire
from tests.unit.kis_overseas_adapter_kit import (
    LIVE,
    PAPER,
    PRICE_PATH,
    master_replies,
)
from tests.unit.kis_overseas_master import masters
from tests.unit.kis_overseas_replies import price_body
from tests.unit.kis_overseas_wire import Answer, FakeWire, Reply

US, BOT, STRATEGY = "us-main", "bot-us", "s-us"
NEW_YORK = "America/New_York"
KEYS = {"app_key": "fake-key", "app_secret": "fake-pw", "account_no": "1234567801"}
QUOTE = 210.5
BUY_RATE, SELL_RATE = 0.0025, 0.0025206
CLOSES = "18:00"
CASH = 1e9


def us_account(account_id: str = US, **more: Any) -> Account:
    """명령이 프리셋에서 채우는 것과 같고 두 율만 정해 넣은 계좌."""
    preset = BROKER_PRESETS["kis-overseas"]
    values: dict[str, Any] = {
        "account_id": account_id,
        "name": account_id,
        "exchange": preset.exchange,
        "currency": preset.currency,
        "timezone": preset.timezone,
        "trading_hours_start": preset.trading_hours_start,
        "trading_hours_end": preset.trading_hours_end,
        "trading_mode": TradingMode.VIRTUAL,
        "broker_type": "kis-overseas",
        "credentials": dict(KEYS),
        "broker_config": {"is_paper": False},
        "buy_commission_rate": Decimal(str(BUY_RATE)),
        "sell_commission_rate": Decimal(str(SELL_RATE)),
        "market_order_reserve_buffer_rate": preset.market_order_reserve_buffer_rate,
    }
    return Account(**{**values, **more})


def replies(**over: Answer) -> dict[str, Answer]:
    """토큰, 종목 파일 셋, 현재가의 답. ``token`` 과 ``price`` 를 바꿀 수 있다."""
    token = over.get("token", Reply.of({"access_token": "fake-token"}))
    price = over.get("price", Reply.of(price_body(last=str(QUOTE), rsym="DNASAAPL")))
    return {
        **{f"{base}/oauth2/tokenP": token for base in (LIVE, PAPER)},
        **master_replies(masters()),
        **{f"{base}{PRICE_PATH}": price for base in (LIVE, PAPER)},
    }


class Net:
    """해외 어댑터가 연 세션과 보낸 요청과 조립된 수."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, given: Mapping[str, Answer]):
        self.replies = dict(given)
        self.wires: list[FakeWire] = []
        self.built = 0
        build = KISOverseasAdapter.__init__

        def built(adapter: KISOverseasAdapter, *args: Any, **kwargs: Any) -> None:
            self.built += 1
            build(adapter, *args, **kwargs)

        monkeypatch.setattr(KISOverseasAdapter, "__init__", built)
        monkeypatch.setattr(aiohttp, "ClientSession", self._open)

    def _open(self, *_: Any, **__: Any) -> FakeWire:
        self.wires.append(FakeWire(self.replies))
        return self.wires[-1]

    @property
    def sent(self) -> list[str]:
        """보낸 차례의 ``방법 주소``."""
        return [
            f"{method} {url}" for wire in self.wires for method, url, _ in wire.calls
        ]

    @property
    def orders(self) -> list[str]:
        """주문, 취소, 정정. 토큰의 발급 밖의 모든 ``GET`` 아닌 요청이다."""
        return [
            line
            for line in self.sent
            if not line.startswith("GET ") and _name(line) != "token"
        ]

    @property
    def queries(self) -> list[str]:
        """나간 조회와 토큰의 이름. 주문은 들지 않는다."""
        return [_name(line) for line in self.sent if line not in self.orders]


def _name(line: str) -> str:
    """조회의 이름. 토큰과 종목 파일이 아니면 경로의 끝이다."""
    if line.endswith("/oauth2/tokenP"):
        return "token"
    return "master" if ".cod.zip" in line else line.rpartition("/")[2]


OUTCOMES = (
    OrderRejectedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderSubmittedEvent,
    OrderCancelFailedEvent,
    OrderModifyRejectedEvent,
    NotificationEvent,
)


class Server:
    def __init__(self, services: main_module.Services, net: Net) -> None:
        self.services, self.net = services, net
        assert services.eventbus is not None
        self.bus: EventBus = services.eventbus
        self.seen: list[Any] = []
        self.count = 0
        for kind in OUTCOMES:
            self.bus.subscribe(kind, self.seen.append, priority=-1000)

    def of(self, kind: type[Any]) -> list[Any]:
        return [event for event in self.seen if isinstance(event, kind)]

    def treasury(self, account_id: str = US) -> Any:
        return self.services.treasury_manager.get(account_id)

    async def fund(self, account_id: str = US, bot: str = BOT) -> None:
        treasury = self.treasury(account_id)
        treasury.set_bot_status_checker(lambda _: "stopped")
        await treasury.set_account_balance(CASH)
        await treasury.allocate(bot, CASH)
        self.services.virtual_executor.register_bot(bot)

    def request(self, **over: Any) -> OrderRequestEvent:
        self.count += 1
        return OrderRequestEvent(
            **{
                "event_id": UUID(int=self.count),
                "account_id": US,
                "bot_id": BOT,
                "strategy_id": STRATEGY,
                "symbol": "AAPL",
                "side": "buy",
                "quantity": 10,
                "order_type": "limit",
                "price": 100.0,
                "exchange": "US",
                **over,
            }
        )

    async def order(self, **over: Any) -> str:
        """주문 하나의 끝. 체결이면 ``filled``, 아니면 거부나 실패의 사유다."""
        self.seen.clear()
        await self.bus.publish(self.request(**over))
        filled = self.of(OrderFilledEvent)
        refused = [e.reason for e in self.of(OrderRejectedEvent)]
        failed = [e.error_message for e in self.of(OrderFailedEvent)]
        [end] = ["filled" for _ in filled] + refused + failed
        return str(end)

    async def rows(self, table: str) -> list[dict[str, Any]]:
        assert self.services.db is not None
        found = await self.services.db.fetch_all(
            f"SELECT * FROM {table} ORDER BY rowid"
        )
        return [dict(row) for row in found]

    def held(self, bot: str = BOT, account_id: str = US) -> tuple[float, float]:
        """그 봇의 예약과 쓴 돈."""
        budget = self.treasury(account_id).get_budget(bot)
        return budget.reserved, budget.spent


async def save_unchecked(db: Database, given: Account) -> None:
    """만들기의 검사를 지나지 않고 행을 넣는다(DB를 손으로 고친 것과 같다)."""
    from ante.account.crypto import encrypt_credentials

    await db.execute(
        "INSERT INTO accounts (account_id, name, exchange, currency, timezone, "
        "trading_hours_start, trading_hours_end, trading_mode, broker_type, "
        "credentials, broker_config, buy_commission_rate, sell_commission_rate, "
        "status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
        (
            *(given.account_id, given.name, given.exchange, given.currency),
            *(given.timezone, given.trading_hours_start, given.trading_hours_end),
            *(given.trading_mode.value, given.broker_type),
            *(encrypt_credentials(given.credentials), json.dumps(given.broker_config)),
            *(float(given.buy_commission_rate), float(given.sell_commission_rate)),
        ),
    )


@asynccontextmanager
async def server(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *given: Account,
    answers: Mapping[str, Answer] | None = None,
) -> AsyncIterator[Server]:
    """계좌를 넣고 서버의 조립을 띄운다. 국내의 증권사는 가짜 ``Wire`` 다."""
    service_module._register_brokers()
    monkeypatch.setitem(service_module._BROKER_REGISTRY, "kis-domestic", Wire)
    net = Net(monkeypatch, replies() if answers is None else answers)
    db = Database(str(path))
    await db.connect()
    services = main_module.Services(
        config=Config(static={}, secrets={}, config_dir=path.parent),
        db=db,
        eventbus=EventBus(),
        instrument_service=InstrumentService(db),
    )
    try:
        accounts = service_module.AccountService(db, EventBus())
        await accounts.initialize()
        for one in given:
            await save_unchecked(db, one)
        await services.instrument_service.initialize()
        services.dynamic_config = DynamicConfigService(db, services.eventbus)
        await services.dynamic_config.initialize()
        await main_module._init_account(services)
        made = Server(services, net)
        await main_module._init_trading(services)
        await main_module._init_gateway(services)
        # 멈춘 시계에서는 호출의 창이 지나지 않아 기다림이 끝나지 않는다
        services.api_gateway._default_rate_config = RateLimitConfig(1_000_000, 1)
        yield made
    finally:
        await main_module._shutdown(services)
        await db.close()
