"""취소가 증권사로 나가는 자리와, 그 자리가 묻는 판정을 소스에서 잠근다 (#3933).

- 어댑터의 ``cancel_order`` 를 부르는 자리는 게이트웨이의 하나다.
- 그 앞에서 추적기의 ``is_past_day`` 를 묻고, 참이면 보내지 않고 오류로 끝난다.
- 판정은 동기 호출이다. 기다리는 자리는 기록의 조회, 계좌 모드의 관문(#3965), 한도,
  어댑터, 전송과, 번호를 모르는 주문에만 있는 번호의 물음(#3946)뿐이다.
"""

from __future__ import annotations

import ast

from tests.unit.contracts.test_order_type_definitions import (
    _changed,
    _nodes,
    _Site,
    _Sources,
    _sources,
)

GATEWAY = "gateway/gateway.py"
SEND = (GATEWAY, "APIGateway.cancel_order")
HANDLER = (GATEWAY, "APIGateway._on_order_cancel")
AWAITS = [
    "self._order_tracker.get(order_id)",
    "self._skips_broker_submit(account_id)",
    "self._ask_number(record)",
    "rate_limiter.acquire()",
    "self._get_broker(account_id)",
    "broker.cancel_order(record.broker_order_id, **terms)",
]


def senders(sources: _Sources) -> list[tuple[_Site, str]]:
    """``….cancel_order(…)`` 를 기다리는 자리와 부르는 것."""
    return [
        (site, ast.unparse(node.value.func))
        for site, node in _nodes(sources)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func).endswith("cancel_order")
    ]


def waits(sources: _Sources) -> list[str]:
    nodes = [
        node
        for site, node in _nodes({GATEWAY: sources[GATEWAY]})
        if site == SEND and isinstance(node, ast.Await)
    ]
    return [ast.unparse(n.value) for n in sorted(nodes, key=lambda n: n.lineno)]


def guarded(sources: _Sources) -> bool:
    """판정이 한 번이고, 참이면 오류로 끝나며, 전송과 한도의 앞인지."""
    inside = [n for site, n in _nodes({GATEWAY: sources[GATEWAY]}) if site == SEND]
    guards = [
        node
        for node in inside
        if isinstance(node, ast.If)
        and ast.unparse(node.test) == "self._order_tracker.is_past_day(record)"
        and isinstance(node.body[-1], ast.Raise)
    ]
    sends = [
        node.lineno
        for node in inside
        if isinstance(node, ast.Await) and "_order_tracker" not in ast.unparse(node)
    ]
    return len(guards) == 1 and guards[0].lineno < min(sends)


def test_a_cancel_leaves_through_one_place() -> None:
    assert senders(_sources()) == [
        (SEND, "broker.cancel_order"),
        (HANDLER, "self.cancel_order"),
    ]


def test_the_judgment_comes_first_and_waits_for_nothing() -> None:
    assert guarded(_sources())
    assert waits(_sources()) == AWAITS
    judges = [
        node
        for site, node in _nodes({"trade/order_tracker.py": _sources()[JUDGE_PATH]})
        if site == (JUDGE_PATH, "OrderTracker.is_past_day")
    ]
    assert judges
    assert not any(isinstance(node, ast.Await) for node in judges)


JUDGE_PATH = "trade/order_tracker.py"
_GUARD = "        if self._order_tracker.is_past_day(record):\n"


def test_control_a_removed_or_ignored_judgment_is_found() -> None:
    assert not guarded(_changed(GATEWAY, _GUARD, "        if False:\n"))
    path = "bot/manager.py"
    source = _sources()[path] + "\n\nasync def _other(broker: object) -> None:\n"
    changed = {**_sources(), path: source + "    await broker.cancel_order('1')\n"}
    assert ((path, "_other"), "broker.cancel_order") in senders(changed)
