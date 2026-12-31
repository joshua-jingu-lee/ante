"""계좌가 받는 주문 유형과 받지 않는 유형의 거부 (#3853)."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone, tzinfo
from types import SimpleNamespace
from typing import Any

import pytest

from ante.account.models import Account, AccountStatus, TradingMode
from ante.account.presets import BROKER_PRESETS
from ante.account.service import AccountService
from ante.broker.base import BrokerAdapter
from ante.broker.exceptions import BrokerError
from ante.broker.kis import KISDomesticAdapter
from ante.broker.mock import MockBrokerAdapter
from ante.broker.models import StopLimitTerms
from ante.broker.order_types import account_order_types
from ante.broker.registry import BROKER_REGISTRY
from ante.broker.test import TestBrokerAdapter
from ante.cli.commands.account import _resolve_credentials
from ante.contracts.cli_errors import AccountUnknownCredentialKeyError
from ante.core import clock
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    Event,
    NotificationEvent,
    OrderApprovedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
)
from ante.notification.base import NotificationAdapter, NotificationLevel
from ante.notification.service import NotificationService
from ante.rule import engine as engine_module
from tests.unit._async_test_utils import until
from tests.unit._order_type_chain import ACCT, BOT, PRICE, SYMBOL, Chain
from tests.unit._readiness_gate_helpers import make_account

LIVE = TradingMode.LIVE
VIRTUAL = TradingMode.VIRTUAL

type Build = Callable[[Account], Awaitable[Chain]]


def account(broker_type: str, mode: TradingMode, **config: Any) -> Account:
    return make_account(
        ACCT, broker_type=broker_type, trading_mode=mode, broker_config=config
    )


def adapter_taking(*types: str) -> type[BrokerAdapter]:
    """정한 유형만 받는다고 답하는 가짜 어댑터. 만들지 않고 정의만 읽는다."""

    class Fake(BrokerAdapter):
        @classmethod
        def accepted_order_types(
            cls, broker_config: Mapping[str, Any]
        ) -> frozenset[str]:
            return frozenset(types)

    return Fake


class NarrowedByConfig(BrokerAdapter):
    """설정이 좁히는 계좌는 지정가만, 그 밖에는 시장가도 받는 가짜 어댑터."""

    @classmethod
    def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> frozenset[str]:
        narrowed = {"limit"} if broker_config.get("narrow") else {"market", "limit"}
        return frozenset(narrowed)


class Echo:
    """집합이 아니면서 교집합에는 자기를 돌려주는 값."""

    def __and__(self, other: object) -> Echo:
        return self

    __rand__ = __and__


def adapter_answering(answer: Callable[[], Any]) -> type[BrokerAdapter]:
    """받는 유형을 물을 때마다 ``answer`` 를 부르는 가짜 어댑터."""

    class Fake(BrokerAdapter):
        @classmethod
        def accepted_order_types(cls, broker_config: Mapping[str, Any]) -> Any:
            return answer()

    return Fake


def broken_definition() -> Any:
    raise RuntimeError("정의의 가짜 실패")


NOT_ANSWERS: dict[str, Callable[[], Any]] = {
    "raises": broken_definition,
    "none": lambda: None,
    "false": lambda: False,
    "number": lambda: 7,
    "list": lambda: ["market", "limit"],
    "tuple": lambda: ("market", "limit"),
    "text": lambda: "market,limit",
    "dict": lambda: {"market": 1, "limit": 1},
    "echo": Echo,
}


@pytest.fixture
async def build(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Build]:
    monkeypatch.setitem(BROKER_REGISTRY, "limit-only", adapter_taking("limit"))
    monkeypatch.setitem(BROKER_REGISTRY, "narrowed", NarrowedByConfig)
    opened: list[tuple[Database, Chain]] = []

    async def _build(acct: Account) -> Chain:
        db = Database(str(tmp_path / f"chain{len(opened)}.db"))
        await db.connect()
        chain = Chain(db, acct)
        opened.append((db, chain))
        await chain.start()
        return chain

    try:
        yield _build
    finally:
        for db, chain in opened:
            try:
                chain.gateway.stop()
            finally:
                await db.close()


def approved(order_type: Any, side: str = "sell") -> OrderApprovedEvent:
    return OrderApprovedEvent(
        order_id="ord-1",
        account_id=ACCT,
        bot_id=BOT,
        strategy_id="st1",
        symbol=SYMBOL,
        side=side,
        quantity=1.0,
        order_type=order_type,
        price=PRICE,
        stop_price=PRICE,
        reserved_amount=0.0,
    )


@pytest.mark.parametrize("registered", [False, True])
async def test_the_virtual_executor_leaves_a_live_stop_limit_alone(
    build: Build, registered: bool
) -> None:
    """실전의 stop_limit은 실행기가 실패로 끝내지 않고 게이트웨이가 한 번 낸다."""
    chain = await build(account("kis-domestic", LIVE, is_paper=False))
    if registered:
        chain.executor.register_bot(BOT)

    await chain.bus.publish(approved("stop_limit"))

    assert chain.counts() == {"제출": 1}


TYPES: tuple[Any, ...] = ("market", "limit", "stop", "stop_limit", "LIMIT", None, [])

FILLED = {"검증": 1, "체결": 1}
PLACED = {"검증": 1, "제출": 1}
REFUSED = {"거부": 1, "알림": 1}

ACCOUNTS: dict[str, tuple[Account, list[dict[str, int]]]] = {
    "virtual-kis": (
        account("kis-domestic", VIRTUAL, is_paper=False),
        [FILLED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "virtual-test": (
        account("test", VIRTUAL),
        [FILLED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "virtual-mock": (
        account("mock", VIRTUAL),
        [FILLED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "kis-real": (
        account("kis-domestic", LIVE, is_paper=False),
        [PLACED, PLACED, REFUSED, PLACED, REFUSED, REFUSED, REFUSED],
    ),
    "kis-paper": (
        account("kis-domestic", LIVE, is_paper=True),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "kis-no-is-paper": (
        account("kis-domestic", LIVE),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "live-mock": (
        account("mock", LIVE),
        [PLACED, PLACED, REFUSED, PLACED, REFUSED, REFUSED, REFUSED],
    ),
    "live-test": (
        account("test", LIVE),
        [PLACED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "live-undefined": (
        account("nobody", LIVE),
        [REFUSED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "virtual-undefined": (
        account("nobody", VIRTUAL),
        [REFUSED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "virtual-limit-only": (
        account("limit-only", VIRTUAL),
        [REFUSED, FILLED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
    "live-limit-only": (
        account("limit-only", LIVE),
        [REFUSED, PLACED, REFUSED, REFUSED, REFUSED, REFUSED, REFUSED],
    ),
}

CELLS = [
    pytest.param(acct, kind, side, outcome, id=f"{name}-{kind}-{side}")
    for name, (acct, outcomes) in ACCOUNTS.items()
    for kind, outcome in zip(TYPES, outcomes, strict=True)
    for side in ("buy", "sell")
]


@pytest.mark.parametrize(("acct", "kind", "side", "outcome"), CELLS)
async def test_every_type_on_every_account(
    build: Build, acct: Account, kind: Any, side: str, outcome: dict[str, int]
) -> None:
    """받는 유형은 제 길의 끝까지 가고, 받지 않는 유형은 거부 하나와 알림 하나뿐이다.

    거부된 칸에는 예약, 체결, 제출이 없다. 매수의 예약은 체결과 제출의 칸뿐이다. 스탑의
    등록은 어느 칸에도 없고, 조건 가격은 stop_limit의 제출에만 실린다.
    """
    chain = await build(acct)

    await chain.ask(kind, side)

    reserves = side == "buy" and outcome in (FILLED, PLACED)
    assert chain.counts() == {**outcome, **({"예약": 1} if reserves else {})}
    for placed in chain.broker.placed:
        carried = {"stop_price": PRICE} if kind == "stop_limit" else {}
        assert {k: v for k, v in placed.items() if k == "stop_price"} == carried


# ── 계좌의 답 ──

READINGS = [
    pytest.param({"is_paper": True}, True, id="true"),
    pytest.param({"is_paper": False}, False, id="false"),
    pytest.param({}, True, id="missing"),
    pytest.param({"is_paper": None}, False, id="none"),
    pytest.param({"is_paper": 0}, False, id="zero"),
    pytest.param({"is_paper": "false"}, True, id="text-false"),
]
KIS_KEYS = {"app_key": "k", "app_secret": "s", "account_no": "1234567890"}


@pytest.mark.parametrize(("config", "paper"), READINGS)
def test_the_definition_reads_the_same_server_as_the_adapter(
    config: dict[str, Any], paper: bool
) -> None:
    adapter = KISDomesticAdapter({**KIS_KEYS, **config})
    server = "openapivts" if paper else "openapi."
    accepted = {"market", "limit"} if paper else {"market", "limit", "stop_limit"}

    assert server in adapter.base_url
    assert account_order_types("kis-domestic", config, LIVE) == accepted
    assert account_order_types("kis-domestic", config, VIRTUAL) == {"market", "limit"}


ABSENT = object()
PAPER_VALUES = (ABSENT, True, False, None, 0, 1, "", "false", "true")


@pytest.mark.parametrize("stored", PAPER_VALUES, ids=lambda v: f"config-{v!r:.8}")
@pytest.mark.parametrize("secret", PAPER_VALUES, ids=lambda v: f"credential-{v!r:.8}")
async def test_paper_kept_in_the_credentials_only_narrows_the_definition(
    tmp_path: Any, secret: Any, stored: Any
) -> None:
    """어댑터는 인증정보까지 합쳐 읽고 정의는 설정만 읽는다.

    답은 인증정보에만 거짓 값이 있을 때만 갈리고, 그때 정의는 모의투자로 읽어 덜
    받는다. 어댑터의 서버가 받지 않는 유형을 정의가 받는 칸은 없다.
    """
    saved = make_account(
        ACCT, broker_config={} if stored is ABSENT else {"is_paper": stored}
    )
    saved.credentials = {
        **KIS_KEYS,
        **({} if secret is ABSENT else {"is_paper": secret}),
    }
    db = Database(str(tmp_path / "accounts.db"))
    await db.connect()
    try:
        service = AccountService(db=db, eventbus=EventBus())
        await service.initialize()
        await service.create(saved)
        adapter = await service._build_broker_adapter(ACCT)
        read = await service.get(ACCT)
    finally:
        await db.close()

    accepted = account_order_types("kis-domestic", read.broker_config, LIVE)
    by_server = {"market", "limit"} | (
        {"stop_limit"} if "openapi." in adapter.base_url else set()
    )
    splits = stored is ABSENT and secret is not ABSENT and not secret

    assert (accepted != by_server) is splits
    assert accepted <= by_server
    if splits:
        assert accepted == {"market", "limit"}


def test_no_command_keeps_paper_in_the_credentials() -> None:
    """인증정보의 키는 프리셋의 필수 키뿐이고 그 안에 모의 여부가 없다."""
    keys = {k for p in BROKER_PRESETS.values() for k in p.required_credentials}
    assert keys and "is_paper" not in keys
    with pytest.raises(AccountUnknownCredentialKeyError):
        _resolve_credentials(
            fmt=None,  # type: ignore[arg-type]
            required_keys=sorted(keys),
            direct_pairs=("is_paper=false",),
            env_pairs=(),
            file_pairs=(),
        )


# ── 국내와 가짜 증권사의 답은 그대로다 (#3925) ──

KNOWN_TYPES = ("kis-domestic", "mock", "test")


def answer_before_3925(broker_type: str, config: object, mode: str) -> set[str]:
    """#3925 앞의 판정. 집합과 모의 여부를 손으로 적고 제품의 정의를 읽지 않는다."""
    if mode == "virtual" or broker_type == "test":
        return {"market", "limit"}
    if broker_type == "mock":
        return {"market", "limit", "stop_limit"}
    real = isinstance(config, dict) and not config.get("is_paper", "없으면 모의")
    return {"market", "limit"} | ({"stop_limit"} if real else set())


