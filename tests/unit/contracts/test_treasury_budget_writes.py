"""봇 예산의 저장과 메모리의 반영이 기대는 사실을 잠그는 구조 테스트 (#3757).

``Treasury`` 의 할당은 커밋 뒤에 메모리에 반영하고, 회수는 먼저 빼고 실패하면 자기의
증감만 되돌린다. 그 설계가 기대는 것을 줄마다 하나씩 본다.

- 예산의 행(``bot_budgets``)에 쓰는 문장은 저장의 UPSERT와 환수의 DELETE뿐이다.
- 예산과 예약의 저장을 부르는 자리는 모두 트랜잭션 안이다.
- 트랜잭션을 여는 메서드는 ``TRANSACTIONS`` 의 것뿐이다. 「감쌈」인 것은
  ``run_to_end`` 안에서만 불리고, 아닌 것은 까닭을 적는다 (#3781).
- 미할당에 대입하는 함수는 ``UNALLOCATED`` 의 것뿐이다.
- 예산을 바꾸는 공개 메서드를 부르는 자리는 ``CALLERS`` 의 것뿐이고, 트랜잭션 안에
  있지 않다(트랜잭션은 겹치지 못한다).
- 할당의 트랜잭션의 끝부터 메모리의 반영까지, 회수의 확인부터 첫 저장까지 양보가 없다.
- 환수는 트랜잭션 안에서 정산을 기다리는 몫을 읽고, 커밋 뒤에 가용과 예약을 읽어 양보
  없이 메모리에 반영한다 (#3847).
- 예산의 객체를 넣고 빼는 함수는 ``SLOTS`` 의 것뿐이고, 잠금을 기다리기 전에 예산을 잡는
  정산과 예약은 트랜잭션의 첫 문장에서 그것이 아직 그 봇의 예산인지 본다 (#3847).
- ``_allocate`` 와 ``_deallocate`` 는 봇의 줄 안에서만 불린다.
- 계좌 상태의 저장(``treasury_state``)에 예산과 미할당의 열이 없다.

뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이 달라지는지 본다.
"""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SRC = _REPO_ROOT / "src" / "ante"
_TREASURY = "src/ante/treasury/treasury.py"

UNALLOCATED = {
    "Treasury.__init__",
    "Treasury._recalculate_unallocated",
    "Treasury._allocate",
    "Treasury._deallocate",
    "Treasury._deallocate.undo",
    "Treasury._release_budget",
}
"미할당에 대입하는 함수."

SLOTS = {
    "Treasury.__init__",
    "Treasury._allocate",
    "Treasury._load_from_db",
    "Treasury._release_budget",
    "Treasury.load_from_db",
}
"봇의 예산의 객체를 넣거나 빼는 함수."

LATE = {"_reserve": "return False", "_settle_fill": "return"}
"잠금 앞에서 예산을 잡는 함수와, 그 예산이 지워졌을 때의 끝."

IN_LINE = {"_deallocate", "_release_budget"}
"봇의 줄이 환수와 겹치지 않게 해, 잠금 앞에서 잡은 예산을 그대로 쓰는 함수."

CALLERS = Counter(
    {
        ("src/ante/approval/handlers.py", "update_budget"): 1,
        ("src/ante/bot/executor.py", "release_budget"): 2,
        ("src/ante/bot/manager.py", "update_budget"): 1,
        ("src/ante/ipc/registry.py", "allocate"): 1,
        ("src/ante/ipc/registry.py", "deallocate"): 1,
    }
)
"예산을 바꾸는 공개 메서드를 부르는 (파일, 메서드)와 그 수."

WRAPPED = "감쌈"
TRANSACTIONS = {
    "Treasury._reserve": WRAPPED,
    "Treasury._release": WRAPPED,
    "Treasury._settle_fill": WRAPPED,
    "Treasury._release_bot_reservations": (
        "끊는 것은 종료의 상한뿐이고 다음 정지의 회수가 다시 맞춘다"
    ),
    "Treasury._allocate": "운영 중에 끊는 길이 없다",
    "Treasury._deallocate": "운영 중에 끊는 길이 없다",
    "Treasury._release_budget": (
        "끊는 것은 종료의 상한뿐이고 봇을 다시 삭제하면 맞는다"
    ),
}
"트랜잭션을 여는 Treasury의 메서드마다 끝까지 도는가, 아니면 그럴 필요가 없는 까닭."

