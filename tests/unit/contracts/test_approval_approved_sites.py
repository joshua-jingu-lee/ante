"""결재가 승인의 상태가 되는 길은 전결과 승인 둘뿐임을 잠그는 구조 테스트 (#3924).

- 승인의 상태의 값을 적는 자리는 ``create`` 와 ``approve`` 에 하나씩이다.
- ``create`` 의 승인은 전결의 판정이 참일 때만이다. 다른 조건은 판정을 좁히기만 한다.
- ``approvals`` 표에 상태를 쓰는 문장은 닫힌 목록이고, 저장하는 상태는 전이 함수의
  결과다. 새 행의 상태는 요청의 것이다.
- 승인된 요청을 실행하는 함수를 부르는 자리는 ``create`` 와 ``approve`` 다.

전이 함수를 부르는 자리의 표는 ``test_approval_status_assignments.py`` 에 있다. 표의
이름을 끼워 넣은 문장은 보지 못한다. 뒤쪽 대조군은 실제 소스를 한 곳 바꿔 본다.
"""

from __future__ import annotations

import ast
import re
from collections import Counter

import pytest

from tests.unit.contracts.test_auto_approve_limit_sites import (
    _changed,
    _function,
    _sites,
    _sources,
    _values_of,
    calls,
)

_SERVICE = "src/ante/approval/service.py"
_MODELS = "src/ante/approval/models.py"
_CREATE = "ApprovalService.create"
_APPROVE = "ApprovalService.approve"
_INSERT = "ApprovalService._persist_request"
_JUDGED = "await self._auto_approve.should_auto_approve(type, params)"

TWO_WAYS = Counter({(_SERVICE, _CREATE): 1, (_SERVICE, _APPROVE): 1})
UPDATES = {
    f"ApprovalService.{name}"
    for name in (
        "approve",
        "reject",
        "reopen",
        "cancel",
        "hold",
        "resume",
        "_expire_one",
        "cancel_invalid_type_request",
        "_execute_approved",
    )
}
_OTHER_COLUMNS = re.compile(
    r"\bSET\b(?:(?!\bstatus\b|\bWHERE\b).)*\bWHERE\b", re.I | re.S
)
"상태를 고치지 않는 ``UPDATE`` 의 ``SET`` 절."

_WRITE = re.compile(r"\b(INSERT|REPLACE|UPDATE)\b[^;]*?\bapprovals\b", re.I)


def approved_sites(sources: dict[str, str]) -> Counter[tuple[str, str]]:
    """승인의 상태를 열거의 값이나 글로 적은 자리. 어휘의 파일은 뺀다."""
    out: Counter[tuple[str, str]] = Counter()
    for word in ("APPROVED", "approved"):
        for name, scope, node in _sites(sources, word):
            if name == _MODELS:
                continue
            named = (
                isinstance(node, ast.Attribute)
                and node.attr == word == "APPROVED"
                and ast.unparse(node.value) != "HistoryAction"
            )
            text = isinstance(node, ast.Constant) and (
                node.value == word
                or (isinstance(node.value, str) and f"'{word}'" in node.value)
            )
            if named or text:
                out[(name, scope)] += 1
    return out


def creation_faults(source: str) -> list[str]:
    """``create`` 의 승인이 전결의 판정에만 기대는 꼴에서 벗어난 점."""
    function = _function(source, _CREATE)
    values = _values_of(function, "auto_approved")
    if len(values) != 1 or values[0] is None:
        return [f"판정을 한 번 넣지 않는다: {len(values)}"]
    verdict = values[0]
    terms = (
        verdict.values
        if isinstance(verdict, ast.BoolOp) and isinstance(verdict.op, ast.And)
        else [verdict]
    )
    faults = []
    if ast.unparse(terms[0]) != _JUDGED:
        faults.append(f"첫 항이 전결의 판정이 아니다: {ast.unparse(terms[0])}")
    guarded = [
        node
        for branch in ast.walk(function)
        if isinstance(branch, ast.If) and ast.unparse(branch.test) == "auto_approved"
        for part in branch.body
        for node in ast.walk(part)
    ]
    for name in ("_transition_status", "_execute_approved"):
        inside = [n for n in guarded if isinstance(n, ast.Call) and name in _callee(n)]
        every = [
            n
            for n in ast.walk(function)
            if isinstance(n, ast.Call) and name in _callee(n)
        ]
        if len(inside) != 1 or len(every) != 1:
            faults.append(f"{name} 이 판정의 안에 하나가 아니다")
    return faults


