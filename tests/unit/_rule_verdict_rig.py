"""규칙의 판정의 길을 실제 조립 위에서 보는 틀 (#3901).

봇, 규칙 엔진, 자금, 게이트웨이, 추적기와 이벤트 버스가 실제이고 증권사의 HTTP와
시계만 가짜다. 엔진이 읽는 자금과 거래의 조회만 0이 아닌 고정 값으로 바꾼다.

``marked_module`` 은 소스의 호출마다 표지를 단 사본을 만든다(``instrument`` 는
``rule/engine.py`` 의 것). 표지는 부른 자리를 적고, 고른 자리에서 예외를 낸다. 그래서
호출의 자리의 목록은 손으로 적지 않고 소스에서 나온다.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import functools
import inspect
import sys
import types
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import ante.rule.engine as engine_module
from ante.account.errors import AccountDeletedException
from ante.account.models import AccountStatus
from ante.core import clock
from ante.eventbus.events import (
    BotStopEvent,
    ConfigChangedEvent,
    Event,
    NotificationEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderRequestEvent,
    OrderValidatedEvent,
)
from ante.rule.base import (
    Rule,
    RuleAction,
    RuleContext,
    RuleEvaluation,
    RuleResult,
)
from tests.unit._async_test_utils import hooks_done
from tests.unit._stop_limit_rig import (
    ACCOUNT,
    BOT,
    LIMIT,
    LOT,
    SYMBOL,
    Desk,
    Hands,
    signal,
)

ENGINE_SOURCE = Path(engine_module.__file__)
STRATEGY = "s1"
NEW, MODIFY = "new", "modify"
MODIFY_PRICE = LIMIT - 10.0

NEW_ERROR = "OrderRequest preflight error (see logs)"
MODIFY_ERROR = "Rule evaluation error"

_ACTIONS = {
    RuleResult.PASS: RuleAction.LOG,
    RuleResult.WARN: RuleAction.LOG,
    RuleResult.REJECT: RuleAction.NOTIFY,
    RuleResult.BLOCK: RuleAction.STOP_BOT,
}


class InjectedError(Exception):
    """표지가 내는 예외."""


class ScriptedRule(Rule):
    """정한 결과를 내고 받은 문맥을 적는 룰."""

    def __init__(self, result: RuleResult, action: RuleAction | None = None) -> None:
        super().__init__(f"scripted-{result.value}", {"type": "test"})
        self.result = result
        self.action = action or _ACTIONS[result]
        self.seen: list[RuleContext] = []

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        self.seen.append(context)
        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=self.result,
            action=self.action,
            message=f"scripted {self.result.value}",
        )


@dataclass
class _Position:
    symbol: str
    quantity: float
    avg_entry_price: float
    updated_at: str = ""


@dataclass
class _Budget:
    allocated: float


SUMMARY, BUDGET, SNAPSHOT = "get_summary", "get_budget", "get_prev_day_snapshot"
POSITIONS, REALIZED = "get_positions", "get_realized_pnl"
COUNT, SYNCED, COVERAGE = (
    "count_filled_orders",
    "get_synced_price",
    "get_last_sync_coverage",
)


@dataclass
class Inputs:
    """엔진이 읽는 자금과 거래의 조회. ``fail`` 에 든 이름은 예외를 낸다."""

    fail: set[str] = field(default_factory=set)
    held: float = 3.0
    synced: tuple[float | None, str | None] = (950.0, None)
    updated_at: str = ""
    snapshot: Any = field(
        default_factory=lambda: {
            "snapshot_date": "2026-12-28",
            "total_asset": 4_000_000.0,
        }
    )
    realized: Any = -17.0

    def _asked(self, name: str) -> None:
        if name in self.fail:
            raise InjectedError(name)

    def get_summary(self) -> dict[str, float]:
        self._asked(SUMMARY)
        return {
            "total_profit_loss": 11.0,
            "total_evaluation": 5_000_000.0,
            "ante_eval_amount": 13.0,
        }

    def get_exposure_inputs(self) -> tuple[float, float, str]:
        summary = self.get_summary()
        return summary["ante_eval_amount"], summary["total_evaluation"], ""

    def get_budget(self, bot_id: str) -> _Budget:
        self._asked(BUDGET)
        return _Budget(1_000_000.0)

    async def get_prev_day_snapshot(self, before: str) -> Any:
        self._asked(SNAPSHOT)
        return self.snapshot

    def get_synced_price(self, symbol: str) -> tuple[float | None, str | None]:
        self._asked(SYNCED)
        return self.synced

    def get_last_sync_coverage(self) -> tuple[datetime, frozenset[str]]:
        self._asked(COVERAGE)
        return clock.now(UTC) - timedelta(hours=1), frozenset()

    async def get_positions(self, bot_id: str, **_: Any) -> list[_Position]:
        self._asked(POSITIONS)
        return [
            _Position(SYMBOL, self.held, 900.0),
            _Position("000660", 2.0, 900.0, self.updated_at),
        ]

    async def get_realized_pnl(self, **_: Any) -> Any:
        self._asked(REALIZED)
        return self.realized

    async def count_filled_orders(self, **_: Any) -> int:
        self._asked(COUNT)
        return 0


class _Accounts:
    """엔진의 계좌 조회. ``fail_from`` 번째부터 예외를 낸다(0이면 내지 않는다)."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.fail_from = 0
        self.asked = 0
        self.deleted = False

    async def get(self, account_id: str) -> Any:
        self.asked += 1
        if self.fail_from and self.asked >= self.fail_from:
            raise InjectedError("account")
        return await self._real.get(account_id)

    async def suspend(self, account_id: str, **_: Any) -> None:
        if self.deleted:
            raise AccountDeletedException(account_id)


