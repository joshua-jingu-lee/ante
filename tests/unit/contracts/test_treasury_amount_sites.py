"""예산의 셈과 금액의 견줌이 정해진 자리를 지나는 것을 잠그는 구조 테스트 (#3944).

- **바꾸는 자리**: 봇의 가용과 예약에 대입하거나 예약의 항목을 바꾸는 함수는
  ``CHANGERS`` 의 것뿐이다. 남이 다시 세는 ``HELPERS`` 와 통째로 지우는 ``WHOLE`` 을
  빼고는 저마다 마지막 변경의 뒤, 다음 양보와 저장과 되돌림의 기준이 되는 복사의 앞에
  ``_recount`` 가 있다.
- **표지**: 어긋난 값의 표지를 적는 것은 적재뿐이고, 지우는 것은 다시 적재할 때의 비움과
  삭제뿐이다.
- **미할당**: 더하고 빼는 자리의 뒤, 다음 양보의 앞에 가상의 다시 세기가 있다.
- **견줌**: 가용이나 미할당을 견주는 식은 ``movable`` 의 밖에 ``COMPARED`` 의 것뿐이다.

알려진 한계: 이름과 줄의 차례로 본다. 뒤쪽 대조군은 실제 소스를 한 곳 바꿔 판정이
달라지는지 본다.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator

import pytest

from tests.unit.contracts.test_treasury_budget_writes import (
    _TREASURY,
    _edited,
    _sources,
    _walk,
)

FUNDS = {"available", "reserved"}
HELPERS = {
    "_revert_budget",
    "_restore_reservation",
    "_settle_buy_fill",
    "_settle_buy_full_fill",
}
"부르는 쪽이 다시 세는 함수. 부르는 자리를 변경으로 본다."
WHOLE = {"_release_budget", "load_from_db"}
"예산과 항목을 통째로 지워 다시 셀 봇이 남지 않는 함수."
COUNTED = {
    "_allocate",
    "_deallocate",
    "_deallocate.undo",
    "_reserve",
    "_release",
    "_release.undo",
    "_release_bot_reservations",
    "_apply_fill_settlement",
    "_settle_fill",
    "_load_from_db",
}
"스스로 다시 세는 함수."
NOT_COUNTED = HELPERS | WHOLE | {"__init__", "_recount", "_kept_share"}
"다시 세지 않는 함수. ``_kept_share`` 는 ``_revert_budget`` 에 줄 복사본만 만든다."
CHANGERS = COUNTED | NOT_COUNTED
UNALLOCATED = {"_allocate", "_deallocate", "_deallocate.undo", "_release_budget"}
"미할당을 더하고 빼는 함수. 나머지 대입은 산식이다."
COMPARED = {
    (_TREASURY, "Treasury.get_summary"): "증권사의 매수 가능 금액과의 표지",
    (_TREASURY, "Treasury._counted"): "0의 맞춤. 셈한 값을 0과 허용 오차로 견준다",
}
"가용이나 미할당을 직접 견주는 함수와 그 까닭."

type Event = tuple[int, int, str]


def _called(node: ast.AST) -> str:
    return ast.unparse(node.func) if isinstance(node, ast.Call) else ""


def _kinds(node: ast.AST) -> Iterator[str]:
    """노드 하나가 뜻하는 일."""
    stored = isinstance(node, ast.Attribute | ast.Subscript) and not isinstance(
        node.ctx, ast.Load
    )
    target = ast.unparse(node) if stored else ""
    call = _called(node)
    if isinstance(node, ast.Attribute) and stored and node.attr in FUNDS:
        yield "funds"
    if call == "replace" and isinstance(node, ast.Call):
        yield (
            "funds"
            if FUNDS & {str(keyword.arg) for keyword in node.keywords}
            else "copy"
        )
    if call == "setattr":
        yield "funds"
    if target.partition("[")[0] == "self._reservations":
        yield "entry"
    if call.startswith("self._reservations.") and call.rpartition(".")[2] not in (
        "get",
        "items",
        "values",
        "keys",
    ):
        yield "entry"
    if call.removeprefix("self.") in HELPERS:
        yield "funds"
    if call == "self._recount":
        yield "recount"
    if target == "self._unallocated":
        yield "unallocated"
    if call == "self._recount_unallocated":
        yield "formula"
    if isinstance(node, ast.Await | ast.AsyncWith):
        yield "wait"
    if call == "self._save_budget":
        yield "save"


def events(text: str) -> dict[str, list[str]]:
    """``Treasury`` 의 함수마다 일의 차례. 안의 함수는 따로 센다."""
    found: dict[str, list[Event]] = {}
    for scope, _, node in _walk(ast.parse(text)):
        if not scope.startswith("Treasury."):
            continue
        for kind in _kinds(node):
            line, column = node.lineno, node.col_offset  # type: ignore[attr-defined]
            if kind == "funds" and isinstance(node, ast.Attribute):
                column = -1
            name = scope.removeprefix("Treasury.")
            found.setdefault(name, []).append((line, column, kind))
    return {name: [kind for *_, kind in sorted(seen)] for name, seen in found.items()}


def changers(text: str) -> set[str]:
    return {
        name for name, seen in events(text).items() if {"funds", "entry"} & set(seen)
    }


def not_recounted(text: str) -> set[str]:
    """바꾼 뒤 다시 세지 않은 채 양보하거나 저장하거나 복사하거나 끝나는 함수."""
    bad = set()
    for name, seen in events(text).items():
        if name in NOT_COUNTED:
            continue
        funds = entry = False
        for kind in [*seen, "end"]:
            if kind == "funds":
                funds = True
            elif kind == "entry":
                entry = True
            elif kind == "recount":
                funds = entry = False
            elif kind in ("wait", "save", "end") and (funds or entry):
                bad.add(name)
            elif kind == "copy" and funds:
                bad.add(name)
    return bad


def formula_missing(text: str) -> set[str]:
    """미할당을 더하고 뺀 뒤 가상의 다시 세기가 없이 양보하거나 끝나는 함수."""
    bad = set()
    for name, seen in events(text).items():
        if name in ("__init__", "_recalculate_unallocated"):
            continue
        moved = False
        for kind in [*seen, "end"]:
            if kind == "unallocated":
                moved = True
            elif kind == "formula":
                moved = False
            elif kind in ("wait", "save", "end") and moved:
                bad.add(name)
    return bad


def drift_marks(text: str) -> set[tuple[str, str]]:
    """어긋난 값의 표지를 바꾸는 (함수, 꼴)과 그 표지를 적는 함수를 부르는 자리."""
    found = set()
    for scope, _, node in _walk(ast.parse(text)):
        call = _called(node)
        if call == "self._mark_drifted" or call.startswith("self._drifted."):
            found.add((scope, call.rpartition(".")[2]))
        elif (
            isinstance(node, ast.Attribute)
            and ast.unparse(node) == "self._drifted"
            and not isinstance(node.ctx, ast.Load)
        ):
            found.add((scope, "store"))
    return found


def _mentions(node: ast.AST) -> bool:
    """``movable`` 이나 ``slack`` 의 인자가 아닌 자리에 가용이나 미할당이 있는가."""
    if _called(node) in ("movable", "slack"):
        return False
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    if name in ("available", "total_available", "unallocated", "_unallocated"):
        return True
    return any(map(_mentions, ast.iter_child_nodes(node)))


def comparisons(sources: dict[str, str]) -> set[tuple[str, str]]:
    """가용이나 미할당을 견주는 (파일, 함수). ``max`` 와 ``min`` 도 견줌으로 본다."""
    return {
        (path, scope)
        for path, text in sources.items()
        if "available" in text or "unallocated" in text
        for scope, _, node in _walk(ast.parse(text))
        if (isinstance(node, ast.Compare) or _called(node) in ("max", "min"))
        and _mentions(node)
    }


def fund_writers_elsewhere(sources: dict[str, str]) -> set[tuple[str, str]]:
    """자금 관리의 밖에서 남의 가용이나 예약이나 항목에 대입하는 (파일, 함수)."""
    return {
        (path, scope)
        for path, text in sources.items()
        if path != _TREASURY
        for scope, _, node in _walk(ast.parse(text))
        if isinstance(node, ast.Attribute)
        and not isinstance(node.ctx, ast.Load)
        and node.attr in {*FUNDS, "_reservations"}
        and ast.unparse(node.value) != "self"
    }


# ── 지금의 소스 ──


def test_only_the_listed_functions_change_the_funds_and_the_entries() -> None:
    assert changers(_sources()[_TREASURY]) == CHANGERS
    assert fund_writers_elsewhere(_sources()) == set()


def test_every_change_is_recounted_before_it_is_seen() -> None:
    text = _sources()[_TREASURY]
    assert not_recounted(text) == set()
    assert {n for n, seen in events(text).items() if "recount" in seen} == COUNTED


def test_the_mark_of_a_drift_is_made_by_the_load_only() -> None:
    assert drift_marks(_sources()[_TREASURY]) == {
        ("Treasury.__init__", "store"),
        ("Treasury._mark_drifted", "add"),
        ("Treasury._load_from_db", "_mark_drifted"),
        ("Treasury.load_from_db", "clear"),
        ("Treasury._release_budget", "store"),
    }


def test_every_move_of_the_unallocated_is_followed_by_the_formula() -> None:
    text = _sources()[_TREASURY]
    assert formula_missing(text) == set()
    assert {n for n, seen in events(text).items() if "formula" in seen} == UNALLOCATED


def test_the_funds_are_compared_in_one_function() -> None:
    assert comparisons(_sources()) == set(COMPARED)
    assert all(COMPARED.values())


# ── 대조군 ──

_SAVED = (
    "            self._recount(saved)\n            await self._save_budget(saved)\n"
)
_TAKEN = (
    "        self._recount(budget)\n"
    "        after = replace(budget)\n"
    "\n"
    "        try:\n"
    "            async with self._db.transaction():\n"
)
_UNDONE = (
    "                self._restore_reservation(order_id, previous, False)\n"
    "                self._recount(budget)\n"
)


@pytest.mark.parametrize(
    ("old", "new", "name"),
    [
        (_SAVED, _SAVED.partition("\n")[2], "_allocate"),
        (_SAVED, "".join(reversed(_SAVED.splitlines(True))), "_allocate"),
        (_TAKEN, _TAKEN.partition("\n")[2], "_reserve"),
        (_TAKEN, "        after = replace(budget)\n        self._recount(budget)\n"
         + _TAKEN.split("\n", 2)[2], "_reserve"),
        (_UNDONE, _UNDONE.partition("\n")[0] + "\n", "_reserve"),
        (_UNDONE, "".join(reversed(_UNDONE.splitlines(True))), "_reserve"),
        (
            "        self._recount(budget)\n        budget.last_updated = clock",
            "        budget.last_updated = clock",
            "_apply_fill_settlement",
        ),
        ("            self._recount(budget)\n        self._warn", "        self._warn",
         "_load_from_db"),
    ],
    ids=[
        "allocation_not_counted",
        "counted_after_the_save",
        "reservation_not_counted",
        "counted_after_the_copy",
        "undo_not_counted",
        "undo_counted_before_the_entry",
        "settlement_not_counted",
        "load_not_counted",
    ],
)  # fmt: skip
def test_control_a_change_that_is_not_recounted_is_caught(
    old: str, new: str, name: str
) -> None:
    text = _edited(old, new)
    counted = {n for n, seen in events(text).items() if "recount" in seen}
    assert name in not_recounted(text) | (COUNTED - counted)


def test_control_another_changer_is_caught() -> None:
    text = _edited(
        "    def list_budgets(self)",
        "    def give(self, budget: BotBudget) -> None:\n"
        "        budget.available += 1\n\n"
        "    def list_budgets(self)",
    )
    assert changers(text) - CHANGERS == {"give"}
    assert not_recounted(text) == {"give"}
    sources = _sources()
    sources["src/ante/bot/manager.py"] += (
        "\n\ndef _give(budget):\n    budget.available = 1\n"
    )
    assert fund_writers_elsewhere(sources) == {("src/ante/bot/manager.py", "_give")}


def test_control_a_mark_made_or_dropped_elsewhere_is_caught() -> None:
    known = drift_marks(_sources()[_TREASURY])
    kept = "        self._reservations[order_id] = (bot_id, moved)\n"
    for line in (
        "        self._drifted.clear()\n",
        "        self._mark_drifted(budget)\n",
        "        self._drifted = set()\n",
    ):
        text = _edited(kept, kept + line)
        [(scope, _)] = drift_marks(text) - known
        assert scope == "Treasury._reserve"


@pytest.mark.parametrize(
    ("old", "new", "name"),
    [
        (
            "        self._unallocated -= moved\n        self._recount_unallocated()\n",
            "        self._unallocated -= moved\n",
            "_allocate",
        ),
        (
            "            self._recount_unallocated()\n            idle = ",
            "            idle = ",
            "_deallocate",
        ),
        (
            "        self._recount_unallocated()\n\n        await self._save_state()\n",
            "\n        await self._save_state()\n        self._recount_unallocated()\n",
            "_release_budget",
        ),
    ],
)
def test_control_a_move_without_the_formula_is_caught(
    old: str, new: str, name: str
) -> None:
    assert formula_missing(_edited(old, new)) == {name}


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            _TREASURY,
            "movable(amount, budget.available, *_sums(budget))\n"
            "            if moved is None:",
            "amount\n            if budget.available < amount:",
        ),
        (
            _TREASURY,
            "movable(diff, self._unallocated, self._account_balance) is None:",
            "self._unallocated < diff:",
        ),
        (
            "src/ante/approval/handlers.py",
            "movable(amount_diff, unallocated, treasury.account_balance) is None",
            "amount_diff > unallocated",
        ),
    ],
    ids=["deallocate", "increase", "approval"],
)
def test_control_a_comparison_of_the_old_shape_is_caught(
    path: str, old: str, new: str
) -> None:
    sources = _sources()
    assert sources[path].count(old) == 1
    sources[path] = sources[path].replace(old, new)
    [(found, _)] = comparisons(sources) - set(COMPARED)
    assert found == path
