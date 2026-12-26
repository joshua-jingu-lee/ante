"""스톱지정가가 증권사로만 나가고 스탑 관리자에 닿지 않음을 잠근다 (#3867).

- **등록**: ``StopOrderManager.register`` 를 꺼내는 자리가 없다. 부르거나 값으로 넘기는
  것, 관리자를 다른 이름에 담거나 클래스를 별명으로 들여와 꺼내는 것을 모두 센다.
- **제출**: 어댑터에 내는 도우미 ``_place`` 를 부르는 자리는 둘이고, 그 하나인
  ``submit_order`` 를 꺼내는 자리는 없다. 승인 이벤트는 자금만 만든다.
- **남는 길이 죽었다**: 실제 조립에서 스톱지정가의 승인을 흘려도 관리자의 활성 주문과
  스탑의 이벤트 셋이 0이다.

알려진 한계: 함수의 인자로 받은 관리자는 이름에 ``stop`` 이 들지 않으면 보지 못한다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

import pytest

from ante.eventbus.events import (
    OrderApprovedEvent,
    OrderSubmittedEvent,
    StopOrderExpiredEvent,
    StopOrderRegisteredEvent,
    StopOrderTriggeredEvent,
)
from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
    builders,
    direct_submits,
)
from tests.unit.test_main_wiring import (
    AssembleFn,
    _capture,
    _fund,
    _kis_account,
    _own_bot,
    assemble,
)

__all__ = ["assemble"]

MANAGER = "StopOrderManager"
GATEWAY = "gateway/gateway.py"


def _is_manager(node: ast.AST, names: set[str]) -> bool:
    """이름에 ``stop`` 이 들거나 관리자를 담은 이름인가."""
    text = str(getattr(node, "attr", getattr(node, "id", "")))
    return "stop" in text.lower() or text in names


def _aliases(tree: ast.AST) -> set[str]:
    """그 파일에서 관리자나 그 클래스를 담은 다른 이름."""
    names: set[str] = set()
    while True:
        found = set(names)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                found |= {a.asname or a.name for a in node.names if a.name == MANAGER}
            targets: list[ast.expr] = []
            value: ast.AST | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign | ast.NamedExpr):
                targets, value = [node.target], node.value
            if isinstance(value, ast.Call):
                value = value.func
            if value is not None and _is_manager(value, names):
                found |= {
                    str(getattr(t, "attr", getattr(t, "id", ""))) for t in targets
                }
        if found == names:
            return names
        names = found


def registrations(sources: _Sources) -> set[_Site]:
    """관리자의 ``register`` 를 부르거나 값으로 꺼내는 자리."""
    names = {path: _aliases(ast.parse(text)) for path, text in sources.items()}
    return {
        site
        for site, node in _nodes(sources)
        if _takes_register(node) and _is_manager(_owner(node), names[site[0]])
    }


def _takes_register(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == "register"
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "register"
    )


def _owner(node: ast.AST) -> ast.AST:
    return node.value if isinstance(node, ast.Attribute) else node.args[0]  # type: ignore[attr-defined]


def place_sites(sources: _Sources) -> list[_Site]:
    return sorted(
        site
        for site, node in _nodes(sources)
        if isinstance(node, ast.Attribute) and node.attr == "_place"
    )


def test_nobody_registers_a_stop() -> None:
    assert registrations(_sources()) == set()


def test_the_submits_and_the_approvals_stay_where_they_are() -> None:
    sources = _sources()
    assert place_sites(sources) == [
        (GATEWAY, "APIGateway._on_order_approved"),
        (GATEWAY, "APIGateway.submit_order"),
    ]
    assert direct_submits(sources) == set()
    assert {site for site in builders(sources, "OrderApprovedEvent")} == {
        ("treasury/treasury.py", "Treasury._approve")
    }


async def test_an_approved_stop_limit_leaves_the_old_way_empty(
    assemble: AssembleFn,
) -> None:
    """조립된 서버에서 증권사에 한 번 나가고 관리자에는 아무것도 없다."""
    asm = await assemble([_kis_account("live-a", is_paper=False)])
    s = asm.s
    await _own_bot(asm, "live-a")
    await _fund(s, "live-a", "bot-1")
    stops = (StopOrderRegisteredEvent, StopOrderTriggeredEvent, StopOrderExpiredEvent)
    cap = _capture(s, OrderSubmittedEvent, *stops)
    await s.eventbus.publish(
        OrderApprovedEvent(
            account_id="live-a",
            order_id="ord-1",
            bot_id="bot-1",
            strategy_id="strategy-1",
            symbol="005930",
            side="sell",
            quantity=1.0,
            order_type="stop_limit",
            price=94.0,
            stop_price=95.0,
        )
    )
    await s.stop_order_manager.on_price_update("005930", 90.0, account_id="live-a")
    await s.stop_order_manager.check_session_expiry()

    [submitted] = cap.of(OrderSubmittedEvent)
    assert (submitted.order_type, submitted.stop_price) == ("stop_limit", 95.0)
    [placed] = [p for b in asm.brokers["live-a"].built for p in b.placed]
    assert (placed["price"], placed["stop_price"]) == (94.0, 95.0)
    assert s.stop_order_manager.active_orders == []
    assert [e for kind in stops for e in cap.of(kind)] == []


# ── 대조군 ──

_LIVE = "bot/providers/live.py"


def _with(body: str) -> dict[str, str]:
    return {
        **_sources(),
        _LIVE: _sources()[_LIVE] + f"\n\nasync def _sneak(x):\n{body}",
    }


def _bodies() -> Iterator[tuple[str, bool]]:
    yield "    await x.stops.register(order_id='1')\n", True
    yield "    await x._stop_order_manager.register()\n", True
    yield "    held = x.stop_order_manager\n    await held.register()\n", True
    yield "    a = x.stops\n    b = a\n    await b.register()\n", True
    yield "    call = x.stops.register\n    await call()\n", True
    yield "    x.schedule(x.stops.register)\n", True
    yield "    await getattr(x.stops, 'register')()\n", True
    imported = "    from ante.gateway.stop_order import StopOrderManager"
    yield f"{imported} as Aka\n    await Aka.register(x)\n", True
    yield f"{imported} as Aka\n    m = Aka(x)\n    await m.register()\n", True
    yield "    await x.registry.register(1)\n", False


@pytest.mark.parametrize(("body", "seen"), _bodies())
def test_control_a_registration_is_found(body: str, seen: bool) -> None:
    assert registrations(_with(body)) == ({(_LIVE, "_sneak")} if seen else set())


def test_control_a_registration_in_the_gateway_is_found() -> None:
    line = "        if await self._skips_broker_submit(event):\n"
    back = "        await self._stop_order_manager.register(order_id=event.order_id)\n"
    changed = _changed(GATEWAY, line, back + line)
    assert registrations(changed) == {(GATEWAY, "APIGateway._on_order_approved")}


def test_control_a_third_submit_is_found() -> None:
    changed = _with("    await x._place(1)\n")
    assert (_LIVE, "_sneak") in place_sites(changed)
