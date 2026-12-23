"""증권사로 나가거나 스탑으로 등록되는 자리와 그 앞의 물음을 잠그는 구조 테스트 (#3755).

**자리**: ``src/ante`` 에서 이름이 ``place_order`` 와 ``modify_order`` 인 속성은 부르든
넘기든 ``EXPECTED_BROKER_SITES`` 와, 스탑의 등록(``stop_price`` 를 넘기는 ``register``
의 호출)은 ``EXPECTED_REGISTER_SITES`` 와, 스탑 관리자의 ``_orders`` 에 쓰는 자리는
``EXPECTED_ORDER_WRITES`` 와 같다.

**물음**: 게이트웨이가 봇의 관문에 묻는 자리는 ``EXPECTED_ASKS`` 와 같고, 물은 문장의
바로 다음 문장이 그 일의 호출이며 그 사이와 호출의 인자에 기다림이 없다. 묻는 도우미와
관리자의 답은 코루틴이 아니고, 제출의 도우미는 부르는 두 자리에서 곧바로 기다린다.

**배선**: ``APIGateway`` 를 만드는 자리는 ``_init_gateway`` 하나이고 ``bot_gate`` 에 봇
관리자를 넘긴다. 게이트웨이의 패키지는 ``ante.bot`` 을 import하지 않는다.

**계좌 정지 뒤의 스탑의 등록**: 등록은 계좌 확인 뒤 다른 기다림 없이 이어지고(막힌
갈래는 예외로 끝난다), 확인의 기다림은 계좌를 얻는 것 하나다. ``register`` 는 첫 기다림
앞에서 ``_orders`` 에 넣는다. ``AccountService`` 의 ``get`` 은 메모리의 계좌를 기다림
없이 주고, ``suspend`` 와 ``suspend_all`` 은 메모리의 상태를 DB 쓰기와 이벤트보다 먼저
바꾼다(그 앞의 기다림은 ``suspend`` 의 ``get`` 하나다).

알려진 한계: 이름으로 본다 — ``getattr`` 에 문자열로 준 이름과 ``**`` 로 넘긴
``stop_price`` 는 세지 않는다. 뒤쪽 대조군은 실제 소스를 고쳐 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GATEWAY = "src/ante/gateway/gateway.py"
_STOPS = "src/ante/gateway/stop_order.py"
_MANAGER = "src/ante/bot/manager.py"
_ACCOUNTS = "src/ante/account/service.py"
_MAIN = "src/ante/main.py"

EXPECTED_BROKER_SITES = [
    (_GATEWAY, "APIGateway._on_order_modify", "modify_order"),
    (_GATEWAY, "APIGateway._place", "place_order"),
]
EXPECTED_REGISTER_SITES = [(_GATEWAY, "APIGateway._register_stop")]
EXPECTED_ORDER_WRITES = [
    ("StopOrderManager.__init__", "self._orders"),
    ("StopOrderManager.cancel", "self._orders[stop_order_id]"),
    ("StopOrderManager.register", "self._orders[stop_order_id]"),
]
EXPECTED_ASKS = {
    "APIGateway._place": ("submit", "place_order"),
    "APIGateway._register_stop": ("register_stop", "register"),
    "APIGateway._on_order_modify": ("modify", "modify_order"),
}

_Func = ast.FunctionDef | ast.AsyncFunctionDef
_MUTATORS = frozenset({"update", "setdefault", "pop", "popitem", "clear"})


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    root = _REPO_ROOT / "src" / "ante"
    return tuple(
        (path.relative_to(_REPO_ROOT).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(root.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


def _changed(path: str, old: str, new: str) -> dict[str, str]:
    """그 파일의 한 자리를 고친 소스."""
    sources = _sources()
    assert sources[path].count(old) == 1, old
    return {**sources, path: sources[path].replace(old, new)}


def _walk(node: ast.AST, owner: tuple[str, ...] = ()) -> Iterator[tuple[ast.AST, str]]:
    for child in ast.iter_child_nodes(node):
        inner = (
            (*owner, child.name) if isinstance(child, _Func | ast.ClassDef) else owner
        )
        yield child, ".".join(owner) or "<module>"
        yield from _walk(child, inner)


def _function(source: str, name: str) -> _Func:
    (found,) = (
        node
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, _Func) and f"{owner}.{node.name}" == name
    )
    return found


def _called(node: ast.AST) -> str:
    """호출의 마지막 이름(호출이 아니면 빈 글)."""
    if not isinstance(node, ast.Call):
        return ""
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return node.func.id if isinstance(node.func, ast.Name) else ""


def _awaits(*nodes: ast.AST) -> list[ast.Await]:
    """그 안의 기다림(``async for`` 와 ``async with`` 가 있으면 실패)."""
    inside = [child for node in nodes for child in ast.walk(node)]
    assert not any(isinstance(n, ast.AsyncFor | ast.AsyncWith) for n in inside)
    return sorted(
        (n for n in inside if isinstance(n, ast.Await)),
        key=lambda n: (n.lineno, n.col_offset),
    )


def _blocks(func: _Func) -> Iterator[list[ast.stmt]]:
    for node in ast.walk(func):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list) and block:
                yield block


def broker_sites(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    return sorted(
        (path, owner, node.attr)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr in {"place_order", "modify_order"}
    )


def register_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    return sorted(
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and _called(node) == "register"
        and any(keyword.arg == "stop_price" for keyword in node.keywords)
    )


def _is_orders(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "_orders"


def order_writes(source: str) -> list[tuple[str, str]]:
    found = []
    for node, owner in _walk(ast.parse(source)):
        if isinstance(node, ast.Attribute | ast.Subscript) and not isinstance(
            node.ctx, ast.Load
        ):
            target = node.value if isinstance(node, ast.Subscript) else node
            if _is_orders(target):
                found.append((owner, ast.unparse(node)))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _MUTATORS
            and _is_orders(node.func.value)
        ):
            found.append((owner, ast.unparse(node)))
    return sorted(found)


def outside_order_writes(sources: dict[str, str]) -> list[tuple[str, str]]:
    """스탑 관리자 밖에서 받는 쪽의 글에 ``stop`` 이 든 ``_orders`` 의 쓰기."""
    return [
        (path, text)
        for path, source in sources.items()
        if path != _STOPS
        for _, text in order_writes(source)
        if "stop" in text
    ]


def asks(source: str) -> dict[str, tuple[str, str]]:
    """묻는 자리마다 (물은 종류, 바로 다음 문장이 기다리는 호출의 이름)."""
    tree = ast.parse(source)
    found: dict[str, tuple[str, str]] = {}
    total = 0
    for node, owner in _walk(tree):
        if _called(node) == "_ask_bot_gate":
            total += 1
        if not isinstance(node, _Func):
            continue
        for block in _blocks(node):
            for ask, after in zip(block, [*block[1:], None], strict=True):
                if not isinstance(ask, ast.Expr) or _called(ask.value) != (
                    "_ask_bot_gate"
                ):
                    continue
                kind = ask.value.args[1]  # type: ignore[attr-defined]
                assert isinstance(kind, ast.Constant)
                next_call = _awaited_call(after)
                found[f"{owner}.{node.name}"] = (str(kind.value), next_call)
    assert total == len(found), "문장이 아닌 물음이나 한 함수의 두 물음이 있다"
    return found


def place_calls(source: str) -> tuple[int, list[str]]:
    """제출의 도우미의 이름이 나오는 수와, 그 자리에서 곧바로 기다리는 자리."""
    nodes = list(_walk(ast.parse(source)))
    named = sum(isinstance(n, ast.Attribute) and n.attr == "_place" for n, _ in nodes)
    waited = [
        owner
        for node, owner in nodes
        if isinstance(node, ast.Await) and _called(node.value) == "_place"
    ]
    return named, sorted(waited)


def _awaited_call(stmt: ast.stmt | None) -> str:
    """문장이 ``await <호출>`` 하나이고 다른 기다림이 없으면 그 호출의 이름."""
    value = getattr(stmt, "value", None)
    if stmt is None or not isinstance(value, ast.Await) or len(_awaits(stmt)) != 1:
        return ""
    return _called(value.value)


def gateway_makers(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """``APIGateway`` 를 만드는 자리와 넘긴 관문의 글(없으면 빈 글)."""
    found = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source)):
            if isinstance(node, ast.Call) and _called(node) == "APIGateway":
                gate = [k.value for k in node.keywords if k.arg == "bot_gate"]
                found.append((path, owner, ast.unparse(gate[0]) if gate else ""))
    return found


def bot_imports(sources: dict[str, str]) -> list[str]:
    """게이트웨이의 패키지에서 ``ante.bot`` 을 import하는 파일."""
    found = []
    for path, source in sources.items():
        if not path.startswith("src/ante/gateway/"):
            continue
        for node in ast.walk(ast.parse(source)):
            names = [getattr(node, "module", None) or ""]
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif not isinstance(node, ast.ImportFrom):
                continue
            if any(n == "ante.bot" or n.startswith("ante.bot.") for n in names):
                found.append(path)
    return found


def registration_waits(source: str) -> list[str]:
    """계좌 확인과 등록 사이에서 등록으로 이어지는 길의 기다림."""
    body = _function(source, "APIGateway._register_stop").body
    calls = [_awaited_call(stmt) for stmt in body]
    start = calls.index("_account_status_block")
    end = calls.index("register")
    waits = []
    for stmt in body[start + 1 : end]:
        if (
            isinstance(stmt, ast.If)
            and not stmt.orelse
            and isinstance(stmt.body[-1], ast.Raise)
        ):
            waits += _awaits(stmt.test)
        else:
            waits += _awaits(stmt)
    return [ast.unparse(wait) for wait in waits]


def check_waits(source: str) -> list[list[str]]:
    """계좌 확인의 도우미 둘의 기다림."""
    names = ("_account_status_block", "_get_account")
    return [
        [ast.unparse(w) for w in _awaits(_function(source, f"APIGateway.{name}"))]
        for name in names
    ]


def puts_before_waiting(source: str) -> bool:
    """``register`` 가 몸의 문장으로 넣고 그 앞에 기다림이 없다."""
    body = _function(source, "StopOrderManager.register").body
    for index, stmt in enumerate(body):
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Subscript) and _is_orders(t.value) for t in stmt.targets
        ):
            return _awaits(*body[:index], stmt) == []
    return False


def waits_before_suspended(source: str, name: str) -> list[str]:
    """메모리의 상태를 바꾸는 최상위 문장까지의 기다림."""
    body = _function(source, f"AccountService.{name}").body
    for index, stmt in enumerate(body):
        if any(_called(node) == "_transition_status" for node in ast.walk(stmt)):
            return [ast.unparse(w) for w in _awaits(*body[: index + 1])]
    return ["상태를 바꾸는 자리가 없다"]


def cached_first(source: str) -> bool:
    """``get`` 의 첫 문장이 메모리의 계좌를 기다림 없이 돌려준다."""
    body = _function(source, "AccountService.get").body
    first = body[1] if ast.get_docstring(_function(source, "AccountService.get")) else 0
    return (
        isinstance(first, ast.If)
        and ast.unparse(first.test) == "account_id in self._accounts"
        and ast.unparse(first.body[0]) == "return self._accounts[account_id]"
        and _awaits(first) == []
    )


# ── 자리 ──


def test_orders_reach_the_broker_from_the_listed_sites() -> None:
    assert broker_sites(_sources()) == EXPECTED_BROKER_SITES


def test_stops_are_registered_from_the_listed_site() -> None:
    assert register_sites(_sources()) == EXPECTED_REGISTER_SITES


def test_the_stop_list_is_written_at_the_listed_sites() -> None:
    assert order_writes(_sources()[_STOPS]) == EXPECTED_ORDER_WRITES
    assert outside_order_writes(_sources()) == []


# ── 물음 ──


def test_every_site_asks_and_acts_at_once() -> None:
    assert asks(_sources()[_GATEWAY]) == EXPECTED_ASKS


def test_the_submit_helper_is_awaited_where_it_is_called() -> None:
    callers = ["APIGateway._on_order_approved", "APIGateway.submit_order"]
    assert place_calls(_sources()[_GATEWAY]) == (2, callers)


def test_the_question_and_the_answer_do_not_wait() -> None:
    sources = _sources()
    for path, name in (
        (_GATEWAY, "APIGateway._ask_bot_gate"),
        (_MANAGER, "BotManager.refuses"),
        (_MANAGER, "BotManager._standing"),
    ):
        assert isinstance(_function(sources[path], name), ast.FunctionDef)


# ── 배선 ──


def test_the_gateway_is_made_once_with_the_gate() -> None:
    made = [(_MAIN, "_init_gateway", "s.bot_manager")]
    assert gateway_makers(_sources()) == made


def test_the_gateway_does_not_import_the_bot() -> None:
    assert bot_imports(_sources()) == []


# ── 계좌 정지 뒤의 등록 ──


def test_the_stop_is_registered_right_after_the_account_check() -> None:
    source = _sources()[_GATEWAY]
    assert registration_waits(source) == []
    assert check_waits(source) == [
        ["await self._get_account(account_id)"],
        ["await get(account_id)"],
    ]
    assert puts_before_waiting(_sources()[_STOPS])


def test_a_suspension_changes_the_memory_first() -> None:
    source = _sources()[_ACCOUNTS]
    assert waits_before_suspended(source, "suspend") == ["await self.get(account_id)"]
    assert waits_before_suspended(source, "suspend_all") == []
    assert cached_first(source)


# ── 대조군 ──

_PROBE = "\n\nasync def _probe(x: object) -> None:\n    await x.{call}\n"


@pytest.mark.parametrize("name", ["place_order", "modify_order"])
def test_control_a_new_broker_site_is_caught(name: str) -> None:
    sources = _sources()
    sources[_MANAGER] += _PROBE.format(call=f"{name}()")
    assert (_MANAGER, "_probe", name) in broker_sites(sources)


def test_control_a_new_registration_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += _PROBE.format(call="register(stop_price=1.0)")
    assert register_sites(sources) != EXPECTED_REGISTER_SITES


def test_control_a_new_write_of_the_stop_list_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\ndef _probe(stops, o):\n    stops._orders['x'] = o\n"
    assert outside_order_writes(sources) == [(_MANAGER, "stops._orders['x']")]
    more = sources[_STOPS] + "\n\ndef _probe(m, o):\n    m._orders.update(o)\n"
    assert order_writes(more) != EXPECTED_ORDER_WRITES


@pytest.mark.parametrize("kind", ["submit", "register_stop", "modify"])
def test_control_a_wait_after_the_question_is_caught(kind: str) -> None:
    source = _sources()[_GATEWAY]
    (line,) = (
        x for x in source.splitlines() if "_ask_bot_gate(" in x and f'"{kind}")' in x
    )
    indent = line[: len(line) - len(line.lstrip())]
    slow = _changed(_GATEWAY, line, f"{line}\n{indent}await asyncio.sleep(0)")
    assert asks(slow[_GATEWAY]) != EXPECTED_ASKS
    without = _changed(_GATEWAY, line + "\n", "")
    assert asks(without[_GATEWAY]) != EXPECTED_ASKS


def test_control_an_unwired_or_second_gateway_is_caught() -> None:
    unwired = _changed(_MAIN, "        bot_gate=s.bot_manager,\n", "")
    assert gateway_makers(unwired) == [(_MAIN, "_init_gateway", "")]
    second = _sources()
    second[_MANAGER] += "\n\ndef _probe():\n    return APIGateway()\n"
    assert len(gateway_makers(second)) == 2


def test_control_a_wait_between_the_check_and_the_registration_is_caught() -> None:
    line = '        self._ask_bot_gate(event.bot_id, "register_stop")\n'
    slow = _changed(_GATEWAY, line, "        await asyncio.sleep(0)\n" + line)
    assert registration_waits(slow[_GATEWAY]) == ["await asyncio.sleep(0)"]


def test_control_a_late_put_or_a_late_suspension_is_caught() -> None:
    put = "        self._orders[stop_order_id] = order\n"
    late = _changed(_STOPS, put, "        await asyncio.sleep(0)\n" + put)
    assert not puts_before_waiting(late[_STOPS])
    line = "        if account.status == AccountStatus.ACTIVE:\n            status ="
    slow = _changed(_ACCOUNTS, line, "        await asyncio.sleep(0)\n" + line)
    assert len(waits_before_suspended(slow[_ACCOUNTS], "suspend")) == 2
    read = "        if account_id in self._accounts:\n            return self."
    cold = _changed(_ACCOUNTS, read, "        await asyncio.sleep(0)\n" + read)
    assert not cached_first(cold[_ACCOUNTS])
