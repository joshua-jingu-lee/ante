"""미국 통장을 실전으로 여는 길이 모두 막혔고 푸는 자리가 하나임을 잠근다 (#3954).

- ``VIRTUAL_ONLY_BROKER_TYPES`` 의 값은 아래에 글자로 적은 셋이다. 실전을 여는 이슈는
  그 줄 하나를 고치고 이 파일의 기대를 함께 고친다. 그 이름을 뺄 만한 근거를 실제의
  기록이 세웠는지는 ``test_kis_overseas_proofs.py`` 의 잠금의 검사가 본다(#4031).
- 그 집합을 읽는 함수는 하나이고, 그 함수를 부르는 자리는 만들기와 조립의 둘이며,
  둘 다 검사가 행의 저장과 어댑터의 만들기보다 앞이다.
- 레지스트리를 거쳐 어댑터를 만드는 자리는 하나다. 어댑터의 클래스를 이름으로 바로
  만드는 자리는 ``cli/commands/broker.py`` 의 둘(국내와 mock)뿐이고, 해외의 클래스를
  가리키는 자리는 두 레지스트리를 채우는 함수뿐이다.
- 해외 어댑터를 가리키는 제품의 파일이 두 레지스트리뿐이라는 것은
  ``test_overseas_adapter_sites.py`` 가 잠근다.

막히는 자리의 테스트는 실제로 보내는 어댑터 위에서 돈다(#3963). 제품의 조립에서 나간
주문과 취소는 0이고, 시험에서만 집합의 이름을 빼면 1이다.

대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다. 이어 붙여 만든 이름과
``getattr`` 로 얻은 것은 보지 못한다.
"""

from __future__ import annotations

import ast
import itertools
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ante.account import service as service_module
from ante.account.errors import (
    AccountImmutableFieldError,
    InvalidBrokerTypeError,
)
from ante.account.models import TradingMode
from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES
from ante.account.readiness import ReadinessFlag
from ante.account.service import AccountService
from ante.broker.exceptions import BrokerError
from ante.broker.kis_overseas import KISOverseasAdapter
from ante.core import clock
from ante.core.database import Database
from ante.eventbus.bus import EventBus
from ante.eventbus.events import (
    NotificationEvent,
    OrderApprovedEvent,
    OrderCancelEvent,
    OrderCancelFailedEvent,
    OrderFailedEvent,
    OrderFilledEvent,
    OrderModifyEvent,
    OrderModifyRejectedEvent,
    OrderRejectedEvent,
    OrderSubmittedEvent,
)
from ante.gateway.gateway import APIGateway
from tests.conftest import ManualClock
from tests.unit._budget_overlap_rig import within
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
    ORDER_PATH,
)
from tests.unit.kis_overseas_orders import fill_row
from tests.unit.kis_overseas_replies import buyable_output
from tests.unit.kis_overseas_wire import Answer, Reply

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
SET = "VIRTUAL_ONLY_BROKER_TYPES"
CHECK = "_reject_virtual_only_broker_in_live"
PRESETS, SERVICE = "account/presets.py", "account/service.py"
CREATED, BUILT = (
    "AccountService._persist_account",
    "AccountService._build_broker_adapter",
)
NOON = datetime(2027, 1, 13, 17, tzinfo=UTC)


# ── 구조 ────────────────────────────────────────────────────────────────────


def _sources() -> dict[str, str]:
    return {
        str(path.relative_to(_SRC)): path.read_text(encoding="utf-8")
        for path in sorted(_SRC.rglob("*.py"))
    }


class _Uses(ast.NodeVisitor):
    """이름을 읽는 자리의 정의의 이름. 가져오기와 할당은 세지 않는다."""

    def __init__(self, name: str) -> None:
        self.name, self.scope = name, [""]
        self.found: list[str] = []

    def _enter(self, node: Any) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            self._enter(node)
        else:
            super().visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == self.name and isinstance(node.ctx, ast.Load):
            self.found.append(".".join(filter(None, self.scope)))

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == self.name:
            self.found.append(".".join(filter(None, self.scope)))
        self.generic_visit(node)

    def visit_alias(self, node: ast.alias) -> None:
        if node.name == self.name and node.asname:
            self.found.append(f"as {node.asname}")