def _callee(call: ast.Call) -> str:
    return ast.unparse(call.func)


def _origin(function: ast.AST, text: str, values: ast.expr | None) -> str:
    """문장이 저장하는 상태의 식. 이름이면 거기에 넣는 함수의 이름이다."""
    items = values.elts if isinstance(values, ast.Tuple) else []
    if re.search(r"\bUPDATE approvals\s+SET status = \?,", text) and items:
        if isinstance(items[0], ast.Name):
            put = _values_of(function, items[0].id)
            made = {_callee(v) if isinstance(v, ast.Call) else "?" for v in put}
            return ",".join(sorted(made))
    elif "(id, type, status," in text and len(items) > 2:
        return ast.unparse(items[2])
    return "?"


def status_writes(sources: dict[str, str]) -> dict[tuple[str, str], set[str]]:
    """``approvals`` 의 상태를 쓰는 문장마다 저장하는 상태가 어디서 왔는가.

    호출의 첫 인자로 바로 적지 않은 문장은 ``?`` 다.
    """
    out: dict[tuple[str, str], set[str]] = {}
    passed: dict[int, ast.expr | None] = {}
    for name, scope, node in _sites(sources, "approvals"):
        if isinstance(node, ast.Call) and node.args:
            passed[id(node.args[0])] = node.args[1] if len(node.args) > 1 else None
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        text = node.value
        if not _WRITE.search(text) or _OTHER_COLUMNS.search(text):
            continue
        origin = "?"
        if id(node) in passed:
            function = _function(sources[name], scope)
            origin = _origin(function, text, passed[id(node)])
        out.setdefault((name, scope), set()).add(origin)
    return out


def test_the_approved_state_is_named_at_two_sites() -> None:
    assert approved_sites(_sources()) == TWO_WAYS


def test_creation_approves_only_by_the_judgement() -> None:
    assert creation_faults(_sources()[_SERVICE]) == []


def test_every_stored_status_comes_from_the_transition() -> None:
    writes = status_writes(_sources())
    inserted = writes.pop((_SERVICE, _INSERT))
    assert inserted == {"request.status"}
    assert {scope for _, scope in writes} == UPDATES
    assert {name for name, _ in writes} == {_SERVICE}
    others = {k: v for k, v in writes.items() if v != {"_transition_status"}}
    assert others == {}


def test_execution_is_started_at_two_sites() -> None:
    sources = _sources()
    started = Counter(site for site, _ in calls(sources, "_execute_approved"))
    assert started == TWO_WAYS


# ── 대조군 ───────────────────────────────────────────

_AFTER = "        if auto_approved:\n            _transition_status("
_REOPEN = (
    "        won = await self._db.execute_fetch_one(\n"
    '            """UPDATE approvals\n'
    "               SET status = ?, body = ?"
)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            _AFTER,
            f"        auto_approved = auto_approved or bool(title)\n{_AFTER}",
            id="second-verdict",
        ),
        pytest.param(
            f") and not _is_overdue(expires_at, now)\n{_AFTER}",
            f") or not _is_overdue(expires_at, now)\n{_AFTER}",
            id="or",
        ),
        pytest.param(_AFTER, _AFTER.replace("auto_approved", "title"), id="other-test"),
    ],
)
def test_control_creation(old: str, new: str) -> None:
    assert creation_faults(_changed(_SERVICE, old, new)[_SERVICE]) != []


def test_control_stored_status() -> None:
    changed = _changed(
        _SERVICE, _REOPEN, f"        status = ApprovalStatus.APPROVED\n{_REOPEN}"
    )
    reopen = (_SERVICE, "ApprovalService.reopen")
    assert approved_sites(changed) - TWO_WAYS == Counter({reopen: 1})
    assert status_writes(changed)[reopen] == {"?,_transition_status"}


def test_control_literal_statement() -> None:
    changed = _sources()
    changed[_MODELS.replace("models", "params")] += (
        "\n\nasync def late(db):\n"
        "    text = \"UPDATE approvals SET status = 'approved'\"\n"
        "    await db.execute(text)\n"
    )
    site = ("src/ante/approval/params.py", "late")
    assert approved_sites(changed) - TWO_WAYS == Counter({site: 1})
    assert status_writes(changed)[site] == {"?"}
