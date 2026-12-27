"""총 노출의 입력과 스냅샷의 구조가 기대는 자리를 소스에서 본다 (#3955).

- 외부 평가액에 대입하는 함수는 닫힌 집합이고, 실전의 자리는 바로 다음 문장이 짝의
  대입이다. 짝을 적는 자리는 그 하나다.
- 새 주문의 문맥의 총 노출과 총 자산은 ``_exposure_inputs`` 에서만 오고, 그 함수가
  매수에 주는 것은 ``get_exposure_inputs`` 뿐이다.
- 기한의 식은 ``_sync_overdue`` 하나에만 있다.
- 동기화는 계좌마다 루프 하나에서만 돌아 겹치지 않는다.
- 스냅샷의 두 저장이 ``_snapshot_assets`` 의 값을 적는다.

뒤쪽 대조군은 자리 하나를 바꾼 소스에서 검사가 실패하는지 본다.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[3] / "src" / "ante"
TREASURY, ENGINE = "treasury/treasury.py", "rule/engine.py"
EXTERNAL, PAIR = "_external_eval_amount", "_whole_sync"
type Functions = dict[str, ast.FunctionDef | ast.AsyncFunctionDef]


def _source(path: str) -> str:
    return (_SRC / path).read_text(encoding="utf-8")


def _functions(source: str) -> Functions:
    return {
        node.name: node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _sets(statement: ast.stmt, name: str) -> bool:
    if isinstance(statement, ast.Assign):
        targets = statement.targets
    elif isinstance(statement, ast.AnnAssign | ast.AugAssign):
        targets = [statement.target]
    else:
        return False
    return any(
        isinstance(node, ast.Attribute) and node.attr == name
        for target in targets
        for node in ast.walk(target)
    )


def _setters(functions: Functions, name: str) -> set[str]:
    return {
        where
        for where, function in functions.items()
        for node in ast.walk(function)
        if isinstance(node, ast.stmt) and _sets(node, name)
    }


def _calls(node: ast.AST) -> list[str]:
    return [
        call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
    ]


def check_pair(source: str) -> None:
    functions = _functions(source)
    assert _setters(functions, EXTERNAL) == {
        "__init__",
        "_do_sync",
        "_do_sync_virtual",
        "_load_from_db",
    }
    assert _setters(functions, PAIR) == {"__init__", "_do_sync"}
    kept = {
        where
        for where, function in functions.items()
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute) and node.attr == "_own_prices"
    }
    assert kept == {"__init__", "_do_sync"}
    body = functions["_do_sync"].body
    [at] = [n for n, statement in enumerate(body) if _sets(statement, EXTERNAL)]
    assert _sets(body[at + 1], PAIR)
    for statement in body[at : at + 2]:
        assert not any(isinstance(node, ast.Await) for node in ast.walk(statement))


def check_deadline(source: str) -> None:
    functions = _functions(source)
    doubled = {
        where
        for where, function in functions.items()
        for node in ast.walk(function)
        if isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Mult)
        and any(
            isinstance(side, ast.Constant) and side.value == 2
            for side in (node.left, node.right)
        )
    }
    assert doubled == {"_sync_overdue"}
    readers = {
        where
        for where, function in functions.items()
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute)
        and node.attr == "_sync_interval_seconds"
        and isinstance(node.ctx, ast.Load)
    }
    assert readers == {"_sync_overdue"}
    users = {where for where, f in functions.items() if "_sync_overdue" in _calls(f)}
    assert users == {
        "get_synced_price",
        "get_last_sync_coverage",
        "get_exposure_inputs",
        "_tell_sync_health",
    }


def check_no_overlap(source: str) -> None:
    """계좌의 동기화는 루프 하나에서만 돌고, 도는 루프가 있으면 새로 띄우지 않는다."""
    functions = _functions(source)

    def callers(name: str) -> set[str]:
        return {where for where, f in functions.items() if name in _calls(f)}

    assert callers("_do_sync") == {"_sync_loop"}
    assert callers("_sync_loop") == {"start_sync"}
    assert callers("sync_balance") == {"_do_sync"}
    guard = functions["start_sync"].body[1]
    assert isinstance(guard, ast.If)
    assert ast.unparse(guard.test) == "self._sync_task and (not self._sync_task.done())"
    assert isinstance(guard.body[-1], ast.Return)


def test_no_other_module_runs_a_sync() -> None:
    inside = ("_do_sync", "_sync_loop", "sync_balance")
    outside = {
        (path.relative_to(_SRC).as_posix(), name)
        for path in _SRC.rglob("*.py")
        if path != _SRC / TREASURY
        for name in inside
        if name in _calls(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert outside == set()


def check_snapshot(source: str) -> None:
    functions = _functions(source)
    for name in ("save_daily_snapshot", "take_snapshot"):
        called = _calls(functions[name])
        assert called.count("_snapshot_assets") == 1
        assert "get_summary" not in called
    written = [
        where
        for where, function in functions.items()
        for node in ast.walk(function)
        if isinstance(node, ast.Constant)
        and "INSERT INTO treasury_daily_snapshots" in str(node.value)
    ]
    assert sorted(written) == ["save_daily_snapshot", "take_snapshot"]


def check_context(source: str) -> None:
    functions = _functions(source)
    order = functions["_on_order_request"]
    [context] = [
        node
        for node in ast.walk(order)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "RuleContext"
    ]
    given = {k.arg: ast.unparse(k.value) for k in context.keywords}
    names = ("total_exposure", "total_asset", "exposure_unavailable")
    assert {name: given[name] for name in names} == {name: name for name in names}
    stores = [
        node
        for node in ast.walk(order)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Store)
        and node.id in names
    ]
    assert len(stores) == len(names)
    [assigned] = [
        node
        for node in ast.walk(order)
        if isinstance(node, ast.Assign) and stores[0] in ast.walk(node)
    ]
    assert _calls(assigned.value) == ["_exposure_inputs"]
    asked = {w for w, f in functions.items() if "get_exposure_inputs" in _calls(f)}
    assert asked == {"_exposure_inputs"}
    users = {w for w, f in functions.items() if "_exposure_inputs" in _calls(f)}
    assert users == {"_on_order_request"}
    [branch] = [
        node
        for node in ast.walk(functions["_exposure_inputs"])
        if isinstance(node, ast.If)
    ]
    assert ast.unparse(branch.test) == "side == 'sell'"
    [last] = functions["_exposure_inputs"].body[-1:]
    assert isinstance(last, ast.Return) and last.value is not None
    assert _calls(last.value) == ["get_exposure_inputs"]


type Check = Callable[[str], None]
CHECKS: tuple[tuple[Check, str], ...] = (
    (check_pair, TREASURY),
    (check_deadline, TREASURY),
    (check_snapshot, TREASURY),
    (check_no_overlap, TREASURY),
    (check_context, ENGINE),
)


@pytest.mark.parametrize(("check", "path"), CHECKS)
def test_the_sources_keep_the_sites(check: Check, path: str) -> None:
    check(_source(path))


_SET = "        self._external_eval_amount = external_eval\n"
CONTROLS: tuple[tuple[Check, str, str, str], ...] = (
    (check_pair, TREASURY, _SET, f"{_SET}        await self._save_state()\n"),
    (
        check_pair,
        TREASURY,
        "        self._total_profit_loss = balance_data.get(\n",
        "        self._whole_sync = None\n"
        "        self._total_profit_loss = balance_data.get(\n",
    ),
    (
        check_deadline,
        TREASURY,
        "    def _record_synced_price(",
        "    def _other(self) -> float:\n        return 2 * 1.0\n\n"
        "    def _record_synced_price(",
    ),
    (
        check_no_overlap,
        TREASURY,
        "        if self._sync_task and not self._sync_task.done():\n"
        "            logger",
        "        if self._sync_task is None:\n            logger",
    ),
    (
        check_snapshot,
        TREASURY,
        "assets = self._snapshot_assets(event.report_date)",
        "assets = self.get_summary()",
    ),
    (
        check_context,
        ENGINE,
        "            total_exposure=total_exposure,\n",
        '            total_exposure=treasury_data["total_exposure"],\n',
    ),
    (check_context, ENGINE, 'if side == "sell":', 'if side != "":'),
)


@pytest.mark.parametrize(("check", "path", "old", "new"), CONTROLS)
def test_control_one_changed_site_fails(
    check: Check, path: str, old: str, new: str
) -> None:
    source = _source(path)
    assert source.count(old) == 1, old
    with pytest.raises(AssertionError):
        check(source.replace(old, new))