def _readers(sources: dict[str, str], name: str) -> list[tuple[str, str]]:
    found = []
    for path, source in sources.items():
        if name in source:
            uses = _Uses(name)
            uses.visit(ast.parse(source))
            found += [(path, scope) for scope in uses.found]
    return sorted(found)


def _late(sources: dict[str, str]) -> list[str]:
    """검사보다 앞에서 저장하거나 어댑터의 클래스를 찾는 함수."""
    late = []
    tree = ast.parse(sources[SERVICE])
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        after = {
            "_persist_account": "self._db.execute",
            "_build_broker_adapter": "_BROKER_REGISTRY.get",
        }.get(node.name)
        if after is None:
            continue
        calls = {
            ast.unparse(call.func): call.lineno
            for call in reversed(list(ast.walk(node)))
            if isinstance(call, ast.Call)
        }
        if CHECK not in calls or calls[CHECK] > calls[after]:
            late.append(node.name)
    return late


CLASSES = (
    "_BROKER_REGISTRY",
    "BROKER_REGISTRY",
    "get_broker_class",
    "KISOverseasAdapter",
)
"증권사 어댑터의 클래스를 얻는 이름."
CLASS_SITES = {
    # 레지스트리를 거쳐 어댑터를 만드는 하나뿐인 자리
    (SERVICE, BUILT),
    # 표를 채운다
    (SERVICE, "_register_brokers"),
    ("broker/registry.py", "_build_registry"),
    # 만들지 않고 클래스나 이름만 읽는다
    ("broker/registry.py", "get_broker_class"),
    ("broker/registry.py", "InvalidBrokerTypeError.__init__"),
    ("broker/order_types.py", "account_order_types"),
    ("cli/commands/account.py", "_get_selectable_broker_types"),
}
"클래스를 얻는 이름을 읽는 자리의 닫힌 목록."


ADAPTERS = {
    "KISAdapter",
    "KISDomesticAdapter",
    "KISOverseasAdapter",
    "MockBrokerAdapter",
    "TestBrokerAdapter",
}
CLI = "cli/commands/broker.py"
DIRECT = {(CLI, "_get_broker", "KISAdapter"), (CLI, "_get_broker", "MockBrokerAdapter")}
"클래스의 이름을 바로 불러 어댑터를 만드는 자리. 계좌 ID 없이 부를 때의 갈래다."
OVERSEAS = {(SERVICE, "_register_brokers"), ("broker/registry.py", "_build_registry")}
"해외의 어댑터의 클래스를 읽거나 가져오는 자리."


class _Named(ast.NodeVisitor):
    """어댑터의 클래스를 부르거나 가져오는 자리를 감싼 정의의 이름과 함께 적는다."""

    def __init__(self) -> None:
        self.scope = ""
        self.made: set[tuple[str, str]] = set()
        self.taken: set[tuple[str, str]] = set()

    def visit(self, node: ast.AST) -> None:
        outer = self.scope
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            self.scope = node.name
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func).rpartition(".")[2]
            if name in ADAPTERS:
                self.made.add((self.scope, name))
        elif isinstance(node, ast.alias | ast.Name | ast.Attribute):
            name = ast.unparse(node).partition(" as ")[0].rpartition(".")[2]
            if name in ADAPTERS:
                self.taken.add((self.scope, name))
        self.generic_visit(node)
        self.scope = outer


def _named(sources: dict[str, str]) -> tuple[set[Any], set[Any]]:
    """바로 만드는 자리와, 해외의 클래스를 가리키는 자리."""
    made, overseas = set(), set()
    for path, source in sources.items():
        if not any(name in source for name in ADAPTERS):
            continue
        seen = _Named()
        seen.visit(ast.parse(source))
        made |= {(path, *site) for site in seen.made}
        overseas |= {
            (path, scope) for scope, name in seen.taken if name == "KISOverseasAdapter"
        }
    return made, overseas


def _built(sources: dict[str, str]) -> list[tuple[str, str]]:
    """표에서 꺼낸 클래스나 어댑터의 이름을 부르는 자리."""
    found = []
    for path, scope in {site for name in CLASSES for site in _readers(sources, name)}:
        name = scope.rpartition(".")[2]
        for node in ast.walk(ast.parse(sources[path])):
            if getattr(node, "name", None) != name:
                continue
            taken = {
                target.id
                for line in ast.walk(node)
                if isinstance(line, ast.Assign)
                and any(word in ast.unparse(line.value) for word in CLASSES)
                for target in line.targets
                if isinstance(target, ast.Name)
            } | {"KISOverseasAdapter"}
            found += [
                (path, scope)
                for call in ast.walk(node)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id in taken
            ]
    return found


