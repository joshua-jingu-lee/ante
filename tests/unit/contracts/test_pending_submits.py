"""제출 중인 주문의 장부와 예산 환수 앞의 확인을 잠그는 구조 테스트 (#3755).

**장부**: ``src/ante`` 에서 ``_submits`` 를 쓰고 지우는 자리는 게이트웨이의
``_submitting`` 뿐이고(만드는 자리는 ``__init__``) 지우기는 ``finally`` 안이다. 읽는
자리는 ``pending_submits`` 하나다.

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
    (_GATEWAY, "APIGateway._submitting", "del self._submits[entry]"),
    (_GATEWAY, "APIGateway._submitting", "self._submits[entry]"),
    (_GATEWAY, "APIGateway.pending_submits", "self._submits.values()"),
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
            deleted = isinstance(parents[use], ast.Delete)
            text = ast.unparse(use)
            found.append((path, owner, f"del {text}" if deleted else text))
    return sorted(found)


def cleared_at_the_end(source: str) -> bool:
    """장부를 지우는 문장이 ``finally`` 의 하나뿐인 문장이다."""
    blocks = [
        [ast.unparse(stmt) for stmt in node.finalbody]
        for node in ast.walk(_function(source, "APIGateway._submitting"))
        if isinstance(node, ast.Try)
    ]
    return blocks == [["del self._submits[entry]"]]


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


def test_the_ledger_covers_the_submit_and_the_tracking() -> None:
    source = _sources()[_GATEWAY]
    assert cover(source) == EXPECTED_COVER
    assert tracked_outside(source) == 1
    assert closed_after_the_failure(source)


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
    old = "            yield\n        finally:\n            del self._submits[entry]\n"
    new = "            yield\n            del self._submits[entry]\n"
    edited = _changed(_GATEWAY, "        try:\n" + old, "        if True:\n" + new)
    assert not cleared_at_the_end(edited[_GATEWAY])


@pytest.mark.parametrize(
    ("place", "bare", "slow"),
    [
        (
            "        with self._submitting(bot_id):\n",
            "        if True:\n",
            "            await asyncio.sleep(0)\n",
        ),
        (
            "                ledger.enter_context("
            "self._submitting(event.bot_id, event.order_id))\n",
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