_ENTRIES = frozenset({"allocate", "deallocate", "update_budget", "release_budget"})
_WRITE = re.compile(
    r"\b(INSERT(?: OR \w+)? INTO|REPLACE INTO|UPDATE|DELETE FROM)\s+(\w+)", re.I
)


@functools.cache
def _read() -> tuple[tuple[str, str], ...]:
    return tuple(
        (str(path.relative_to(_REPO_ROOT)), path.read_text(encoding="utf-8"))
        for path in sorted(_SRC.rglob("*.py"))
    )


def _sources() -> dict[str, str]:
    return dict(_read())


def _walk(
    node: ast.AST, scope: str = "", withs: tuple[str, ...] = ()
) -> Iterator[tuple[str, tuple[str, ...], ast.AST]]:
    """노드마다 (둘러싼 함수, 그 함수 안의 둘러싼 ``with`` 의 식들, 노드)."""
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        scope = f"{scope}.{node.name}" if scope else node.name
        withs = ()
    yield scope, withs, node
    if isinstance(node, ast.With | ast.AsyncWith):
        for item in node.items:
            yield from _walk(item, scope, withs)
        withs = (*withs, *(ast.unparse(item.context_expr) for item in node.items))
        for statement in node.body:
            yield from _walk(statement, scope, withs)
        return
    for child in ast.iter_child_nodes(node):
        yield from _walk(child, scope, withs)


def _in_transaction(withs: tuple[str, ...]) -> bool:
    return any(".transaction(" in w or "._saving(" in w for w in withs)


def budget_writes(sources: dict[str, str]) -> set[tuple[str, str, str]]:
    """``bot_budgets`` 에 쓰는 문장의 (파일, 함수, 동사)."""
    return {
        (name, scope, " ".join(verb.upper().split()))
        for name, text in sources.items()
        if "bot_budgets" in text
        for scope, _, node in _walk(ast.parse(text))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        for verb, table in _WRITE.findall(" ".join(node.value.split()))
        if table.lower() == "bot_budgets"
    }


def self_calls(text: str, method: str) -> list[tuple[str, tuple[str, ...]]]:
    """``self.<method>(…)`` 를 부르는 (함수, 둘러싼 ``with`` 의 식들)."""
    return [
        (scope, withs)
        for scope, withs, node in _walk(ast.parse(text))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == f"self.{method}"
    ]


def transaction_openers(text: str) -> set[str]:
    """트랜잭션을 여는 메서드(``_saving`` 은 도우미라 그것을 부르는 쪽을 센다)."""
    return {
        scope
        for scope, _, node in _walk(ast.parse(text))
        if isinstance(node, ast.Attribute)
        and node.attr in ("transaction", "_saving")
        and scope != "Treasury._saving"
    }


def outside_run_to_end(text: str) -> set[str]:
    """``run_to_end`` 밖에서 쓰이거나 안에서 한 번도 불리지 않는 「감쌈」 메서드."""
    tree = ast.parse(text)
    names = {n.rpartition(".")[2] for n, why in TRANSACTIONS.items() if why == WRAPPED}
    used = Counter(
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and n.attr in names
    )
    whole = Counter(
        argument.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Await)
        and isinstance(n.value, ast.Call)
        and ast.unparse(n.value.func) == "run_to_end"
        for argument in n.value.args
        if isinstance(argument, ast.Call) and isinstance(argument.func, ast.Attribute)
    )
    return {name for name in names if not whole[name] or used[name] != whole[name]}


def unallocated_writers(sources: dict[str, str]) -> set[tuple[str, str]]:
    """``_unallocated`` 에 대입하는 (파일, 함수)."""
    return {
        (name, scope)
        for name, text in sources.items()
        if "_unallocated" in text
        for scope, _, node in _walk(ast.parse(text))
        if isinstance(node, ast.Attribute)
        and node.attr == "_unallocated"
        and isinstance(node.ctx, ast.Store)
    }