@dataclass
class Seen:
    """이벤트 하나를 낸 뒤 관측한 것."""

    events: list[Event]
    updates: list[dict[str, Any]]
    sent: int
    order_id: str

    def of(self, kind: type[Event]) -> list[Any]:
        return [e for e in self.events if type(e) is kind]

    @property
    def validated(self) -> int:
        return len(self.of(OrderValidatedEvent))

    @property
    def reasons(self) -> list[str]:
        """새 주문과 정정의 거부의 사유."""
        kinds = (OrderRejectedEvent, OrderModifyRejectedEvent)
        return [e.reason for e in self.events if isinstance(e, kinds)]

    @property
    def outcome(self) -> tuple[int, int, list[str]]:
        """(승인, 증권사에 간 요청, 거부의 사유)."""
        return self.validated, self.sent, self.reasons

    def assert_addressed(self) -> None:
        """거부와 전략에 온 통보가 그 계좌, 봇, 주문의 것이다."""
        for event in self.events:
            if isinstance(event, OrderRejectedEvent | OrderModifyRejectedEvent):
                assert (event.account_id, event.bot_id, event.strategy_id) == (
                    ACCOUNT,
                    BOT,
                    STRATEGY,
                )
                assert event.order_id == self.order_id
        assert {u["order_id"] for u in self.updates} <= {self.order_id}

    def trace(self) -> list[str]:
        """이벤트의 종류와 내용(ID와 시각은 빼고)과 전략의 통보와 요청의 수."""
        lines = [_rendered(event) for event in self.events]
        lines += [
            "전략: " + _pairs({k: v for k, v in u.items() if k != "order_id"})
            for u in self.updates
        ]
        return [*lines, f"증권사: {self.sent}"]


_IDS = {"event_id", "timestamp", "order_id", "broker_order_id"}


def _pairs(values: dict[str, Any]) -> str:
    return " ".join(f"{k}={v!r}" for k, v in values.items() if v not in ("", None))


def _rendered(event: Event) -> str:
    values = {
        f.name: getattr(event, f.name)
        for f in dataclasses.fields(event)
        if f.name not in _IDS
    }
    if values.get("retry") is False:
        del values["retry"]  # 고정한 뒤에 생긴 칸(#3957) — 참이면 줄에 남아 드러난다
    return f"{type(event).__name__}: {_pairs(values)}"


