"""제출 중인 주문의 장부와 예산 환수 앞의 확인을 잠그는 구조 테스트 (#3755).

**장부**: ``src/ante`` 에서 ``_submits`` 를 쓰는 자리는 게이트웨이의 ``_submitting``
뿐이고(만드는 자리는 ``__init__``) 그 ``finally`` 가 지운다. 먼저 지우는 자리는 제출의
끝을 알리는 이벤트의 구독자 ``_on_submit_told`` 하나이고, 자기가 낸 이벤트만 본다.

**지우는 때**: 그 이벤트들의 구독자는 ``EXPECTED_SUBSCRIPTIONS`` 의 것뿐이다. 자금과
기록과 추적기의 우선순위는 장부의 것보다 높고, 봇과 시그널 채널은 우선순위를 주지
않는다(기본값 0). 버스가 높은 것부터 부르는 것은 조립된 버스에서 동작으로 본다
(``test_main_wiring.py``).

**덮는 범위**: 제출의 도우미 ``_place`` 는 두 자리 모두 장부에 적은 뒤의 첫 기다림이다.
승인된 주문의 추적 기록(``_publish_submitted``)과 실패의 처리도 장부를 지우기 앞이다.

**환수**: ``release_budget`` 을 부르는 자리는 ``BotEffects._refund`` 뿐이고, 그 첫
문장은 열린 주문의 확인이다. 확인은 장부를 기다림 없이 먼저 읽고 추적기를 나중에 읽는다.

**배선**: 게이트웨이를 만드는 ``_init_gateway`` 가 장부를 읽는 함수를 관리자에 넘기고,
관리자는 실행기에 값이 아니라 부를 때 읽는 함수를 넘긴다.

알려진 한계: 이름으로 본다. 뒤쪽 대조군은 실제 소스를 고쳐 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

import pytest

from tests.unit.contracts.test_broker_departures import (
    _GATEWAY,
    _MAIN,
    _MANAGER,
    _awaits,
    _blocks,
    _called,
    _changed,
    _Func,
    _function,
    _sources,
    _walk,
)

_EXECUTOR = "src/ante/bot/executor.py"

EXPECTED_LEDGER = [
    (_GATEWAY, "APIGateway.__init__", "self._submits"),
    (_GATEWAY, "APIGateway._on_submit_told", "self._submits"),
    (_GATEWAY, "APIGateway._on_submit_told", "self._submits.discard(submit)"),
    (_GATEWAY, "APIGateway._submitting", "self._submits.add(submit)"),
    (_GATEWAY, "APIGateway._submitting", "self._submits.discard(submit)"),
    (_GATEWAY, "APIGateway.pending_submits", "self._submits"),
]
_TREASURY = "src/ante/treasury/treasury.py"
_RECORDER = "src/ante/trade/recorder.py"
_STREAM = "src/ante/gateway/stream_integration.py"
_CHANNEL = "src/ante/bot/signal_channel.py"
EXPECTED_SUBSCRIPTIONS = [
    (_MANAGER, "BotManager._register_bot_events", "event_type", ""),
    (_CHANNEL, "SignalChannel._subscribe_events", "evt", ""),
    (_GATEWAY, "APIGateway._subscribe_events", "OrderFailedEvent", "1"),
    (_GATEWAY, "APIGateway._subscribe_events", "OrderSubmittedEvent", "1"),
    (_STREAM, "StreamIntegration.start", "event_type", ""),
    (_MAIN, "_subscribe_order_tracker", "OrderFailedEvent", "5"),
    (_MAIN, "_subscribe_order_tracker", "OrderSubmittedEvent", "5"),
    (_RECORDER, "TradeRecorder.subscribe", "OrderFailedEvent", "10"),
    (_TREASURY, "Treasury._subscribe_events", "OrderFailedEvent", "80"),
]
EXPECTED_TOLD = [
    "await self._eventbus.publish(failed)",
    "await self._publish_submitted",
]
EXPECTED_COVER = {
    "APIGateway._on_order_approved": ("_place", True),
    "APIGateway.submit_order": ("_place", False),
}


def ledger_sites(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """장부의 이름이 나오는 (파일, 함수, 쓰임)."""
    found = []
    for path, source in sources.items():
        if "_submits" not in source:
            continue
        tree = ast.parse(source)
        parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
        for node, owner in _walk(tree):
            if not isinstance(node, ast.Attribute) or node.attr != "_submits":
                continue
            use: ast.AST = node
            while isinstance(parents[use], ast.Attribute | ast.Subscript | ast.Call):
                use = parents[use]
            found.append((path, owner, ast.unparse(use)))
    return sorted(found)


def cleared_at_the_end(source: str) -> bool:
    """``_submitting`` 의 지우는 문장이 ``finally`` 의 하나뿐인 문장이다."""
    blocks = [
        [ast.unparse(stmt) for stmt in node.finalbody]
        for node in ast.walk(_function(source, "APIGateway._submitting"))
        if isinstance(node, ast.Try)
    ]
    return blocks == [["self._submits.discard(submit)"]]


def only_its_own_event(source: str) -> bool:
    """먼저 지우는 구독자가 기다리지 않고 자기가 낸 이벤트의 항목만 고른다."""
    told = _function(source, "APIGateway._on_submit_told")
    picked = [n.generators[0] for n in ast.walk(told) if isinstance(n, ast.ListComp)]
    return isinstance(told, ast.FunctionDef) and [
        [ast.unparse(test) for test in one.ifs] for one in picked
    ] == [["s.told is event"]]


def subscriptions(sources: dict[str, str]) -> list[tuple[str, str, str, str]]:
    """제출의 끝을 알리는 이벤트와 이벤트의 묶음의 구독과 그 우선순위."""
    names = {"OrderSubmittedEvent", "OrderFailedEvent", "evt", "event_type"}
    found = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or _called(node) != "subscribe":
                continue
            if not node.args or (event := ast.unparse(node.args[0])) not in names:
                continue
            given = [k.value for k in node.keywords if k.arg == "priority"]
            given += node.args[2:]
            text = ast.unparse(given[0]) if given else ""
            for name, value in _constants(source).items():
                text = value if text == name else text
            found.append((path, owner, event, text))
    return sorted(found)


def _constants(source: str) -> dict[str, str]:
    """모듈의 정수 상수의 이름과 값."""
    return {
        ast.unparse(stmt.targets[0]): ast.unparse(stmt.value)
        for stmt in ast.parse(source).body
        if isinstance(stmt, ast.Assign)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, int)
    }


def told_then_published(source: str) -> list[str]:
    """``submit.told`` 에 적은 문장의 바로 다음 문장."""
    func = _function(source, "APIGateway._on_order_approved")
    return [
        ast.unparse(after).split("(submitted)")[0]
        for block in _blocks(func)
        for stmt, after in zip(block, block[1:], strict=False)
        if isinstance(stmt, ast.Assign)
        and ast.unparse(stmt.targets[0]) == "submit.told"
    ]


def _ledger_bodies(tree: ast.AST) -> Iterator[tuple[str, list[ast.stmt]]]:
    """장부에 적은 자리마다 (함수, 적은 뒤의 문장들)."""
    for node, owner in _walk(tree):
        if (
            isinstance(node, ast.With)
            and _called(node.items[0].context_expr) == "_submitting"
        ):
            yield owner, node.body
        if not isinstance(node, _Func):
            continue
        for block in _blocks(node):
            for at, stmt in enumerate(block):
                if (
                    isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Call)
                    and ast.unparse(stmt.value.func) == "ledger.enter_context"
                    and _called(stmt.value.args[0]) == "_submitting"
                ):
                    yield f"{owner}.{node.name}", block[at + 1 :]


def cover(source: str) -> dict[str, tuple[str, bool]]:
    """장부의 안마다 (첫 기다림의 이름, 추적 기록을 덮는가)."""
    found = {}
    for owner, body in _ledger_bodies(ast.parse(source)):
        names = [_called(wait.value) for wait in _awaits(*body)]
        assert owner not in found
        found[owner] = (names[0] if names else "", "_publish_submitted" in names)
    return found


def closed_after_the_failure(source: str) -> bool:
    """승인된 주문의 장부가 실패의 처리까지 감싼 ``with`` 에서 닫힌다."""
    last = _function(source, "APIGateway._on_order_approved").body[-1]
    if not isinstance(last, ast.With) or len(last.body) != 1:
        return False
    inner = last.body[0]
    return (
        ast.unparse(last.items[0]) == "ExitStack() as ledger"
        and isinstance(inner, ast.Try)
        and "_publish_failed" in {_called(n) for n in ast.walk(inner.handlers[-1])}
    )


def tracked_outside(source: str) -> int:
    """승인된 주문의 추적 기록을 부르는 자리의 수."""
    return sum(
        _called(node) == "_publish_submitted" for node in ast.walk(ast.parse(source))
    )


def refund_sites(sources: dict[str, str]) -> list[tuple[str, str]]:
    return sorted(
        (path, owner)
        for path, source in sources.items()
        for node, owner in _walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr == "release_budget"
    )


def refund_reads(source: str) -> list[str]:
    """환수의 첫 기다림과, 확인이 두 곳을 읽는 차례."""
    refund = _function(source, "BotEffects._refund")
    first = refund.body[1]
    check = _function(source, "BotEffects._refuse_open_orders")
    reads = sorted(
        (node.lineno, node.col_offset, name)
        for node in ast.walk(check)
        if (name := _called(node)) in {"reader", "get_open_orders"}
    )
    waits = [_called(wait.value) for wait in _awaits(check)]
    return [ast.unparse(first), *(name for *_, name in reads), f"기다림 {waits}"]


def wirings(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """장부를 읽는 함수를 넘기는 자리와 넘긴 글."""
    found = []
    for path, source in sources.items():
        for node, owner in _walk(ast.parse(source)):
            if _called(node) == "set_pending_submits":
                assert isinstance(node, ast.Call)
                found.append((path, owner, ast.unparse(node.args[0])))
            if _called(node) == "BotPorts":
                assert isinstance(node, ast.Call)
                given = [k.value for k in node.keywords if k.arg == "pending_submits"]
                found.append((path, owner, ast.unparse(given[0]) if given else ""))
    return sorted(found)


EXPECTED_REFUND = [("src/ante/bot/executor.py", "BotEffects._refund")] * 2
EXPECTED_READS = [
    "await self._refuse_open_orders()",
    "reader",
    "get_open_orders",
    "기다림 ['get_open_orders']",
]
EXPECTED_WIRINGS = [
    (
        _MANAGER,
        "BotManager._ports",
        "lambda: self._read_pending_submits(bot.bot_id)",
    ),
    (_MAIN, "_init_gateway", "s.api_gateway.pending_submits"),
]


def test_the_ledger_is_written_and_cleared_in_one_helper() -> None:
    assert ledger_sites(_sources()) == EXPECTED_LEDGER
    assert cleared_at_the_end(_sources()[_GATEWAY])
    assert only_its_own_event(_sources()[_GATEWAY])


def test_the_ledger_covers_the_submit_and_the_tracking() -> None:
    source = _sources()[_GATEWAY]
    assert cover(source) == EXPECTED_COVER
    assert tracked_outside(source) == 1
    assert closed_after_the_failure(source)


def test_the_entry_ends_after_the_records_and_before_the_strategies() -> None:
    assert subscriptions(_sources()) == EXPECTED_SUBSCRIPTIONS
    assert sorted(told_then_published(_sources()[_GATEWAY])) == EXPECTED_TOLD


def test_only_the_refund_releases_a_budget_after_the_check() -> None:
    assert refund_sites(_sources()) == EXPECTED_REFUND
    assert refund_reads(_sources()[_EXECUTOR]) == EXPECTED_READS


def test_the_ledger_is_wired_as_a_function() -> None:
    assert wirings(_sources()) == EXPECTED_WIRINGS


# ── 대조군 ──


def test_control_another_use_of_the_ledger_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\ndef _probe(gateway):\n    gateway._submits.clear()\n"
    assert (_MANAGER, "_probe", "gateway._submits.clear()") in ledger_sites(sources)


def test_control_a_clear_outside_finally_is_caught() -> None:
    clear = "            self._submits.discard(submit)\n"
    old = "            yield\n        finally:\n" + clear
    new = "            yield\n" + clear
    edited = _changed(_GATEWAY, "        try:\n" + old, "        if True:\n" + new)
    assert not cleared_at_the_end(edited[_GATEWAY])


@pytest.mark.parametrize(
    ("place", "bare", "slow"),
    [
        (
            "        with self._submitting(_Submit(bot_id)):\n",
            "        if True:\n",
            "            await asyncio.sleep(0)\n",
        ),
        (
            "                ledger.enter_context(self._submitting(submit))\n",
            "",
            "                await asyncio.sleep(0)\n",
        ),
    ],
    ids=["direct", "approved"],
)
def test_control_an_uncovered_or_late_submit_is_caught(
    place: str, bare: str, slow: str
) -> None:
    assert cover(_changed(_GATEWAY, place, bare)[_GATEWAY]) != EXPECTED_COVER
    assert cover(_changed(_GATEWAY, place, place + slow)[_GATEWAY]) != EXPECTED_COVER


def test_control_a_clear_by_the_order_id_is_caught() -> None:
    by_id = "s.order_id == event.order_id"
    edited = _changed(_GATEWAY, "s.told is event", by_id)
    assert not only_its_own_event(edited[_GATEWAY])


@pytest.mark.parametrize("priority", ["0", "7"])
def test_control_a_moved_clear_or_another_subscriber_is_caught(priority: str) -> None:
    line = "_SUBMIT_TOLD_PRIORITY = 1\n"
    moved = _changed(_GATEWAY, line, f"_SUBMIT_TOLD_PRIORITY = {priority}\n")
    assert subscriptions(moved) != EXPECTED_SUBSCRIPTIONS
    more = _sources()
    more[_CHANNEL] += "\n\ndef _p(b, f):\n    b.subscribe(OrderFailedEvent, f, 3)\n"
    assert subscriptions(more) != EXPECTED_SUBSCRIPTIONS


def test_control_a_ledger_closed_before_the_failure_is_caught() -> None:
    line = "        with ExitStack() as ledger:\n"
    edited = _changed(_GATEWAY, line, "        if ledger := ExitStack():\n")
    assert not closed_after_the_failure(edited[_GATEWAY])


def test_control_another_refund_is_caught() -> None:
    sources = _sources()
    sources[_MANAGER] += "\n\nasync def _probe(t):\n    await t.release_budget('b')\n"
    assert refund_sites(sources) != EXPECTED_REFUND


def test_control_the_tracker_read_first_is_caught() -> None:
    line = "        reader = self._ports.pending_submits\n"
    read = "        await tracker.get_open_orders('a')\n"
    edited = _changed(_EXECUTOR, line, read + line)
    assert refund_reads(edited[_EXECUTOR]) != EXPECTED_READS


def test_control_an_unwired_or_early_read_ledger_is_caught() -> None:
    call = "        s.bot_manager.set_pending_submits(s.api_gateway.pending_submits)\n"
    assert wirings(_changed(_MAIN, call, "        pass\n")) != EXPECTED_WIRINGS
    late = "pending_submits=lambda: self._read_pending_submits(bot.bot_id)"
    early = "pending_submits=self._read_pending_submits(bot.bot_id)"
    assert wirings(_changed(_MANAGER, late, early)) != EXPECTED_WIRINGS