def entry_callers(
    sources: dict[str, str],
) -> tuple[Counter[tuple[str, str]], list[tuple[str, str]]]:
    """공개 메서드를 부르는 자리의 수와, 그 가운데 트랜잭션 안의 것."""
    found: Counter[tuple[str, str]] = Counter()
    inside: list[tuple[str, str]] = []
    for name, text in sources.items():
        if not any(entry in text for entry in _ENTRIES):
            continue
        for _, withs, node in _walk(ast.parse(text)):
            if isinstance(node, ast.Attribute) and node.attr in _ENTRIES:
                found[(name, node.attr)] += 1
                if _in_transaction(withs):
                    inside.append((name, node.attr))
    return found, inside


def _function(text: str, name: str) -> ast.AsyncFunctionDef:
    [found] = [
        node
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    ]
    return found


def _yields(node: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Await | ast.AsyncWith | ast.AsyncFor | ast.Yield)
        for n in ast.walk(node)
    )


def _block(function: ast.AsyncFunctionDef) -> tuple[ast.AsyncWith, list[ast.stmt]]:
    """함수의 하나뿐인 트랜잭션과 그 뒤의 문장들."""
    [at] = [i for i, s in enumerate(function.body) if isinstance(s, ast.AsyncWith)]
    block = function.body[at]
    assert isinstance(block, ast.AsyncWith)
    return block, function.body[at + 1 :]


def _stores(statement: ast.stmt) -> set[str]:
    """그 문장이 대입하는 속성과 항목의 식."""
    return {
        ast.unparse(node)
        for node in ast.walk(statement)
        if isinstance(node, ast.Attribute | ast.Subscript)
        and isinstance(node.ctx, ast.Store)
    }


def allocation_is_applied_at_once_after_the_commit(text: str) -> bool:
    """할당의 메모리 반영은 모두 트랜잭션 뒤이고 그 앞에 양보가 없다."""
    block, after = _block(_function(text, "_allocate"))
    applied = [i for i, s in enumerate(after) if _stores(s)]
    wanted = {
        "budget.allocated",
        "budget.available",
        "budget.last_updated",
        "self._budgets[bot_id]",
        "self._unallocated",
    }
    return (
        not any(_stores(s) for s in block.body)
        and set().union(*(_stores(after[i]) for i in applied)) == wanted
        and not any(_yields(s) for s in after[: max(applied) + 1])
    )


_REFUNDED = {
    "self._unallocated",
    "self._budgets.pop",
    "self._reservations.pop",
    "self._released.discard",
}
"환수가 메모리에서 바꾸는 것."


def _refunds(node: ast.AST) -> set[str]:
    """그 안에서 바꾸는 환수의 메모리."""
    names = {
        ast.unparse(n.func if isinstance(n, ast.Call) else n)
        for n in ast.walk(node)
        if isinstance(n, ast.Call)
        or (isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store))
    }
    return names & _REFUNDED


def refund_is_applied_at_once_after_the_commit(text: str) -> bool:
    """환수의 메모리는 커밋 뒤에만 바뀌고, 그 앞에 양보와 앞서 읽은 값이 없다."""
    function = _function(text, "_release_budget")
    block, after = _block(function)
    until_commit = function.body[: function.body.index(block) + 1]
    applied = [i for i, s in enumerate(after) if _refunds(s)]
    return (
        not any(_refunds(s) for s in until_commit)
        and not any(
            name in ast.unparse(s)
            for s in until_commit
            for name in ("budget.available", "budget.reserved")
        )
        and set().union(*(_refunds(after[i]) for i in applied)) == _REFUNDED
        and not any(_yields(s) for s in after[: max(applied) + 1])
    )


def share_asked_by_the_refund(text: str) -> list[tuple[str, bool, str]]:
    """삭제의 몫을 묻는 (함수, 트랜잭션 안인가, 트랜잭션의 첫 문장)."""
    block, _ = _block(_function(text, "_release_budget"))
    return [
        (scope, _in_transaction(withs), ast.unparse(block.body[0]))
        for scope, withs in self_calls(text, "_bot_awaiting_cost")
    ]


def slot_changes(text: str) -> set[str]:
    """예산의 표에 넣거나 빼는 함수."""
    return {
        scope
        for scope, _, node in _walk(ast.parse(text))
        if (
            isinstance(node, ast.Attribute | ast.Subscript)
            and not isinstance(node.ctx, ast.Load)
            and ast.unparse(node).partition("[")[0] == "self._budgets"
        )
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and ast.unparse(node.func.value) == "self._budgets"
            and node.func.attr not in ("get", "items", "values", "keys")
        )
    }