def _problems(sources: dict[str, str]) -> list[str]:
    found = []
    if {s for name in CLASSES for s in _readers(sources, name)} != CLASS_SITES:
        found.append("클래스를 얻는 자리")
    if _built(sources) != [(SERVICE, BUILT)]:
        found.append("어댑터를 만드는 자리")
    direct, overseas = _named(sources)
    if direct != DIRECT:
        found.append("클래스를 바로 만드는 자리")
    if overseas != OVERSEAS:
        found.append("해외의 클래스를 가리키는 자리")
    if _readers(sources, SET) != [(SERVICE, CHECK)]:
        found.append("집합을 읽는 자리")
    if _readers(sources, CHECK) != [(SERVICE, BUILT), (SERVICE, CREATED)]:
        found.append("검사를 부르는 자리")
    if _late(sources):
        found.append("검사의 차례")
    return found


def test_the_set_is_the_written_three() -> None:
    assert VIRTUAL_ONLY_BROKER_TYPES == {"mock", "test", "kis-overseas"}
    assert service_module.VIRTUAL_ONLY_BROKER_TYPES is VIRTUAL_ONLY_BROKER_TYPES


def test_one_function_reads_the_set_and_two_places_call_it() -> None:
    assert _problems(_sources()) == []


@pytest.mark.parametrize(
    ("path", "old", "new", "expected"),
    [
        (
            SERVICE,
            "        _reject_virtual_only_broker_in_live(account)\n        broker_cls",
            "        broker_cls",
            {"검사를 부르는 자리", "검사의 차례"},
        ),
        (
            SERVICE,
            "        _reject_virtual_only_broker_in_live(account)\n"
            "        _reject_invalid_mock_prices",
            "        _reject_invalid_mock_prices",
            {"검사를 부르는 자리", "검사의 차례"},
        ),
        (
            "broker/order_types.py",
            "from ante.broker.registry import BROKER_REGISTRY\n",
            "from ante.broker.registry import BROKER_REGISTRY\n"
            "from ante.account.presets import VIRTUAL_ONLY_BROKER_TYPES as OPEN\n",
            {"집합을 읽는 자리"},
        ),
        (
            "gateway/gateway.py",
            "        return await self._account_service.get_broker(account_id)\n",
            "        if account_id in presets.VIRTUAL_ONLY_BROKER_TYPES:\n"
            "            return None\n"
            "        return await self._account_service.get_broker(account_id)\n",
            {"집합을 읽는 자리"},
        ),
    ],
    ids=["no-check-at-build", "no-check-at-create", "renamed-read", "second-read"],
)
def test_control_a_changed_source_is_seen(
    path: str, old: str, new: str, expected: set[str]
) -> None:
    sources = _sources()
    assert sources[path].count(old) == 1
    sources[path] = sources[path].replace(old, new)
    assert set(_problems(sources)) == expected


@pytest.mark.parametrize(
    ("path", "body", "expected"),
    [
        (
            SERVICE,
            "def _spare(kind: str, config: dict[str, Any]) -> Any:\n"
            "    cls = _BROKER_REGISTRY[kind]\n"
            "    return cls(config)\n",
            {"클래스를 얻는 자리", "어댑터를 만드는 자리"},
        ),
        (
            SERVICE,
            "def _spare(config: dict[str, Any]) -> Any:\n"
            "    from ante.broker.kis_overseas import KISOverseasAdapter\n"
            "    return KISOverseasAdapter(config)\n",
            {
                "클래스를 얻는 자리",
                "어댑터를 만드는 자리",
                "클래스를 바로 만드는 자리",
                "해외의 클래스를 가리키는 자리",
            },
        ),
        (
            SERVICE,
            "def _spare(config: dict[str, Any]) -> Any:\n"
            "    from ante.broker.kis import KISAdapter\n"
            "    return KISAdapter(config)\n",
            {"클래스를 바로 만드는 자리"},
        ),
        (
            "gateway/gateway.py",
            "def _spare(kind: str) -> Any:\n"
            "    return registry.get_broker_class(kind)\n",
            {"클래스를 얻는 자리"},
        ),
    ],
    ids=["from-the-table", "overseas-by-name", "domestic-by-name", "elsewhere"],
)
def test_control_another_assembly_is_seen(
    path: str, body: str, expected: set[str]
) -> None:
    sources = _sources()
    sources[path] += f"\n\n{body}"
    assert set(_problems(sources)) == expected