class Bench:
    """판정의 한 칸을 되풀이해 보는 자리. 칸마다 룰과 조회를 처음으로 돌린다."""

    def __init__(self, desk: Desk) -> None:
        self.desk = desk
        self.engine: Any = desk.engine
        self.order_id = ""
        self._events: list[Event] = []
        self._before = 0
        self.scripted: ScriptedRule | None = None
        desk.bus.use(self._events.append)
        desk.bus._handlers.pop(BotStopEvent, None)
        self._ready = self.engine._runtime_readiness
        self.accounts = _Accounts(self.engine._account_service)
        self.reset()

    def reset(self) -> None:
        engine = self.engine
        self.inputs = Inputs()
        self.scripted = None
        engine._treasury = self.inputs
        engine._trade_service = self.inputs
        engine._account = self.desk.account
        engine._runtime_readiness = self._ready
        engine._rules_unavailable_cause = None
        engine._account_rules = []
        engine._strategy_rules = {}
        engine._market_price_inflight = {}
        engine._refusals_told._told.clear()
        engine._instrument_service = None
        engine._account_service = self.accounts
        self.desk.account.status = AccountStatus.ACTIVE
        self.accounts.fail_from = 0
        self.accounts.deleted = False

    def rule(
        self, result: RuleResult, action: RuleAction | None = None
    ) -> ScriptedRule:
        """계좌 룰 하나를 끼운다."""
        self.scripted = ScriptedRule(result, action)
        self.engine.add_account_rule(self.scripted)
        return self.scripted

    async def rest(self, side: str) -> None:
        """정정할 지정가 주문을 실제의 길로 걸어 둔다."""
        [self.order_id] = await self.desk.give(signal("limit", side))
        assert len(self.desk.exchange.placed) == 1

    def request(self, side: str, **over: Any) -> OrderRequestEvent:
        given: dict[str, Any] = {
            "account_id": ACCOUNT,
            "bot_id": BOT,
            "strategy_id": STRATEGY,
            "symbol": SYMBOL,
            "side": side,
            "quantity": LOT,
            "order_type": "limit",
            "price": LIMIT,
            "reason": "test",
            **over,
        }
        return OrderRequestEvent(**given)

    def modify(self, **over: Any) -> OrderModifyEvent:
        given: dict[str, Any] = {
            "account_id": ACCOUNT,
            "bot_id": BOT,
            "strategy_id": STRATEGY,
            "order_id": self.order_id,
            "price": MODIFY_PRICE,
            "reason": "test",
            **over,
        }
        return OrderModifyEvent(**given)

    async def _forget(self, order_id: str) -> None:
        """낸 주문을 추적 기록에서 지워 다음 칸의 호출의 차례가 같게 한다."""
        await self.desk.db.execute(
            "DELETE FROM order_tracker WHERE order_id = ?", (order_id,)
        )

    def so_far(self, event: Any) -> Seen:
        """이벤트를 낸 뒤 지금까지 나간 것."""
        order_id = (
            event.order_id
            if isinstance(event, OrderModifyEvent)
            else str(event.event_id)
        )
        return Seen(
            [e for e in self._events if e is not event],
            list(self.desk.script.updates),
            len(self.desk.exchange.sent) - self._before,
            order_id,
        )

    async def publish(self, event: Any) -> Seen:
        """이벤트 하나를 실제 버스에 내고, 그 뒤에 나간 것을 모은다.

        발행이 취소로 끝나도 모은 것은 ``last`` 에 남는다.
        """
        for placed in self.desk.exchange.orders.values():
            placed.open = True
        self.accounts.asked = 0
        self._events.clear()
        self.desk.script.updates.clear()
        self._before = len(self.desk.exchange.sent)
        try:
            await self.desk.bus.publish(event)
        finally:
            await hooks_done(self.desk.bot)
            self.last = self.so_far(event)
            if isinstance(event, OrderRequestEvent):
                await self._forget(self.last.order_id)
        return self.last


@asynccontextmanager
async def bench(path: Path) -> AsyncIterator[Bench]:
    """새 DB와 새 서비스들 위의 자리. 실패해도 봇과 DB를 닫는다."""
    from tests.conftest import ManualClock
    from tests.unit._stop_limit_rig import TEN

    hands = Hands(path)
    with clock.use_clock(ManualClock(TEN)):
        try:
            yield Bench(await hands.boot())
        finally:
            for desk in hands.opened:
                await desk.shut()


# ── 호출의 자리 ──


@dataclass(frozen=True)
class Site:
    """표지를 단 소스의 호출 하나. ``number`` 는 같은 함수의 같은 글의 차례다."""

    function: str
    call: str
    number: int = 0

    def __str__(self) -> str:
        return f"{self.function}: {self.call}#{self.number}"