def budgets_taken_before_the_lock(text: str) -> set[str]:
    """트랜잭션을 열면서 그 밖에서 봇의 예산을 잡는 함수."""
    taken = {
        scope
        for scope, withs, node in _walk(ast.parse(text))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "self._budgets.get"
        and not _in_transaction(withs)
    }
    return {
        scope.removeprefix("Treasury.") for scope in taken & transaction_openers(text)
    }


def end_of_a_deleted_budget(text: str, name: str) -> list[str]:
    """트랜잭션의 첫 문장이 같은 예산인지의 확인이면 그 끝의 문장들."""
    [block] = [
        n for n in ast.walk(_function(text, name)) if isinstance(n, ast.AsyncWith)
    ]
    first = block.body[0]
    if (
        not isinstance(first, ast.If)
        or ast.unparse(first.test) != "self._budgets.get(bot_id) is not budget"
    ):
        return []
    return [ast.unparse(s) for s in first.body]


def deallocation_does_not_yield_from_the_check_to_the_save(text: str) -> bool:
    """회수의 확인이 트랜잭션의 첫 두 문장이고 첫 양보는 차감 뒤의 예산의 저장이다."""
    block, after = _block(_function(text, "_deallocate"))
    first = next(i for i, s in enumerate(block.body) if _yields(s))
    head = block.body[:first]
    return (
        ast.unparse(head[0])
        == "moved = movable(amount, budget.available, *_sums(budget))"
        and isinstance(head[1], ast.If)
        and ast.unparse(head[1].test) == "moved is None"
        and {"budget.allocated", "budget.available", "self._unallocated"}
        <= set().union(*(_stores(s) for s in head))
        and ast.unparse(block.body[first]) == "await self._save_budget(budget)"
        and not any(_stores(s) for s in [*block.body[first:], *after])
    )


def lines_missing(text: str) -> list[str]:
    """봇의 줄 밖에서 ``_allocate`` 나 ``_deallocate`` 를 부르는 함수."""
    missing = []
    for method in ("_allocate", "_deallocate", "_apply_budget_diff"):
        for scope, withs in self_calls(text, method):
            if scope == "Treasury._apply_budget_diff":
                continue
            if not any("self._bot_line(" in w for w in withs):
                missing.append(scope)
    return missing


def state_columns(text: str) -> set[str]:
    """계좌 상태의 저장 문장이 적는 열."""
    [statement] = [
        node.value
        for node in ast.walk(_function(text, "_save_state"))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "INSERT INTO treasury_state" in node.value
    ]
    columns = statement.split("(", 1)[1].split(")", 1)[0]
    return {column.strip() for column in columns.split(",")}


def _edited(old: str, new: str) -> str:
    text = _sources()[_TREASURY]
    assert text.count(old) == 1, old
    return text.replace(old, new)


# ── 지금의 소스 ──


def test_only_the_save_and_the_refund_write_the_budget_rows() -> None:
    assert budget_writes(_sources()) == {
        (_TREASURY, "Treasury._save_budget", "INSERT INTO"),
        (_TREASURY, "Treasury._release_budget", "DELETE FROM"),
    }


def test_every_budget_save_runs_inside_a_transaction() -> None:
    text = _sources()[_TREASURY]
    outside = [s for s, w in self_calls(text, "_save_budget") if not _in_transaction(w)]
    assert outside == ["Treasury._persist_fill_settlement"]
    settling = self_calls(text, "_persist_fill_settlement")
    assert [s for s, _ in settling] == ["Treasury._settle_fill"]
    assert all(_in_transaction(w) for _, w in settling)


def test_every_reservation_save_runs_inside_a_transaction() -> None:
    saves = self_calls(_sources()[_TREASURY], "_persist_reservation")
    outside = [scope for scope, withs in saves if not _in_transaction(withs)]
    assert outside == ["Treasury._persist_fill_settlement"]


def test_every_transaction_is_listed_and_the_wrapped_ones_run_to_their_end() -> None:
    text = _sources()[_TREASURY]
    assert transaction_openers(text) == set(TRANSACTIONS)
    assert outside_run_to_end(text) == set()
    assert all(why.strip() for why in TRANSACTIONS.values())