def test_control_the_overseas_class_in_the_command_is_seen() -> None:
    sources = _sources()
    for name in ("import KISAdapter", "= KISAdapter("):
        assert sources[CLI].count(name) == 1
        changed = name.replace("KISAdapter", "KISOverseasAdapter")
        sources[CLI] = sources[CLI].replace(name, changed)
    assert {"클래스를 바로 만드는 자리", "해외의 클래스를 가리키는 자리"} <= set(
        _problems(sources)
    )


def test_control_a_check_after_the_save_is_seen() -> None:
    sources = _sources()
    call = f"        {CHECK}(account)\n"
    head, middle, tail = sources[SERVICE].split(call)
    note = "        self._accounts[account.account_id] = account\n"
    assert middle.count(note) == 1
    sources[SERVICE] = head + middle.replace(note, call + note) + call + tail
    assert _problems(sources) == ["검사의 차례"]


# ── 막히는 자리 ─────────────────────────────────────────────────────────────


@pytest.fixture
async def accounts(tmp_path: Path) -> Any:
    db = Database(str(tmp_path / "accounts.db"))
    await db.connect()
    try:
        made = AccountService(db, EventBus())
        await made.initialize()
        yield made
    finally:
        await db.close()


@pytest.mark.parametrize("seed", [False, True], ids=["create", "seed"])
@pytest.mark.parametrize("named", [{}, {"trading_mode": "virtual"}])
async def test_a_live_account_is_not_made(
    accounts: AccountService, seed: bool, named: dict[str, Any]
) -> None:
    given = us_account(
        "us-stock", trading_mode=TradingMode.LIVE, broker_config=dict(named)
    )
    make = accounts._create_seed_account if seed else accounts.create
    with pytest.raises(InvalidBrokerTypeError, match="가상 전용") as caught:
        await make(given)
    assert caught.value.code == "ACCOUNT_INVALID_BROKER_TYPE"
    assert await accounts._db.fetch_all("SELECT * FROM accounts") == []


async def test_the_mode_and_the_type_do_not_change(accounts: AccountService) -> None:
    await accounts.create(us_account())
    for change in (
        {"trading_mode": TradingMode.LIVE},
        {"trading_mode": "live"},
        {"broker_type": "kis-domestic"},
    ):
        with pytest.raises(AccountImmutableFieldError):
            await accounts.update(US, **change)  # type: ignore[arg-type]
    await accounts.update(US, broker_config={"trading_mode": "live"})
    [row] = await accounts._db.fetch_all("SELECT * FROM accounts")
    assert (row["trading_mode"], row["broker_type"]) == ("virtual", "kis-overseas")


async def _open_order(made: Server, side: str) -> str:
    """증권사에 있는 것으로 적힌 주문 하나."""
    order_id = f"left-{side}"
    await made.services.order_tracker.open(
        order_id=order_id,
        account_id=US,
        bot_id=BOT,
        strategy_id=STRATEGY,
        broker_order_id=f"odno-{side}",
        symbol="AAPL",
        side=side,
        order_type="limit",
        ordered_qty=10.0,
        order_price=100.0,
        exchange="US",
        submitted_date="20270113",
    )
    return order_id


async def _pour(made: Server) -> list[Any]:
    """매수와 매도의 요청과 승인, 취소, 정정을 흘리고 나온 끝을 모은다."""
    ends: list[Any] = []
    known = {"account_id": US, "bot_id": BOT, "strategy_id": STRATEGY}
    for side in ("buy", "sell"):
        await made.bus.publish(made.request(side=side))
        await made.bus.publish(
            OrderApprovedEvent(
                **known,
                order_id=f"direct-{side}",
                symbol="AAPL",
                side=side,
                quantity=1.0,
                price=100.0,
                order_type="limit",
                exchange="US",
            )
        )
        left = await _open_order(made, side)
        await made.bus.publish(
            OrderModifyEvent(
                **known,
                order_id=left,
                symbol="AAPL",
                side=side,
                quantity=10.0,
                price=90.0,
            )
        )
        await made.bus.publish(OrderCancelEvent(**known, order_id=left, reason="시험"))
    ends += made.seen
    return ends