class _Marker(ast.NodeTransformer):
    """함수 안의 호출 ``f(x)`` 를 ``(__at__(n), f(x))[1]`` 로 바꾼다."""

    def __init__(self) -> None:
        self.sites: list[Site] = []
        self._functions: list[str] = []
        self._counts: dict[tuple[str, str], int] = {}

    def visit(self, node: ast.AST) -> Any:
        """함수의 몸만 지금의 함수의 이름 아래에서 본다(데코레이터와 기본값은 뺀다)."""
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return super().visit(node)
        self._functions.append(node.name)
        node.body = [self.visit(statement) for statement in node.body]
        self._functions.pop()
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if not self._functions:
            return self.generic_visit(node)
        text = " ".join(ast.unparse(node).split())
        key = (self._functions[-1], text)
        number = self._counts.get(key, 0)
        self._counts[key] = number + 1
        mark = len(self.sites)
        self.sites.append(Site(*key, number))
        marked = ast.Tuple(
            [
                ast.Call(ast.Name("__at__", ast.Load()), [ast.Constant(mark)], []),
                self.generic_visit(node),  # type: ignore[list-item]
            ],
            ast.Load(),
        )
        return ast.Subscript(marked, ast.Constant(1), ast.Load())


class Marks:
    """지난 자리의 기록과, 예외를 낼 차례.

    ``hit`` 의 차례(그 이벤트에서 몇 번째로 부른 호출인가)로 고른다. 같은 자리를 여러
    번 부르면 부를 때마다 따로 고를 수 있다. ``aside`` 는 태스크의 밖(끝난 태스크의
    뒤처리)에서 부른 차례다.
    """

    def __init__(self, sites: tuple[Site, ...]) -> None:
        self.sites = sites
        self.hit: list[int] = []
        self.aside: set[int] = set()
        self.armed: int | None = None
        self.always: int | None = None
        self.error: type[BaseException] = InjectedError
        self.fired = False
        self.on_fire: Callable[[], None] = lambda: None

    def at(self, mark: int) -> None:
        turn = len(self.hit)
        self.hit.append(mark)
        if asyncio.current_task() is None:
            self.aside.add(turn)
        if turn == self.armed or mark == self.always:
            if not self.fired:
                self.on_fire()
            self.fired = True
            raise self.error(str(self.sites[mark]))

    def path(self) -> list[Site]:
        return [self.sites[mark] for mark in self.hit]

    @contextmanager
    def raising(
        self,
        turn: int | None = None,
        *,
        always: int | None = None,
        error: type[BaseException] = InjectedError,
    ) -> Iterator[None]:
        """블록 안의 ``turn`` 번째 호출(또는 그 자리의 호출 전부)이 예외를 낸다."""
        self.hit.clear()
        self.aside.clear()
        self.armed, self.always, self.error, self.fired = turn, always, error, False
        try:
            yield
        finally:
            self.armed = self.always = None


@functools.cache
def _marked_code(source: Path) -> tuple[types.CodeType, tuple[Site, ...]]:
    marker = _Marker()
    tree = marker.visit(ast.parse(source.read_text(encoding="utf-8")))
    code = compile(ast.fix_missing_locations(tree), str(source), "exec")
    return code, tuple(marker.sites)


def marked_module(source: Path, name: str) -> tuple[types.ModuleType, Marks]:
    """``source`` 의 호출마다 표지를 단 사본의 모듈과 그 표지."""
    code, sites = _marked_code(source)
    marks = Marks(sites)
    module = types.ModuleType(name)
    module.__dict__["__at__"] = marks.at
    sys.modules[module.__name__] = module
    exec(code, module.__dict__)  # noqa: S102
    return module, marks


def instrument(made: Bench) -> Marks:
    """그 엔진을 표지를 단 사본의 것으로 바꾸고 구독을 새로 건다."""
    module, marks = marked_module(ENGINE_SOURCE, "rule_engine_marked")
    engine, bus = made.engine, made.desk.bus
    for kind, handler in (
        (OrderRequestEvent, engine._on_order_request),
        (OrderModifyEvent, engine._on_order_modify),
        (ConfigChangedEvent, engine._on_config_changed),
    ):
        bus.unsubscribe(kind, handler)
    engine.__class__ = module.RuleEngine
    engine.start()
    assert inspect.iscoroutinefunction(engine._on_order_modify)
    marks.hit.clear()
    return marks


__all__ = [
    "ACCOUNT",
    "BOT",
    "Bench",
    "Marks",
    "NotificationEvent",
    "Site",
    "bench",
    "instrument",
    "marked_module",
]
