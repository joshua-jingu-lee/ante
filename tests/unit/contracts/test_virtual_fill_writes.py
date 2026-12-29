"""끊기지 않는 저장이 기대는 사실을 잠그는 구조 테스트 (#3781).

- ``run_to_end`` 를 부르는 자리는 ``WHOLE`` 의 것뿐이고, 그것도 그것을 지나는 공개
  메서드도 트랜잭션 안에서 불리지 않는다(새 태스크가 쓰기 잠금에서 멈춘다).
  이벤트의 발행도 트랜잭션 안에 없다.
- 끝까지 도는 저장의 트랜잭션은 ``AWAITED`` 의 것만 기다린다(DB 밖을 기다리지 않는다).
- outbox 행을 쓰는 함수는 둘이고, 가상의 것은 거래의 행과 같은 트랜잭션이다.
- 가상 실행기는 체결을 버스에 직접 내지 않는다(기록자가 없는 갈래 하나만). 기록과 첫
  발행은 ``direct_delivery`` 블록 안이다.
- 체결의 정산은 ``_settle_fill`` 하나를 지나고, 그 함수는 예산을 인자로 받지 않고 첫
  문장에서 조회하며 트랜잭션까지 기다림이 없다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections import Counter

import pytest

from tests.unit.contracts.test_treasury_budget_writes import (
    _function,
    _in_transaction,
    _sources,
    _walk,
    _yields,
    self_calls,
)

APPLIER = "src/ante/trade/fill_applier.py"
VIRTUAL = "src/ante/bot/providers/virtual.py"
TREASURY = "src/ante/treasury/treasury.py"
GATEWAY = "src/ante/gateway/gateway.py"
TRACKER = "src/ante/trade/order_tracker.py"
_MODIFY = "APIGateway._on_order_modify"

WHOLE = Counter(
    {
        (APPLIER, "FillApplier.apply_direct_fill", "self._record_direct"): 1,
        (TREASURY, "Treasury.reserve_for_order", "self._reserve"): 1,
        (TREASURY, "Treasury.release_reservation", "self._release"): 1,
        (TREASURY, "Treasury._on_order_filled", "self._settle_fill"): 1,
        (APPLIER, "FillApplier.apply_cumulative", "self._apply_whole"): 1,
        (TRACKER, "OrderTracker._saved", "whole"): 1,
        (TRACKER, "OrderTracker.close_held", "whole"): 1,
        (GATEWAY, _MODIFY, "self._begin_modify"): 1,
        (GATEWAY, _MODIFY, "self._finish_modify"): 1,
        (GATEWAY, "APIGateway._end_modify", "self._order_tracker.drop_modify"): 1,
        (
            GATEWAY,
            "APIGateway._close_submission",
            "self._order_tracker.submissions.close",
        ): 1,
    }
)
"``run_to_end`` 를 부르는 (파일, 함수, 끝까지 도는 저장)."

AWAITED = frozenset(
    {
        "self._db.execute_fetch_one",
        "self._save_budget",
        "self._awaiting_cost",
        "self._others_cost",
        "self._persist_reservation",
        "self._persist_fill_settlement",
        "self._order_tracker.get",
        "self._position_history.get_current",
        "self._position_history.on_trade",
        "self._outbox.enqueue",
        "write",
    }
)
"끝까지 도는 저장이 트랜잭션 안에서 기다리는 것. 모두 DB의 호출이다."
"``write`` 는 번호의 행을 적는 일이고 ``test_revised_number_sites.py`` 가 본다."
"``_awaiting_cost`` 가 기다리는 것은 ``test_treasury_settlement_share.py`` 가 본다."

_OUTSIDE = frozenset(
    {
        "run_to_end",
        "reserve_for_order",
        "release_reservation",
        "apply_direct_fill",
        "publish",
    }
)


def _name(node: ast.expr) -> str:
    return ast.unparse(node).rpartition(".")[2]


def whole_sites(sources: dict[str, str]) -> Counter[tuple[str, str, str]]:
    """``run_to_end`` 를 부르는 자리."""
    found: Counter[tuple[str, str, str]] = Counter()
    for name, text in sources.items():
        if "run_to_end" not in text:
            continue
        for scope, _, node in _walk(ast.parse(text)):
            if isinstance(node, ast.Call) and _name(node.func) == "run_to_end":
                [argument] = node.args
                assert isinstance(argument, ast.Call), ast.unparse(node)
                found[(name, scope, ast.unparse(argument.func))] += 1
    return found


def in_transaction(sources: dict[str, str]) -> list[tuple[str, str, str]]:
    """트랜잭션 안에서 불리면 안 되는데 그 안에 있는 호출."""
    return [
        (name, scope, _name(node.func))
        for name, text in sources.items()
        if ".transaction(" in text
        for scope, withs, node in _walk(ast.parse(text))
        if isinstance(node, ast.Call)
        and _name(node.func) in _OUTSIDE
        and _in_transaction(withs)
    ]


def awaited_in_whole(sources: dict[str, str]) -> set[str]:
    """끝까지 도는 저장이 트랜잭션 안에서 기다리는 것."""
    bodies = {(name, call.rpartition(".")[2]) for name, _, call in WHOLE}
    return {
        ast.unparse(node.value.func)
        if isinstance(node.value, ast.Call)
        else ast.unparse(node.value)
        for name in {name for name, _ in bodies}
        for scope, withs, node in _walk(ast.parse(sources[name]))
        if isinstance(node, ast.Await)
        and _in_transaction(withs)
        and (name, scope.rpartition(".")[2]) in bodies
    }


def outbox_writers(
    sources: dict[str, str],
) -> dict[tuple[str, str], bool]:
    """outbox 행을 쓰는 (파일, 함수)와 그 자리가 모두 트랜잭션 안인가."""
    found: dict[tuple[str, str], bool] = {}
    for name, text in sources.items():
        if ".enqueue(" not in text or "outbox" not in text:
            continue
        for scope, withs, node in _walk(ast.parse(text)):
            if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(
                "outbox.enqueue"
            ):
                key = (name, scope)
                found[key] = found.get(key, True) and _in_transaction(withs)
    return found


def recorded_with_the_row(text: str) -> bool:
    """가상의 기록의 한 트랜잭션이 거래의 행을 쓴 뒤 outbox 행을 쓴다."""
    blocks = [
        ast.unparse(node)
        for node in ast.walk(_function(text, "_record_direct"))
        if isinstance(node, ast.AsyncWith)
        and _in_transaction((ast.unparse(node.items[0].context_expr),))
    ]
    return len(blocks) == 1 and 0 < blocks[0].find("INSERT INTO trades") < blocks[
        0
    ].find("self._outbox.enqueue(")


def fills_put_on_the_bus(text: str) -> list[str]:
    """가상 실행기가 체결의 이벤트를 직접 내는 자리의 둘러싼 조건.

    끝을 내는 ``ending.tell`` 도 버스에 직접 내는 것이다(#3905).
    """
    tree = ast.parse(text)
    guarded = {
        id(inner): ast.unparse(branch.test)
        for branch in ast.walk(tree)
        if isinstance(branch, ast.If)
        for statement in branch.body
        for inner in ast.walk(statement)
    }
    return [
        guarded.get(id(node), "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) in ("self._eventbus.publish", "ending.tell")
        and _name(getattr(node.args[0], "func", node.args[0]))
        not in ("OrderFailedEvent", "build_not_ready_notification")
    ]


def delivered_in_the_block(text: str) -> bool:
    """기록과 첫 발행이 한 번씩이고 모두 ``direct_delivery`` 블록 안이다."""
    seen = [
        (_name(node.func), any(".direct_delivery(" in w for w in withs))
        for _, withs, node in _walk(ast.parse(text))
        if isinstance(node, ast.Call)
        and _name(node.func) in ("apply_direct_fill", "publish_direct")
    ]
    return sorted(seen) == [("apply_direct_fill", True), ("publish_direct", True)]


def settling_functions(text: str) -> set[str]:
    """체결의 정산의 조각을 부르거나 그 멱등 표에 쓰는 함수."""
    pieces = ("_apply_fill_settlement", "_persist_fill_settlement")
    calls = {scope for piece in pieces for scope, _ in self_calls(text, piece)}
    rows = {
        scope
        for scope, _, node in _walk(ast.parse(text))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "INTO treasury_fill_dedup" in node.value
    }
    return calls | rows


def settlement_looks_up_its_budget(text: str) -> bool:
    """정산이 예산을 스스로 첫 문장에서 조회하고 트랜잭션까지 기다림이 없다."""
    function = _function(text, "_settle_fill")
    body = function.body[1:]
    at = next(i for i, statement in enumerate(body) if _yields(statement))
    return (
        [argument.arg for argument in function.args.args] == ["self", "event"]
        and ast.unparse(body[0]) == "budget = self._budgets.get(event.bot_id)"
        and isinstance(body[at], ast.Try)
        and ast.unparse(body[at].body[0]).startswith(  # type: ignore[attr-defined]
            "async with self._db.transaction():"
        )
    )


def _edited(name: str, old: str, new: str) -> dict[str, str]:
    sources = _sources()
    assert sources[name].count(old) == 1, old
    sources[name] = sources[name].replace(old, new)
    return sources


# ── 지금의 소스 ──


def test_only_the_listed_saves_run_to_their_end() -> None:
    assert whole_sites(_sources()) == WHOLE


def test_none_of_them_and_no_event_starts_inside_a_transaction() -> None:
    assert in_transaction(_sources()) == []


def test_whole_saves_wait_only_for_the_database() -> None:
    assert awaited_in_whole(_sources()) == AWAITED


def test_every_outbox_row_is_written_with_its_trade() -> None:
    sources = _sources()
    assert outbox_writers(sources) == {
        (APPLIER, "FillApplier._apply_locked"): True,
        (APPLIER, "FillApplier._record_direct"): True,
    }
    assert recorded_with_the_row(sources[APPLIER])


def test_the_virtual_executor_does_not_put_a_recorded_fill_on_the_bus() -> None:
    text = _sources()[VIRTUAL]
    assert fills_put_on_the_bus(text) == ["self._fill_applier is None"]
    assert delivered_in_the_block(text)


def test_settlement_goes_through_one_function_that_finds_its_own_budget() -> None:
    text = _sources()[TREASURY]
    assert settling_functions(text) == {"Treasury._settle_fill"}
    assert settlement_looks_up_its_budget(text)


# ── 대조군 ──


def test_control_another_whole_save_is_caught() -> None:
    sources = _sources()
    sources[VIRTUAL] += "\n\nasync def f(x):\n    await run_to_end(x.save())\n"
    assert whole_sites(sources) != WHOLE


@pytest.mark.parametrize("call", sorted(_OUTSIDE))
def test_control_a_call_inside_a_transaction_is_caught(call: str) -> None:
    sources = _sources()
    sources[VIRTUAL] += (
        "\n\nasync def f(x, db):\n    async with db.transaction():\n"
        f"        await x.{call}(x.save())\n"
    )
    assert in_transaction(sources) == [(VIRTUAL, "f", call)]


def test_control_waiting_for_something_else_is_caught() -> None:
    line = "                await self._persist_fill_settlement("
    sources = _edited(TREASURY, line, "                await self.ask()\n" + line)
    assert awaited_in_whole(sources) - AWAITED == {"self.ask"}


def test_control_a_row_outside_the_transaction_is_caught() -> None:
    sources = _sources()
    sources[APPLIER] += (
        "\n\nasync def f(self):\n    await self._outbox.enqueue(payload={})\n"
    )
    assert outbox_writers(sources)[(APPLIER, "f")] is False


def test_control_a_record_without_the_row_is_caught() -> None:
    text = _sources()[APPLIER]
    start = text.index("async def _record_direct")
    text = text[:start] + text[start:].replace("self._outbox.enqueue(", "self.skip(", 1)
    assert not recorded_with_the_row(text)


def test_control_a_direct_delivery_to_the_bus_is_caught() -> None:
    old = "await applier.publish_direct("
    text = _edited(VIRTUAL, old, "await self._eventbus.publish(")[VIRTUAL]
    assert len(fills_put_on_the_bus(text)) == 2
    assert not delivered_in_the_block(text)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("_settle_fill(self, event: Any)", "_settle_fill(self, event: Any, budget)"),
        (
            "        before: BotBudget | None = None\n        after: BotBudget | None",
            "        await self.ask()\n        before: BotBudget | None = None\n"
            "        after: BotBudget | None",
        ),
    ],
    ids=["given_budget", "a_wait_before_the_transaction"],
)
def test_control_a_settlement_with_a_stale_budget_is_caught(old: str, new: str) -> None:
    assert not settlement_looks_up_its_budget(_edited(TREASURY, old, new)[TREASURY])