@pytest.mark.parametrize("mode", [LIVE, VIRTUAL])
@pytest.mark.parametrize("broker_type", KNOWN_TYPES)
def test_the_known_types_answer_as_before(broker_type: str, mode: TradingMode) -> None:
    configs: list[object] = [
        {} if value is ABSENT else {"is_paper": value} for value in PAPER_VALUES
    ]
    for config in [*configs, "is_paper=false"]:
        before = answer_before_3925(broker_type, config, mode)
        assert account_order_types(broker_type, config, mode) == before, config


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "real"])
@pytest.mark.parametrize("mode", [LIVE, VIRTUAL])
@pytest.mark.parametrize("broker_type", KNOWN_TYPES)
async def test_the_known_types_refuse_with_the_same_reason(
    build: Build, broker_type: str, mode: TradingMode, paper: bool
) -> None:
    """관문이 받는 유형에는 거부가 없고, 받지 않는 유형의 사유의 글이 그대로다."""
    chain = await build(account(broker_type, mode, is_paper=paper))
    takes = answer_before_3925(broker_type, {"is_paper": paper}, mode)
    listed = "limit, market" + (", stop_limit" if "stop_limit" in takes else "")
    refused = "Order type not accepted by this account"
    reasons = {
        "market": None,
        "limit": None,
        "stop": f"{refused}: 'stop' (accepted: {listed})",
        "stop_limit": None
        if "stop_limit" in takes
        else f"{refused}: 'stop_limit' (accepted: {listed})",
        "LIMIT": f"{refused}: 'LIMIT' (accepted: {listed})",
        None: f"Invalid order type: None (accepted: {listed})",
    }
    for kind, reason in reasons.items():
        for side in ("buy", "sell"):
            chain.seen[OrderRejectedEvent].clear()
            await chain.ask(kind, side)
            told = [e.reason for e in chain.seen[OrderRejectedEvent]]
            assert told == ([] if reason is None else [reason]), (kind, side)