def test_only_the_listed_functions_assign_the_unallocated_money() -> None:
    assert unallocated_writers(_sources()) == {(_TREASURY, s) for s in UNALLOCATED}


def test_only_the_listed_places_change_a_budget_and_none_is_in_a_transaction() -> None:
    assert entry_callers(_sources()) == (CALLERS, [])


def test_allocation_reaches_memory_right_after_the_commit() -> None:
    assert allocation_is_applied_at_once_after_the_commit(_sources()[_TREASURY])


def test_the_refund_reaches_memory_right_after_the_commit() -> None:
    assert refund_is_applied_at_once_after_the_commit(_sources()[_TREASURY])


def test_the_refund_asks_the_share_first_in_its_transaction() -> None:
    asked = "awaiting = await self._bot_awaiting_cost(bot_id) if live else 0.0"
    assert share_asked_by_the_refund(_sources()[_TREASURY]) == [
        ("Treasury._release_budget", True, asked)
    ]


def test_a_budget_taken_before_the_lock_is_checked_after_it() -> None:
    text = _sources()[_TREASURY]
    assert slot_changes(text) == SLOTS
    assert budgets_taken_before_the_lock(text) == {*LATE, *IN_LINE}
    for name, end in LATE.items():
        assert end_of_a_deleted_budget(text, name) == [end]


def test_deallocation_takes_the_money_before_its_first_wait() -> None:
    assert deallocation_does_not_yield_from_the_check_to_the_save(_sources()[_TREASURY])


def test_allocate_and_deallocate_run_inside_the_line_of_the_bot() -> None:
    assert lines_missing(_sources()[_TREASURY]) == []


def test_the_account_state_has_no_budget_or_unallocated_column() -> None:
    columns = state_columns(_sources()[_TREASURY])
    assert "account_balance" in columns
    assert not {
        c for c in columns if re.search("alloc|available|reserved|spent|returned", c)
    }


# ── 대조군 ──

_AFTER_COMMIT = '            await self._log_transaction(bot_id, "allocate", moved)\n'
_CHECKED = (
    "            before = replace(budget)\n            budget.allocated -= moved\n"
)


def test_control_another_statement_writing_the_budget_rows_is_caught() -> None:
    sources = _sources()
    sources["src/ante/bot/manager.py"] += (
        '\n\nX = "UPDATE bot_budgets SET allocated = 0"\n'
    )
    assert (
        "src/ante/bot/manager.py",
        "",
        "UPDATE",
    ) in budget_writes(sources)


def test_control_a_save_outside_a_transaction_is_caught() -> None:
    text = _sources()[_TREASURY] + (
        "\n\nclass Other:\n    async def save(self):\n"
        "        await self._save_budget(1)\n"
    )
    saves = self_calls(text, "_save_budget")
    assert [s for s, w in saves if not _in_transaction(w)][-1] == "Other.save"


@pytest.mark.parametrize("opener", ["_db.transaction()", "_saving(print)"])
def test_control_another_transaction_is_caught(opener: str) -> None:
    text = _sources()[_TREASURY] + (
        "\n\nclass Other:\n    async def save(self):\n"
        f"        async with self.{opener}:\n            pass\n"
    )
    assert transaction_openers(text) - set(TRANSACTIONS) == {"Other.save"}


def test_control_a_wrapped_save_outside_run_to_end_is_caught() -> None:
    text = _edited(
        "await run_to_end(self._release(bot_id, order_id))",
        "await self._release(bot_id, order_id)",
    )
    assert outside_run_to_end(text) == {"_release"}
    text = _sources()[_TREASURY] + (
        "\n\nclass Other:\n    async def save(self):\n"
        "        await self._settle_fill(1)\n"
    )
    assert outside_run_to_end(text) == {"_settle_fill"}


def test_control_another_caller_or_writer_is_caught() -> None:
    sources = _sources()
    sources["src/ante/bot/manager.py"] += (
        "\n\nasync def _give(db, treasury):\n"
        "    treasury._unallocated = 0\n"
        "    async with db.transaction():\n"
        "        async with treasury.line:\n"
        "            await treasury.allocate('b', 1.0)\n"
    )
    found, inside = entry_callers(sources)
    assert found != CALLERS
    assert inside == [("src/ante/bot/manager.py", "allocate")]
    assert ("src/ante/bot/manager.py", "_give") in unallocated_writers(sources)