@pytest.mark.parametrize("named", [{}, {"trading_mode": "virtual"}])
async def test_a_row_edited_to_live_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: dict[str, Any]
) -> None:
    """손으로 고친 실전의 행. 조립이 거부되어 요청도 어댑터도 0이고 기동이 알린다."""
    told: list[NotificationEvent] = []
    publish = EventBus.publish

    async def noted(bus: EventBus, event: Any) -> None:
        if isinstance(event, NotificationEvent):
            told.append(event)
        await publish(bus, event)

    monkeypatch.setattr(EventBus, "publish", noted)
    given = us_account(
        trading_mode=TradingMode.LIVE, broker_config={"is_paper": False, **named}
    )
    with clock.use_clock(ManualClock(NOON)):
        async with server(tmp_path / "a.db", monkeypatch, given) as made:
            assert [n.title for n in told if US in n.message] == ["Broker 연결 실패"]
            await made.fund()
            ends = await within(_pour(made))
            with pytest.raises(InvalidBrokerTypeError):
                await made.services.account_service.get_broker(US)
            assert (made.net.sent, made.net.built) == ([], 0)
            kinds = {type(event) for event in ends} - {NotificationEvent}
            assert kinds == {
                OrderRejectedEvent,
                OrderFailedEvent,
                OrderCancelFailedEvent,
                OrderModifyRejectedEvent,
            }


@pytest.mark.parametrize(
    ("known", "named"),
    itertools.product([True, False], [{}, {"trading_mode": "live"}]),
)
async def test_a_virtual_account_sends_no_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
    named: dict[str, Any],
) -> None:
    """가상 실행기가 모르는 봇의 주문과, 추적에 남은 주문의 취소와 정정까지 본다."""
    given = us_account(broker_config={"is_paper": False, **named})
    with clock.use_clock(ManualClock(NOON)):
        async with server(tmp_path / "a.db", monkeypatch, given) as made:
            await made.fund()
            if not known:
                made.services.virtual_executor.unregister_bot(BOT)
            ends = await within(_pour(made))
            assert not [e for e in ends if isinstance(e, OrderSubmittedEvent)]
            assert bool([e for e in ends if isinstance(e, OrderFilledEvent)]) is known
            assert made.net.orders == []
            assert set(made.net.queries) <= {"token"}


@pytest.mark.parametrize("gated", [True, False])
async def test_control_the_gate_keeps_the_cancel_and_modify_from_the_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gated: bool
) -> None:
    """게이트웨이의 관문이 추적에 남은 주문의 취소와 정정을 막는다는 것의 대조.

    봇의 관문은 뗀다. 이 틀의 봇은 관리자의 목록에 없어 정정이 거기서도 막힌다.
    """
    asked: list[str] = []

    def noted(name: str) -> Any:
        async def refuse(*_: Any, **__: Any) -> Any:
            asked.append(name)
            raise BrokerError("시험")

        return refuse

    async def open_gate(*_: Any) -> bool:
        return False

    for name in ("cancel_order", "modify_order"):
        monkeypatch.setattr(KISOverseasAdapter, name, noted(name))
    if not gated:
        monkeypatch.setattr(APIGateway, "_skips_broker_submit", open_gate)
    monkeypatch.setattr(APIGateway, "_ask_bot_gate", lambda *_: None)
    with clock.use_clock(ManualClock(NOON)):
        async with server(tmp_path / "a.db", monkeypatch, us_account()) as made:
            await made.fund()
            ends = await within(_pour(made))
    assert asked == ([] if gated else ["modify_order", "cancel_order"] * 2)
    refused = [
        type(e)
        for e in ends
        if isinstance(e, OrderCancelFailedEvent | OrderModifyRejectedEvent)
    ]
    assert refused == [OrderModifyRejectedEvent, OrderCancelFailedEvent] * 2


# ── 삭제 ────────────────────────────────────────────────────────────────────