@pytest.mark.parametrize("status", [AccountStatus.ACTIVE, AccountStatus.SUSPENDED])
@pytest.mark.parametrize("broker_type", KNOWN_TYPES)
async def test_the_executor_ends_the_known_types_as_before(
    build: Build, broker_type: str, status: AccountStatus
) -> None:
    """실행기는 유형을 계좌의 관문보다 먼저 본다. 정지된 계좌의 스탑도 유형의 사유다."""
    acct = account(broker_type, VIRTUAL, is_paper=False)
    acct.status = status
    chain = await build(acct)
    gate = [] if status == AccountStatus.ACTIVE else ["account_suspended"]
    for kind in TYPES:
        for side in ("buy", "sell"):
            chain.seen[OrderFailedEvent].clear()
            chain.seen[OrderFilledEvent].clear()
            await chain.bus.publish(approved(kind, side))
            taken = kind in ("market", "limit")
            ended = gate if taken else ["virtual_order_type_not_accepted"]
            failed = [e.error_message for e in chain.seen[OrderFailedEvent]]
            assert failed == ended, (kind, side)
            assert len(chain.seen[OrderFilledEvent]) == int(not ended), (kind, side)


# ── 가상 계좌의 답은 같은 타입의 실전 계좌의 답의 부분집합이다 (#3925) ──

VIRTUAL_ANSWERS: dict[tuple[str, ...], set[str]] = {
    (): set(),
    ("market",): {"market"},
    ("limit",): {"limit"},
    ("stop_limit",): set(),
    ("market", "limit"): {"market", "limit"},
    ("market", "stop_limit"): {"market"},
    ("limit", "stop_limit"): {"limit"},
    ("market", "limit", "stop_limit"): {"market", "limit"},
    ("limit", "stop", "loc"): {"limit"},
    ("stop", "loc"): set(),
}