@pytest.mark.parametrize(
    "extra",
    [
        "        await asyncio.sleep(0)\n",
        "            self._unallocated -= amount\n",
    ],
    ids=["a_wait_before_memory", "memory_before_the_commit"],
)
def test_control_allocation_not_applied_right_after_the_commit_is_caught(
    extra: str,
) -> None:
    text = _edited(_AFTER_COMMIT, _AFTER_COMMIT + extra)
    assert not allocation_is_applied_at_once_after_the_commit(text)


_POPPED = "        self._budgets.pop(bot_id, None)\n"
_CREDIT = "        self._unallocated += held - awaiting if live else released\n"
_HELD = "        held = budget.available + budget.reserved\n"
_OPENED = "        live = self._is_live()\n        async with self._db.transaction():\n"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (_POPPED, "        await asyncio.sleep(0)\n" + _POPPED),
        (_CREDIT + _POPPED, _CREDIT + "        await self._save_state()\n" + _POPPED),
        (_OPENED, _POPPED + _OPENED),
        (_OPENED, _OPENED + "            self._unallocated += 1.0\n"),
        (_OPENED, _HELD + _OPENED),
        (_POPPED, ""),
    ],
    ids=[
        "a_wait_before_memory",
        "a_save_between",
        "budget_taken_before",
        "credited_inside",
        "value_read_before",
        "budget_left",
    ],
)
def test_control_a_refund_not_applied_right_after_the_commit_is_caught(
    old: str, new: str
) -> None:
    assert not refund_is_applied_at_once_after_the_commit(_edited(old, new))


def test_control_a_share_asked_elsewhere_is_caught() -> None:
    ask = "awaiting = await self._bot_awaiting_cost(bot_id) if live else 0.0\n"
    moved = _edited(f"{_OPENED}            {ask}", f"        {ask}{_OPENED}")
    [(_, inside, _)] = share_asked_by_the_refund(moved)
    assert not inside


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        (
            "_reserve",
            "is not budget:\n                    return False\n",
            "is None:\n                    return False\n",
        ),
        (
            "_reserve",
            "is not budget:\n                    return False\n",
            "is not budget:\n                    return True\n",
        ),
        (
            "_settle_fill",
            "                if self._budgets.get(bot_id) is not budget:\n"
            "                    return\n",
            "",
        ),
    ],
    ids=["only_there", "approved", "not_checked"],
)
def test_control_a_deleted_budget_that_is_used_is_caught(
    name: str, old: str, new: str
) -> None:
    assert end_of_a_deleted_budget(_edited(old, new), name) != [LATE[name]]


def test_control_a_release_that_takes_the_budget_before_the_lock_is_caught() -> None:
    line = "                budget = self._budgets.get(bot_id)\n"
    share = "                awaiting = await self._awaiting_cost(order_id)\n"
    opened = "            async with self._db.transaction():\n" + share
    text = _edited(opened + line, line.removeprefix("    ") + opened)
    assert budgets_taken_before_the_lock(text) - {*LATE, *IN_LINE} == {"_release"}


def test_control_another_place_that_puts_a_budget_back_is_caught() -> None:
    text = _sources()[_TREASURY] + (
        "\n\nclass Other:\n    def back(self, bot_id, budget):\n"
        "        self._budgets[bot_id] = budget\n"
    )
    assert slot_changes(text) - SLOTS == {"Other.back"}


def test_control_a_wait_between_the_check_and_the_deallocation_is_caught() -> None:
    text = _edited(_CHECKED, "            await asyncio.sleep(0)\n" + _CHECKED)
    assert not deallocation_does_not_yield_from_the_check_to_the_save(text)


def test_control_an_allocation_outside_the_line_is_caught() -> None:
    text = _sources()[_TREASURY] + (
        "\n\nclass Other:\n    async def give(self):\n"
        "        await self._allocate('b', 1.0)\n"
    )
    assert lines_missing(text) == ["Other.give"]


def test_control_a_budget_column_in_the_account_state_is_caught() -> None:
    text = _edited(
        "(account_id, account_balance, purchasable_amount,\n"
        "                total_evaluation, currency,",
        "(account_id, unallocated, purchasable_amount,\n"
        "                total_evaluation, currency,",
    )
    assert "unallocated" in state_columns(text)