class _Keeping(dict[str, Any]):
    """꺼내도 남는 사전. 삭제가 어댑터를 버리지 않는 대조군이다."""

    def pop(self, key: str, *default: Any) -> Any:
        return self.get(key, *default)


@pytest.mark.parametrize("keeps", [False, True], ids=["product", "control"])
async def test_a_deleted_account_leaves_no_adapter(
    accounts: AccountService, monkeypatch: pytest.MonkeyPatch, keeps: bool
) -> None:
    """삭제된 계좌의 어댑터는 남지 않는다. 버리지 않게 바꾼 대조군에서는 남는다."""

    async def connect(_: Any) -> None:
        return None

    monkeypatch.setattr(KISOverseasAdapter, "connect", connect)
    await accounts.create(us_account())
    if keeps:
        accounts._brokers = _Keeping()
    made = await accounts.get_broker(US)
    assert isinstance(made, KISOverseasAdapter)
    await accounts.delete(US, deleted_by="시험")
    assert (await accounts.get_cached_broker(US) is made) is keeps


def _forgets(sources: dict[str, str], name: str) -> list[str]:
    """계좌마다의 사전에서 꺼내거나 비우는 메서드."""
    return [
        method.name
        for method in ast.walk(ast.parse(sources[SERVICE]))
        if isinstance(method, ast.AsyncFunctionDef | ast.FunctionDef)
        for node in ast.walk(method)
        if (
            isinstance(node, ast.Call)
            and ast.unparse(node.func)
            in {f"self.{name}.{way}" for way in ("pop", "popitem", "clear")}
        )
        or (isinstance(node, ast.Delete) and f"self.{name}[" in ast.unparse(node))
    ]


def test_the_account_and_its_adapter_are_forgotten_together() -> None:
    """계좌를 잊는 자리는 삭제 하나이고 어댑터도 거기서 버린다."""
    sources = _sources()
    assert _forgets(sources, "_accounts") == ["delete"]
    assert _forgets(sources, "_brokers") == ["delete"]
    line = "        self._brokers.pop(account_id, None)\n"
    assert sources[SERVICE].count(line) == 1
    kept = {**sources, SERVICE: sources[SERVICE].replace(line, "")}
    assert _forgets(kept, "_brokers") == []


# ── 잠금을 뗀 대조군 ────────────────────────────────────────────────────────


def _open_wire() -> dict[str, Answer]:
    """잔고와 주문까지 답하는 가짜 연결."""
    empty = {"rt_cd": "0", "output1": []}
    cash = {"rt_cd": "0", "output": buyable_output(ovrs_ord_psbl_amt="1000.00")}
    placed = {"rt_cd": "0", "output": {"ODNO": "0000000007"}}
    cancelled = {"rt_cd": "0", "output": {"ODNO": "0000000008"}}
    left = [fill_row(f"odno-{side}", ord_dt="20270113") for side in ("buy", "sell")]
    return {
        **replies(),
        f"{LIVE}{BALANCE_PATH}": Reply.of(empty, tr_cont="D"),
        f"{LIVE}{BUYABLE_PATH}": Reply.of(cash),
        f"{LIVE}{ORDER_PATH}": Reply.of(placed),
        f"{LIVE}{CANCEL_PATH}": Reply.of(cancelled),
        f"{LIVE}{FILLS_PATH}": Reply.of({"rt_cd": "0", "output": left}, tr_cont="D"),
    }


def _direct(side: str) -> OrderApprovedEvent:
    return OrderApprovedEvent(
        account_id=US,
        bot_id=BOT,
        strategy_id=STRATEGY,
        order_id=f"direct-{side}",
        symbol="AAPL",
        side=side,
        quantity=1.0,
        price=100.0,
        order_type="limit",
        exchange="US",
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("named", [True, False], ids=["product", "name-removed"])
async def test_only_the_set_keeps_the_order_of_a_live_row_from_the_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool, side: str
) -> None:
    """같은 실전의 행의 주문이 제품에서는 0, 시험에서 집합의 이름을 빼면 1이다.

    봇의 관문은 뗀다. 이 틀의 봇은 관리자의 목록에 없어 새 주문이 거기서도 막힌다.
    멈춘 시계에서는 요청의 창이 지나지 않아 그 기다림도 뗀다.
    """

    async def at_once(_: Any) -> None:
        return None

    monkeypatch.setattr(APIGateway, "_ask_bot_gate", lambda *_: None)
    monkeypatch.setattr(KISOverseasAdapter, "_rate_limit_wait", at_once)
    if not named:
        opened = VIRTUAL_ONLY_BROKER_TYPES - {"kis-overseas"}
        monkeypatch.setattr(service_module, SET, opened)
    given = us_account(trading_mode=TradingMode.LIVE)
    path = tmp_path / "a.db"
    with clock.use_clock(ManualClock(NOON)):
        async with server(path, monkeypatch, given, answers=_open_wire()) as made:
            for flag in ReadinessFlag:
                made.services.runtime_readiness.mark_ready(US, flag)
            await within(made.bus.publish(_direct(side)))
            sent = [f"POST {LIVE}{ORDER_PATH}"]
            assert made.net.orders == ([] if named else sent)
            submitted = [e.broker_order_id for e in made.of(OrderSubmittedEvent)]
            assert submitted == ([] if named else ["0000000007"])
            assert len(made.of(OrderFailedEvent)) == int(named)


