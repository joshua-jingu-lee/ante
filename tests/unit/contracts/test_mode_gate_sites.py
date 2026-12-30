"""어댑터에 닿는 세 요청이 같은 계좌 모드의 관문을 앞에서 묻는지 소스로 잠근다 (#3965).

- 어댑터의 ``place_order``, ``cancel_order``, ``modify_order`` 를 부르는 자리는
  ``SENDS`` 와 같다. 제출의 도우미를 부르는 자리가 하나라는 것은
  ``test_broker_departures.py`` 가 잠근다.
- 관문을 묻는 자리는 ``GATES`` 의 셋이다. 저마다 함수의 맨 바깥 문장이고, 참이면
  돌아가며, 번호의 물음과 한도와 어댑터와 정정의 적기의 앞이고 앞선 판정의 뒤다.
- 관문의 정의는 하나이고 계좌를 얻는 것만 기다린다. 게이트웨이에서 모드를 읽는 자리는
  관문과 제출의 직전 확인의 둘이다.

이름으로 본다. ``getattr`` 에 글자로 준 이름은 세지 않는다. 대조군은 실제 소스를 한 곳
바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast

import pytest

from tests.unit.contracts.test_broker_departures import (
    _GATEWAY,
    _awaits,
    _called,
    _changed,
    _Func,
    _function,
    _sources,
    _walk,
)

GATE = "_skips_broker_submit"
SENDS = {
    ("APIGateway._place", "place_order"),
    ("APIGateway.cancel_order", "cancel_order"),
    ("APIGateway._on_order_modify", "modify_order"),
}
GATES = {
    "APIGateway._on_order_approved": ("event.account_id", "_virtual_handled"),
    "APIGateway.cancel_order": ("account_id", "is_past_day(record)"),
    "APIGateway._on_order_modify": ("account_id", "record.order_price"),
}
"관문을 묻는 함수마다 넘기는 계좌와, 그 앞에 있어야 하는 판정의 글."
REACHES = {
    "_ask_number",
    "_begin_modify",
    "_get_broker",
    "_get_rate_limiter",
    "_place",
    "_prepare_submit",
    "cancel_order",
    "modify_order",
}
"어댑터나 추적의 쓰기로 이어지는 부름."


def sends(source: str) -> set[tuple[str, str]]:
    return {
        (owner, _called(node))
        for node, owner in _walk(ast.parse(source))
        if _called(node) in {"place_order", "cancel_order", "modify_order"}
        and ast.unparse(node.func).startswith("broker.")  # type: ignore[attr-defined]
    }


def askers(source: str) -> list[str]:
    return sorted(
        owner for node, owner in _walk(ast.parse(source)) if _called(node) == GATE
    )


def problem(source: str, name: str) -> str:
    """그 함수의 관문이 어긋난 까닭. 맞으면 빈 글이다."""
    account, judged = GATES[name]
    body = _function(source, name).body
    test = f"await self.{GATE}({account})"
    at = [
        i
        for i, stmt in enumerate(body)
        if isinstance(stmt, ast.If) and ast.unparse(stmt.test) == test
    ]
    if len(at) != 1:
        return "묻지 않는다"
    gate = body[at[0]]
    assert isinstance(gate, ast.If)
    if not isinstance(gate.body[-1], ast.Return) or gate.orelse:
        return "막지 않는다"
    if any(
        _called(node) in REACHES
        for stmt in body[: at[0] + 1]
        for node in ast.walk(stmt)
    ):
        return "늦다"
    if judged not in "\n".join(ast.unparse(stmt) for stmt in body[: at[0]]):
        return "이르다"
    return ""


def mode_readers(source: str) -> set[str]:
    return {
        owner
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and ast.unparse(node) == "TradingMode.LIVE"
    }


def test_the_three_requests_ask_the_same_gate_before_the_adapter() -> None:
    source = _sources()[_GATEWAY]
    assert sends(source) == SENDS
    assert askers(source) == sorted(GATES)
    assert {name: problem(source, name) for name in GATES} == dict.fromkeys(GATES, "")


def test_the_gate_is_one_and_waits_only_for_the_account() -> None:
    source = _sources()[_GATEWAY]
    gate = _function(source, f"APIGateway.{GATE}")
    assert [ast.unparse(w) for w in _awaits(gate)] == [
        "await self._get_account(account_id)"
    ]
    defined = [
        node
        for node, _ in _walk(ast.parse(source))
        if isinstance(node, _Func) and node.name == GATE
    ]
    assert len(defined) == 1
    assert mode_readers(source) == {
        f"APIGateway.{GATE}",
        "APIGateway._readiness_gate",
    }


@pytest.mark.parametrize("name", GATES)
def test_control_a_removed_ignored_or_late_gate_is_found(name: str) -> None:
    source = _sources()[_GATEWAY]
    found = _function(source, name)
    line = f"        if await self.{GATE}({GATES[name][0]}):"
    lines = source.split("\n")
    at = next(
        i for i, text in enumerate(lines) if text == line and i >= found.lineno - 1
    )
    without = "\n".join([*lines[:at], "        if False:", *lines[at + 1 :]])
    assert problem(without, name) == "묻지 않는다"
    late = "        await self._get_broker(account_id)"
    assert problem("\n".join([*lines[:at], late, *lines[at:]]), name) == "늦다"
    end = next(i for i, text in enumerate(lines) if i > at and "return" in text)
    ignored = "\n".join([*lines[:end], "            pass", *lines[end + 1 :]])
    assert problem(ignored, name) == "막지 않는다"


def test_control_an_early_gate_is_found() -> None:
    line = "        record = await self._order_tracker.get(order_id)\n"
    early = f"        if await self.{GATE}(account_id):\n            return False\n"
    source = _sources()[_GATEWAY].replace(f"await self.{GATE}(account_id)", "False")
    assert source.count(line) == 1
    moved = source.replace(line, early + line)
    assert problem(moved, "APIGateway.cancel_order") == "이르다"


def test_control_another_departure_is_found() -> None:
    line = f"    async def {GATE}("
    other = "    async def _again(self, broker: Any) -> None:\n"
    for call in ("place_order()", "cancel_order('1')", "modify_order('1')"):
        body = f"        await broker.{call}\n\n"
        changed = _changed(_GATEWAY, line, other + body + line)
        assert sends(changed[_GATEWAY]) != SENDS