@pytest.mark.parametrize(
    ("takes", "virtual_takes"),
    VIRTUAL_ANSWERS.items(),
    ids=["-".join(takes) or "none" for takes in VIRTUAL_ANSWERS],
)
def test_a_virtual_account_takes_only_what_the_live_one_takes(
    monkeypatch: pytest.MonkeyPatch, takes: tuple[str, ...], virtual_takes: set[str]
) -> None:
    monkeypatch.setitem(BROKER_REGISTRY, "fake", adapter_taking(*takes))

    assert account_order_types("fake", {}, LIVE) == set(takes)
    assert account_order_types("fake", {}, VIRTUAL) == virtual_takes


@pytest.mark.parametrize(
    ("config", "takes"),
    [({}, {"market", "limit"}), ({"narrow": True}, {"limit"})],
    ids=["wide", "narrow"],
)
def test_a_virtual_account_reads_the_same_config(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], takes: set[str]
) -> None:
    monkeypatch.setitem(BROKER_REGISTRY, "fake", NarrowedByConfig)

    assert account_order_types("fake", config, LIVE) == takes
    assert account_order_types("fake", config, VIRTUAL) == takes


@pytest.mark.parametrize("name", NOT_ANSWERS)
def test_a_definition_that_does_not_answer_is_an_error(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """고정된 집합으로 메우지 않는다. 가상 계좌는 집합이 아닌 답도 오류다."""
    monkeypatch.setitem(BROKER_REGISTRY, "fake", adapter_answering(NOT_ANSWERS[name]))
    if name == "raises":
        for mode in (LIVE, VIRTUAL):
            with pytest.raises(RuntimeError, match="정의의 가짜 실패"):
                account_order_types("fake", {}, mode)
        return
    with pytest.raises(TypeError, match="집합이 아님"):
        account_order_types("fake", {}, VIRTUAL)


@pytest.mark.parametrize("broker_type", [*BROKER_REGISTRY, "nobody"])
def test_no_type_takes_more_in_a_virtual_account(broker_type: str) -> None:
    for value in PAPER_VALUES:
        config = {} if value is ABSENT else {"is_paper": value}
        live = account_order_types(broker_type, config, LIVE)
        assert account_order_types(broker_type, config, VIRTUAL) <= live, config


@pytest.mark.parametrize("config", [None, "is_paper=false", [("is_paper", False)]])
def test_a_config_that_is_not_a_mapping_is_read_as_empty(config: object) -> None:
    assert account_order_types("kis-domestic", config, LIVE) == {"market", "limit"}


@pytest.mark.parametrize(
    ("build_adapter", "kind"),
    [
        *((MockBrokerAdapter, kind) for kind in ("stop", "LIMIT", None, [])),
        *(
            (TestBrokerAdapter, kind)
            for kind in ("stop", "stop_limit", "LIMIT", None, [])
        ),
    ],
)
async def test_the_fake_brokers_refuse_a_type_they_do_not_take(
    build_adapter: Callable[[dict[str, Any]], Any], kind: Any
) -> None:
    broker = build_adapter({})
    symbol = "000001"
    before = await broker.get_account_balance()

    with pytest.raises(BrokerError, match="지원하지 않는 주문 유형"):
        await broker.place_order(symbol, "buy", 1, kind, PRICE)

    assert await broker.get_account_balance() == before
    assert await broker.get_order_history() == []
    assert await broker.place_order(symbol, "buy", 1, "market")


async def test_the_engine_reads_the_config_of_a_fetched_account(build: Build) -> None:
    """계좌를 주입받지 않은 엔진도 조회한 계좌의 설정으로 답한다."""
    chain = await build(account("kis-domestic", LIVE, is_paper=False))
    chain.engine._account = None

    await chain.ask("stop_limit")

    assert chain.counts() == PLACED


# ── 거부의 사유와 알림 ──

TITLE = "받지 않는 주문 유형 — 주문을 내지 않음"
NOON = datetime(2026, 12, 28, 12, 0, tzinfo=timezone(timedelta(hours=9)))


class Fixed:
    """정한 시각만 답하는 시계."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def now(self, tz: tzinfo | None) -> datetime:
        return self.at.astimezone(tz)

    def monotonic(self) -> float:
        return clock.SystemClock().monotonic()


@pytest.fixture
def fixed() -> Iterator[Fixed]:
    with clock.use_clock(Fixed(NOON)) as made:
        yield made  # type: ignore[misc]


@pytest.fixture
async def virtual(fixed: Fixed, build: Build) -> Chain:
    return await build(account("kis-domestic", VIRTUAL))


@pytest.mark.parametrize(
    ("acct", "kind", "reason"),
    [
        (
            account("test", VIRTUAL),
            "stop",
            "Order type not accepted by this account: 'stop' (accepted: limit, market)",
        ),
        (
            account("kis-domestic", LIVE, is_paper=False),
            "LIMIT",
            "Order type not accepted by this account: 'LIMIT' "
            "(accepted: limit, market, stop_limit)",
        ),
        (
            account("nobody", LIVE),
            "market",
            "Order type not accepted by this account: 'market' (accepted: none)",
        ),
        (
            account("limit-only", VIRTUAL),
            "market",
            "Order type not accepted by this account: 'market' (accepted: limit)",
        ),
        (
            account("test", VIRTUAL),
            None,
            "Invalid order type: None (accepted: limit, market)",
        ),
    ],
)
async def test_the_reason_names_the_accepted_types(
    build: Build, acct: Account, kind: Any, reason: str
) -> None:
    chain = await build(acct)
    await chain.ask(kind)
    (rejected,) = chain.seen[OrderRejectedEvent]
    assert rejected.reason == reason


@pytest.mark.parametrize(
    ("side", "level", "label"), [("sell", "error", "매도"), ("buy", "warning", "매수")]
)
async def test_the_notice_names_the_order(
    virtual: Chain, side: str, level: str, label: str
) -> None:
    await virtual.ask("stop", side)

    (note,) = virtual.seen[NotificationEvent]
    assert (note.level, note.title, note.category) == (level, TITLE, "trade")
    assert note.message.splitlines() == [
        f"계좌 `{ACCT}` · 봇 `{BOT}`",
        f"{label} `{SYMBOL}` · 유형 `stop`",
        "받는 유형: `limit`, `market`",
        "같은 주문의 거부는 6시간 동안 다시 알리지 않습니다.",
    ]


@pytest.mark.parametrize("kind", ["", " ", "market ", "Market"])
@pytest.mark.parametrize("name", ["virtual-kis", "kis-real"])
async def test_a_blank_or_padded_type_is_not_read_as_market(
    build: Build, name: str, kind: str
) -> None:
    chain = await build(ACCOUNTS[name][0])
    await chain.ask(kind)
    assert chain.counts() == REFUSED


async def test_the_notice_keeps_its_shape_with_odd_values(virtual: Chain) -> None:
    """긴 값은 줄이고 백틱은 지워, 전송의 길이 제한과 서식을 깨지 않는다."""
    await virtual.ask("st`op" + "x" * 5000, symbol="0`05930")

    (note,) = virtual.seen[NotificationEvent]
    line = note.message.splitlines()[1]
    assert line == f"매도 `005930` · 유형 `{('stop' + 'x' * 5000)[:200]}…`"


@pytest.mark.parametrize("kind", ["stop", None, [], {"a": 1}])
async def test_the_same_order_is_told_once_and_rejected_every_time(
    virtual: Chain, kind: Any
) -> None:
    for _ in range(5):
        await virtual.ask(kind)
    assert virtual.counts() == {"거부": 5, "알림": 1}


@pytest.mark.parametrize(
    "other",
    [
        {"symbol": "000660"},
        {"bot_id": "bot2"},
        {"strategy_id": "st2"},
        {"side": "buy"},
        {"order_type": "stop_limit"},
    ],
    ids=lambda other: next(iter(other)),
)
async def test_each_part_of_the_order_is_told_on_its_own(
    virtual: Chain, other: dict[str, Any]
) -> None:
    """둘째 보유 종목의 손절이 거부된 것도 알린다. 앞의 것은 다시 알리지 않는다."""
    for _ in range(2):
        await virtual.ask("stop")
        await virtual.ask("stop", **other)
    assert virtual.counts() == {"거부": 4, "알림": 2}


async def test_the_same_order_is_told_again_after_six_hours(
    virtual: Chain, fixed: Fixed
) -> None:
    """다시 세는 것은 마지막 발행부터이고, 지난 기억은 지운다."""
    told = [1, 1, 2, 2, 3]
    minutes = [0, 359, 360, 719, 720]
    for at, notices in zip(minutes, told, strict=True):
        fixed.at = NOON + timedelta(minutes=at)
        if at == 0:
            await virtual.ask("stop", symbol="000660")
        await virtual.ask("stop")
        assert len(virtual.seen[NotificationEvent]) == notices + 1, at
    assert len(virtual.engine._refusals_told) == 1


async def test_refusals_through_the_night_are_told_in_the_daytime(
    virtual: Chain, fixed: Fixed
) -> None:
    """밤에 시작해 쉬지 않고 거부돼도 날마다 낮에 발행이 있다.

    무음 시간대가 자정을 덮으면 밤의 알림은 버려진다. 날이 바뀔 때마다 한 번이면
    그 한 번이 늘 밤에 나서 사람에게 가지 않는다.
    """
    start = NOON.replace(hour=23, minute=30)
    at: list[datetime] = []
    virtual.bus.subscribe(NotificationEvent, lambda _: at.append(fixed.at))
    for step in range(4 * 24 * 6):
        fixed.at = start + timedelta(minutes=10 * step)
        await virtual.ask("stop")

    gaps = {later - earlier for earlier, later in itertools.pairwise(at)}
    assert gaps == {timedelta(hours=6)}
    days = {(start + timedelta(days=n)).date() for n in range(1, 4)}
    assert {t.date() for t in at if 7 <= t.hour < 23} >= days


async def test_refusals_only_at_night_are_all_told_at_night(
    virtual: Chain, fixed: Fixed
) -> None:
    """알려진 한계: 엔진은 무음을 보지 않는다. 밤에만 거부되면 낮의 발행이 없다."""
    at: list[datetime] = []
    virtual.bus.subscribe(NotificationEvent, lambda _: at.append(fixed.at))
    nights = [NOON.replace(hour=2) + timedelta(days=n) for n in range(5)]
    for fixed.at in nights:
        await virtual.ask("stop")

    assert at == nights
    assert [t for t in at if 7 <= t.hour < 23] == []


async def test_a_clock_that_goes_back_does_not_silence_the_notice(
    virtual: Chain, fixed: Fixed
) -> None:
    await virtual.ask("stop")
    fixed.at = NOON - timedelta(days=2)
    await virtual.ask("stop")
    assert virtual.counts() == {"거부": 2, "알림": 2}
    await virtual.ask("stop")
    assert virtual.counts() == {"거부": 3, "알림": 2}


async def test_a_cancelled_notice_is_told_at_the_next_refusal(
    virtual: Chain, monkeypatch: pytest.MonkeyPatch
) -> None:
    """발행 도중 끊긴 알림은 알린 것으로 치지 않는다."""
    publish = virtual.bus.publish
    entered = asyncio.Event()

    async def stuck(event: Event) -> None:
        if isinstance(event, NotificationEvent):
            entered.set()
            await asyncio.Event().wait()
        await publish(event)

    with monkeypatch.context() as patch:
        patch.setattr(virtual.bus, "publish", stuck)
        work = asyncio.create_task(virtual.ask("stop"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
        finally:
            work.cancel()
            (ended,) = await asyncio.gather(work, return_exceptions=True)
    assert isinstance(ended, asyncio.CancelledError)
    assert virtual.counts() == {"거부": 1}

    await virtual.ask("stop")
    assert virtual.counts() == {"거부": 2, "알림": 1}


async def test_a_restarted_engine_tells_again_within_the_interval(
    fixed: Fixed, build: Build
) -> None:
    """알린 것의 기억은 엔진의 메모리뿐이라 재기동 뒤에는 간격 안에서도 다시 알린다."""
    for _ in range(2):
        chain = await build(account("kis-domestic", VIRTUAL))
        await chain.ask("stop")
        await chain.ask("stop")
        assert chain.counts() == {"거부": 2, "알림": 1}


@pytest.mark.parametrize("broken", ["build", "publish"])
async def test_a_failed_notice_leaves_one_rejection_and_is_tried_again(
    virtual: Chain, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    def fail(*_: Any) -> NotificationEvent:
        raise RuntimeError("알림의 가짜 실패")

    publish = virtual.bus.publish

    async def fail_notice(event: Event) -> None:
        if isinstance(event, NotificationEvent):
            fail()
        await publish(event)

    with monkeypatch.context() as patch:
        if broken == "build":
            patch.setattr(engine_module, "_order_type_refusal_notification", fail)
        else:
            patch.setattr(virtual.bus, "publish", fail_notice)
        await virtual.ask("stop")
    assert virtual.counts() == {"거부": 1}

    await virtual.ask("stop")
    await virtual.ask("stop")
    assert virtual.counts() == {"거부": 3, "알림": 1}


async def test_the_rejection_comes_before_the_notice(virtual: Chain) -> None:
    order: list[str] = []
    virtual.bus.subscribe(OrderRejectedEvent, lambda _: order.append("거부"))
    virtual.bus.subscribe(NotificationEvent, lambda _: order.append("알림"))
    await virtual.ask("stop")
    assert order == ["거부", "알림"]


PRICE_TITLE = "스톱지정가의 가격이 틀려 주문을 내지 않음 — 직접 확인 필요"
WRONG = (None, 0, -1.0, float("nan"), float("inf"), "100")


@pytest.fixture
async def real(fixed: Fixed, build: Build) -> Chain:
    return await build(account("kis-domestic", LIVE, is_paper=False))


@pytest.mark.parametrize(("side", "level"), [("sell", "error"), ("buy", "warning")])
@pytest.mark.parametrize("field", ["price", "stop_price"])
@pytest.mark.parametrize("value", WRONG, ids=repr)
async def test_a_stop_limit_with_a_wrong_price_is_told(
    real: Chain, side: str, level: str, field: str, value: Any
) -> None:
    for _ in range(3):
        await real.ask("stop_limit", side, **{field: value})

    assert real.counts() == {"거부": 3, "알림": 1}
    (note,) = real.seen[NotificationEvent]
    assert (note.level, note.title, note.category) == (level, PRICE_TITLE, "trade")
    reason = real.seen[OrderRejectedEvent][0].reason
    assert field in reason
    assert note.message.splitlines() == [
        f"계좌 `{ACCT}` · 봇 `{BOT}`",
        f"{'매도' if side == 'sell' else '매수'} `{SYMBOL}`",
        "지정가(`price`)와 조건 가격(`stop_price`)이 모두 있어야 합니다.",
        f"사유: `{reason}`",
        "같은 주문의 거부는 6시간 동안 다시 알리지 않습니다.",
    ]


@pytest.mark.parametrize(
    ("kind", "over"),
    [
        ("limit", {"price": None}),
        ("limit", {"price": 0}),
        ("limit", {"price": float("nan")}),
        ("market", {"stop_price": -1.0}),
        ("stop_limit", {"quantity": 0}),
        ("stop_limit", {"symbol": "bad"}),
    ],
)
async def test_the_other_wrong_values_stay_untold(
    real: Chain, kind: str, over: dict[str, Any]
) -> None:
    """받지 않는 유형이나 스톱지정가의 가격의 알림이 아니다. 매도만 따로 알린다."""
    await real.ask(kind, "buy", **over)
    assert real.counts() == {"거부": 1}
    await real.ask(kind, "sell", **over)
    assert real.counts() == {"거부": 2, "알림": 1}
    [note] = real.seen[NotificationEvent]
    assert note.title == "매도가 거부됨 — 직접 확인 필요"


async def test_a_wrong_price_is_told_again_after_the_interval_and_not_lost(
    real: Chain, fixed: Fixed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실패한 알림은 거부를 바꾸지 않고 다음에 다시, 성공한 뒤에는 6시간 뒤에 다시다."""

    def fail(*_: Any) -> NotificationEvent:
        raise RuntimeError("알림의 가짜 실패")

    with monkeypatch.context() as patch:
        patch.setattr(engine_module, "_stop_limit_price_notification", fail)
        await real.ask("stop_limit", price=None)
    assert real.counts() == {"거부": 1}
    told = {0: 1, 5: 1, 6: 2}
    for hours, notices in told.items():
        fixed.at = NOON + timedelta(hours=hours)
        await real.ask("stop_limit", price=None)
        assert real.counts()["알림"] == notices


async def test_another_reason_of_the_same_order_waits_for_the_interval(
    real: Chain, fixed: Fixed
) -> None:
    """지정가를 고친 뒤 조건 가격이 틀려도 6시간 안에는 둘째 알림이 없다."""
    await real.ask("stop_limit", price=None)
    await real.ask("stop_limit", stop_price=None)
    first, second = real.seen[OrderRejectedEvent]
    assert first.reason != second.reason
    assert real.counts() == {"거부": 2, "알림": 1}

    fixed.at = NOON + timedelta(hours=6)
    await real.ask("stop_limit", stop_price=None)
    assert real.counts() == {"거부": 3, "알림": 2}


async def test_an_unaccepted_stop_limit_is_told_by_its_type(virtual: Chain) -> None:
    """받지 않는 계좌에서는 가격이 없어도 유형의 거부와 그 알림이 먼저다."""
    await virtual.ask("stop_limit", price=None)
    (note,) = virtual.seen[NotificationEvent]
    assert note.title == TITLE


class Telegram(NotificationAdapter):
    """전송을 붙들 수 있는 가짜 텔레그램."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.started = asyncio.Event()
        self.titles: list[str] = []
        self.accepts = True

    async def send(self, level: NotificationLevel, message: str) -> bool:
        return True

    async def send_rich(
        self,
        level: NotificationLevel,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        self.started.set()
        await self.gate.wait()
        self.titles.append(title)
        return self.accepts


async def until_idle(service: NotificationService) -> None:
    """줄에 넣은 알림을 작업자가 모두 처리할 때까지 기다린다."""

    def idle() -> bool:
        return not (service._queue or service._critical) and _rested(
            service._drain_task
        )

    await until(idle, "알림 줄의 끝", seconds=5)


def _rested(task: asyncio.Task[None] | None) -> bool:
    return task is None or task.done()


async def test_a_stuck_notice_does_not_hold_the_next_order(virtual: Chain) -> None:
    """막힌 전송이 있는 동안에도 그 계좌의 청산 매도는 끝까지 간다."""
    telegram = Telegram()
    telegram.gate.clear()
    service = NotificationService(adapter=telegram, eventbus=virtual.bus)
    service.subscribe()
    try:
        await asyncio.wait_for(virtual.ask("stop"), 5)
        await asyncio.wait_for(telegram.started.wait(), 5)
        await asyncio.wait_for(virtual.ask("market"), 5)
        assert telegram.titles == []
        assert virtual.counts()["체결"] == 1
    finally:
        telegram.gate.set()
        await service.stop()


@pytest.mark.parametrize(
    ("muted", "sent"),
    [
        ({}, [TITLE]),
        ({"min_level": NotificationLevel.CRITICAL}, []),
        ({"quiet_start": time(11, 0), "quiet_end": time(13, 0)}, []),
        ({"telegram_enabled": False}, []),
    ],
    ids=["control", "min-level", "quiet-hours", "telegram-off"],
)
async def test_a_dropped_notice_waits_for_the_next_interval(
    virtual: Chain, fixed: Fixed, muted: dict[str, Any], sent: list[str]
) -> None:
    """알려진 한계: 보내지 않고 버린 알림은 6시간 뒤의 거부까지 다시 발행되지 않는다."""
    telegram = Telegram()
    service = NotificationService(
        adapter=telegram, eventbus=virtual.bus, dedup_window=0, **muted
    )
    service.subscribe()
    try:
        await virtual.ask("stop")
        await virtual.ask("stop")
        await until_idle(service)
        assert telegram.titles == sent
        assert virtual.counts() == {"거부": 2, "알림": 1}
        fixed.at = NOON + timedelta(hours=6)
        await virtual.ask("stop")
        assert virtual.counts() == {"거부": 3, "알림": 2}
    finally:
        await service.stop()


async def test_a_notice_that_failed_to_send_waits_for_the_next_interval(
    virtual: Chain, fixed: Fixed
) -> None:
    """알려진 한계: 전송의 실패는 규칙 엔진이 모른다."""
    telegram = Telegram()
    telegram.accepts = False
    service = NotificationService(
        adapter=telegram, eventbus=virtual.bus, dedup_window=0
    )
    service.subscribe()
    try:
        for hours, tries in ((0, 1), (5, 1), (6, 2)):
            fixed.at = NOON + timedelta(hours=hours)
            await virtual.ask("stop")
            await until_idle(service)
            assert len(telegram.titles) == tries
    finally:
        await service.stop()


# ── 가상 실행기의 계좌 조회가 실패할 때 ──


async def _executor_without_account(build: Build) -> Chain:
    """실행기에 잘못 남은 실전 봇이고, 실행기의 계좌 조회만 실패하는 길."""
    chain = await build(account("kis-domestic", LIVE, is_paper=False))
    chain.executor.register_bot(BOT)

    async def down(_: str) -> Account:
        raise RuntimeError("계좌 조회의 가짜 실패")

    lookup: Any = SimpleNamespace(get=down)
    chain.executor._account_service = lookup
    return chain


@pytest.mark.parametrize("kind", ["market", "limit", "stop_limit"])
async def test_a_failed_lookup_ends_every_type_at_the_account_gate(
    build: Build, kind: str
) -> None:
    """실행기의 실패 하나와 계좌 관문의 알림 하나이고, 게이트웨이는 내지 않는다."""
    chain = await _executor_without_account(build)

    await chain.bus.publish(approved(kind))

    assert chain.counts() == {"실패": 1, "알림": 1}
    (failed,) = chain.seen[OrderFailedEvent]
    assert failed.error_code == "account_status_unavailable"


async def test_a_confirmed_virtual_account_refuses_the_type(build: Build) -> None:
    """가상으로 확인한 계좌에서는 유형의 사유로 끝나고 알림이 없다."""
    chain = await build(account("kis-domestic", VIRTUAL))
    await chain.bus.publish(approved("stop_limit"))
    assert chain.counts() == {"실패": 1}
    (failed,) = chain.seen[OrderFailedEvent]
    assert failed.error_message == "virtual_order_type_not_accepted"


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize(
    ("broker_type", "kind", "outcome"),
    [
        ("limit-only", "market", {"실패": 1}),
        ("limit-only", "limit", {"체결": 1}),
        ("nobody", "market", {"실패": 1}),
        ("nobody", "limit", {"실패": 1}),
    ],
)
async def test_the_executor_refuses_what_the_account_does_not_take(
    build: Build, broker_type: str, kind: str, side: str, outcome: dict[str, int]
) -> None:
    """규칙 엔진을 거치지 않은 승인도 실행기가 같은 정의로 끝낸다."""
    chain = await build(account(broker_type, VIRTUAL))

    await chain.bus.publish(approved(kind, side))

    assert chain.counts() == outcome
    assert {e.error_message for e in chain.seen[OrderFailedEvent]} <= {
        "virtual_order_type_not_accepted"
    }


async def test_the_executor_reads_the_config_of_the_account(build: Build) -> None:
    chain = await build(account("narrowed", VIRTUAL, narrow=True))

    await chain.bus.publish(approved("market"))
    assert chain.counts() == {"실패": 1}
    await chain.bus.publish(approved("limit"))
    assert chain.counts() == {"실패": 1, "체결": 1}


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("kind", ["market", "limit"])
@pytest.mark.parametrize("name", NOT_ANSWERS)
async def test_an_order_ends_when_the_executor_cannot_read_the_types(
    build: Build, monkeypatch: pytest.MonkeyPatch, name: str, kind: str, side: str
) -> None:
    """규칙 엔진이 읽은 뒤에 정의가 답하지 못해도 실패와 알림이 있고 예약이 풀린다."""
    chain = await build(account("limit-only", VIRTUAL))
    answers = [lambda: frozenset({"market", "limit"}), NOT_ANSWERS[name]]
    adapter = adapter_answering(lambda: answers.pop(0)())
    monkeypatch.setitem(BROKER_REGISTRY, "limit-only", adapter)

    await chain.ask(kind, side)

    assert answers == []
    reserved = {"예약": 1} if side == "buy" else {}
    assert chain.counts() == {"검증": 1, "실패": 1, "알림": 1, **reserved}
    (failed,) = chain.seen[OrderFailedEvent]
    assert failed.error_code == "account_not_ready"
    budget = chain.treasury.get_budget(BOT)
    assert budget is not None
    assert (budget.reserved, budget.available) == (0.0, 10_000_000.0)


@pytest.mark.parametrize("name", NOT_ANSWERS)
async def test_the_engine_refuses_when_it_cannot_read_the_types(
    build: Build, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    chain = await build(account("limit-only", VIRTUAL))
    adapter = adapter_answering(NOT_ANSWERS[name])
    monkeypatch.setitem(BROKER_REGISTRY, "limit-only", adapter)

    await chain.ask("market", "buy")

    assert chain.counts() == {"거부": 1}
    (rejected,) = chain.seen[OrderRejectedEvent]
    assert rejected.reason == "OrderRequest preflight error (see logs)"


@pytest.mark.parametrize("kind", TYPES, ids=repr)
async def test_an_account_without_a_type_ends_at_the_account_gate(
    build: Build, kind: Any
) -> None:
    """타입을 읽지 못한 계좌는 가상으로 확인한 것이 아니다. 유형을 보기 전에 끝낸다."""
    chain = await build(account("test", VIRTUAL))
    untyped: Any = replace(chain.account, broker_type=None)

    async def get(_: str) -> Account:
        return untyped

    lookup: Any = SimpleNamespace(get=get)
    chain.executor._account_service = lookup

    await chain.bus.publish(approved(kind))

    assert chain.counts() == {"실패": 1, "알림": 1}
    (failed,) = chain.seen[OrderFailedEvent]
    assert failed.error_code == "account_not_ready"


async def test_the_test_broker_ignores_the_terms_of_a_cancel() -> None:
    """``test`` 는 스톱지정가의 값을 받고 쓰지 않는다. 체결되지 않은 주문이 취소된다."""
    broker = TestBrokerAdapter({})
    order = await broker.place_order("000001", "buy", 1)
    broker._orders[order].status = "pending"
    terms = StopLimitTerms(limit_price=890.0, stop_price=900.0)

    assert await broker.cancel_order(order, stop_limit=terms)
    assert not await broker.cancel_order(order, stop_limit=terms)