@pytest.mark.parametrize("gated", [True, False])
async def test_the_gate_keeps_the_new_order_of_a_virtual_account_from_the_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gated: bool
) -> None:
    """가상 계좌의 새 주문은 게이트웨이의 두 자리를 모두 떼야 나간다."""

    async def opened(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(APIGateway, "_ask_bot_gate", lambda *_: None)
    if not gated:
        monkeypatch.setattr(APIGateway, "_skips_broker_submit", opened)
        monkeypatch.setattr(APIGateway, "_readiness_gate", opened)
    path = tmp_path / "a.db"
    with clock.use_clock(ManualClock(NOON)):
        async with server(
            path, monkeypatch, us_account(), answers=_open_wire()
        ) as made:
            for side in ("buy", "sell"):
                await within(made.bus.publish(_direct(side)))
            assert len(made.net.orders) == (0 if gated else 2)


async def _cancel_known(made: Server, side: str) -> list[str]:
    """어댑터가 목록에서 거래소를 아는 주문의 취소 하나와, 그것이 낸 요청."""
    left = await _open_order(made, side)
    try:
        broker = await made.services.account_service.get_broker(US)
    except InvalidBrokerTypeError:
        pass
    else:
        await within(broker.get_order_history())
        assert broker._known_order(f"odno-{side}").place.exchange == "NASD"
    given = {"account_id": US, "bot_id": BOT, "strategy_id": STRATEGY}
    await within(
        made.bus.publish(OrderCancelEvent(**given, order_id=left, reason="시험"))
    )
    return made.net.orders


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("named", [True, False], ids=["product", "name-removed"])
async def test_only_the_set_keeps_the_cancel_of_a_live_row_from_the_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool, side: str
) -> None:
    """실전의 행의 취소가 제품에서는 0, 시험에서 집합의 이름을 빼면 1이다."""

    async def at_once(_: Any) -> None:
        return None

    monkeypatch.setattr(KISOverseasAdapter, "_rate_limit_wait", at_once)
    if not named:
        opened = VIRTUAL_ONLY_BROKER_TYPES - {"kis-overseas"}
        monkeypatch.setattr(service_module, SET, opened)
    given = us_account(trading_mode=TradingMode.LIVE)
    path = tmp_path / "a.db"
    with clock.use_clock(ManualClock(NOON)):
        async with server(path, monkeypatch, given, answers=_open_wire()) as made:
            sent = await _cancel_known(made, side)
            assert sent == ([] if named else [f"POST {LIVE}{CANCEL_PATH}"])


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("gated", [True, False])
async def test_the_gate_keeps_the_cancel_of_a_virtual_account_from_the_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gated: bool, side: str
) -> None:
    """가상 계좌의 취소가 제품에서는 0, 시험에서 계좌 모드의 관문을 떼면 1이다."""

    async def opened(*_: Any, **__: Any) -> bool:
        return False

    if not gated:
        monkeypatch.setattr(APIGateway, "_skips_broker_submit", opened)
    path = tmp_path / "a.db"
    with clock.use_clock(ManualClock(NOON)):
        async with server(
            path, monkeypatch, us_account(), answers=_open_wire()
        ) as made:
            sent = await _cancel_known(made, side)
            assert sent == ([] if gated else [f"POST {LIVE}{CANCEL_PATH}"])
