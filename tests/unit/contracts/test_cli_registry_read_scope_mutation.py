"""상태를 바꾸는 CLI 명령이 read 권한만으로 열리지 않는다 (#3640).

- (ㄱ) 서버의 명령: IPC 레지스트리가 상태 변경으로 표시한 명령의 계약이 read
  권한만 요구하면, 그 변경을 여는 옵션에 read가 아닌 권한이 계약에 있어야 한다.
- (ㄴ) 서버를 거치지 않는 명령: read 권한만 요구하는 ``offline`` 계약의 집합이
  감사한 목록과 같다. 목록에 넣는 것은 그 명령의 본문과 헬퍼를 읽었다는 뜻이다.
  감사의 뜻: 스키마 보장과 일회성 이행, 옵션의 권한 뒤의 쓰기를 빼면 상태를 바꾸는
  호출이 없다.
- (ㄷ) 옵션의 권한: 계약의 ``option_scopes`` 마다 CLI를 실제로 돌려, 기본 권한만
  가진 에이전트는 그 옵션으로 쓰기에 닿기 전에 거부되고 두 권한을 다 가진
  에이전트는 닿는다. ``approval review`` 는 임시 DB에서 같은 경계를 본다.
- (ㄹ) 본문의 ``enforce_scope(ctx, "<scope>")`` 와 계약의 ``option_scopes`` 가
  명령마다 같은 권한의 집합이다.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.contracts.cli_registry import CLI_COMMAND_REGISTRY, CliCommandContract
from ante.member.models import Member, MemberRole, MemberType
from tests.unit.contracts.helpers import (
    iter_click_leaf_commands,
    iter_ipc_command_specs,
)

_SRC = Path(__file__).resolve().parents[3] / "src"
_COMMANDS_DIR = _SRC / "ante" / "cli" / "commands"

_AUDITED_READ_ONLY_OFFLINE: frozenset[tuple[str, ...]] = frozenset(
    {
        ("account", "credentials"),
        ("account", "info"),
        ("account", "list"),
        ("approval", "audit-types"),
        ("approval", "info"),
        ("approval", "list"),
        ("audit", "list"),
        ("bot", "logs"),
        ("config", "get"),
        ("config", "history"),
        ("data", "info"),
        ("data", "list"),
        ("data", "schema"),
        ("data", "storage"),
        ("data", "validate"),
        ("instrument", "list"),
        ("instrument", "search"),
        ("member", "info"),
        ("member", "list"),
        ("member", "list-invalid-roles"),
        ("report", "list"),
        ("report", "performance"),
        ("report", "schema"),
        ("report", "view"),
        ("rule", "info"),
        ("rule", "list"),
        ("strategy", "info"),
        ("strategy", "list"),
        ("strategy", "performance"),
        ("strategy", "summary"),
        ("system", "status"),
        ("trade", "info"),
        ("trade", "list"),
        ("treasury", "budgets"),
        ("treasury", "portfolio", "history"),
        ("treasury", "portfolio", "value"),
        ("treasury", "snapshot"),
        ("treasury", "status"),
        ("treasury", "transactions"),
    }
)


def _read_only(scopes: frozenset[str]) -> bool:
    return bool(scopes) and all(s.endswith(":read") for s in scopes)


def _read_only_contracts() -> Iterator[CliCommandContract]:
    for contract in CLI_COMMAND_REGISTRY.values():
        if contract.auth.mode == "scoped" and _read_only(contract.auth.scopes):
            yield contract


def _agent(*scopes: str) -> Member:
    return Member(
        member_id="agent-3640",
        type=MemberType.AGENT,
        role=MemberRole.DEFAULT,
        org="default",
        name="Scope Agent",
        status="active",
        scopes=list(scopes),
    )


def _invoke(member: Member, args: list[str]) -> Any:
    def _set_member(ctx: Any) -> None:
        ctx.obj = ctx.obj or {}
        ctx.obj["member"] = member

    with (
        patch("ante.cli.main.authenticate_member", side_effect=_set_member),
        patch(
            "ante.cli.commands.ipc_helpers.IPCClient",
            side_effect=AssertionError("실제 IPC 클라이언트에 닿았다"),
        ) as client_cls,
    ):
        result = CliRunner().invoke(cli, ["--format", "json", *args])
    client_cls.assert_not_called()
    return result


def test_mutating_ipc_command_not_open_to_read_scope_alone() -> None:
    """(ㄱ) 상태 변경 IPC의 read 전용 계약은 read가 아닌 옵션의 권한을 둔다."""
    mutating = {spec.name for spec in iter_ipc_command_specs() if spec.is_mutating}
    checked = 0
    for contract in _read_only_contracts():
        if contract.execution != "runtime_ipc" or contract.ipc_command not in mutating:
            continue
        checked += 1
        option_scopes = {s for _, scopes in contract.auth.option_scopes for s in scopes}
        assert option_scopes and not _read_only(frozenset(option_scopes)), (
            f"{contract.path}: 상태를 바꾸는 IPC {contract.ipc_command!r} 가 "
            f"read 권한 {sorted(contract.auth.scopes)} 만으로 열린다."
        )
    assert checked, "read 전용의 상태 변경 IPC 계약이 하나도 없다."


def test_read_only_offline_contracts_match_audited_list() -> None:
    """(ㄴ) read 권한만 요구하는 offline 계약의 집합이 감사한 목록과 같다."""
    actual = {c.path for c in _read_only_contracts() if c.execution == "offline"}
    added = sorted(actual - _AUDITED_READ_ONLY_OFFLINE)
    removed = sorted(_AUDITED_READ_ONLY_OFFLINE - actual)
    assert not added and not removed, (
        f"감사하지 않은 read 전용 offline 명령 {added}, 목록에서 빠진 명령 {removed}. "
        "스키마 보장과 일회성 이행, 옵션의 권한 뒤의 쓰기를 빼면 상태를 바꾸는 "
        "호출이 없음을 본문과 헬퍼에서 읽은 뒤에만 목록에 넣는다."
    )


@dataclass(frozen=True)
class _OptionCase:
    path: tuple[str, ...]
    option: str
    args: tuple[str, ...]
    target: str


_OPTION_CASES: tuple[_OptionCase, ...] = (
    _OptionCase(
        path=("broker", "reconcile"),
        option="--fix",
        args=("broker", "reconcile", "--account", "acc-3640", "--fix"),
        target="ante.cli.commands.ipc_helpers.ipc_send",
    ),
    _OptionCase(
        path=("data", "validate"),
        option="--fix",
        args=("data", "validate", "--symbol", "005930", "--timeframe", "1d", "--fix"),
        target="ante.data.store.ParquetStore",
    ),
)


def _option_scopes(case: _OptionCase) -> frozenset[str]:
    contract = CLI_COMMAND_REGISTRY[case.path]
    return dict(contract.auth.option_scopes)[case.option]


def _patch_target(case: _OptionCase) -> Any:
    if case.target.endswith("ipc_send"):
        return patch(case.target, new=AsyncMock(return_value={"fixed": []}))
    store = MagicMock()
    store.return_value.validate.return_value = {
        "symbol": "005930",
        "timeframe": "1d",
        "total": 0,
        "valid": 0,
        "corrupted": 0,
        "corrupted_files": [],
    }
    return patch(case.target, new=store)


def _ids(case: _OptionCase) -> str:
    return " ".join(case.path)


def test_option_cases_cover_every_option_scope() -> None:
    """(ㄷ) 행이 계약의 ``option_scopes`` 를 모두 덮고, 옵션이 명령에 있다."""
    declared = {
        (path, option)
        for path, contract in CLI_COMMAND_REGISTRY.items()
        for option, _ in contract.auth.option_scopes
    }
    assert declared == {(c.path, c.option) for c in _OPTION_CASES}
    leaves = {leaf.path: leaf.command for leaf in iter_click_leaf_commands()}
    for path, option in declared:
        opts = {o for p in leaves[path].params for o in getattr(p, "opts", ())}
        assert option in opts, f"{path}: 계약의 옵션 {option} 이 명령에 없다."


@pytest.mark.parametrize("case", _OPTION_CASES, ids=_ids)
def test_option_denied_with_base_scopes_only(case: _OptionCase) -> None:
    """(ㄷ) 기본 권한만 가진 에이전트는 옵션의 쓰기에 닿기 전에 거부된다."""
    base = CLI_COMMAND_REGISTRY[case.path].auth.scopes
    with _patch_target(case) as target:
        result = _invoke(_agent(*sorted(base)), list(case.args))
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["code"] == "permission_denied"
    for scope in _option_scopes(case):
        assert scope in payload["message"]
    target.assert_not_called()


@pytest.mark.parametrize("case", _OPTION_CASES, ids=_ids)
def test_option_allowed_with_both_scopes(case: _OptionCase) -> None:
    """(ㄷ) 기본 권한과 옵션의 권한을 다 가진 에이전트는 쓰기에 닿는다."""
    scopes = CLI_COMMAND_REGISTRY[case.path].auth.scopes | _option_scopes(case)
    with _patch_target(case) as target:
        result = _invoke(_agent(*sorted(scopes)), list(case.args))
    assert result.exit_code == 0, result.output
    if case.target.endswith("ipc_send"):
        target.assert_awaited_once()
        command, args = target.await_args.args[:2]
        assert command == "broker.reconcile"
        assert args["fix"] is True
    else:
        target.return_value.validate.assert_called_once_with("005930", "1d", fix=True)


async def _seed_approval(db_path: str) -> str:
    from ante.approval.service import ApprovalService
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus

    db = Database(db_path)
    await db.connect()
    try:
        service = ApprovalService(db=db, eventbus=EventBus())
        await service.initialize()
        req = await service.create(
            type="strategy_adopt",
            requester="agent-3640",
            title="검토 대상",
            params={"strategy_id": "s1"},
        )
        return req.id
    finally:
        await db.close()


async def _review_count(db_path: str, approval_id: str) -> int:
    from ante.approval.service import ApprovalService
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus

    db = Database(db_path)
    await db.connect()
    try:
        service = ApprovalService(db=db, eventbus=EventBus())
        req = await service.get(approval_id)
        assert req is not None
        return len(req.reviews)
    finally:
        await db.close()


@pytest.mark.parametrize(
    ("scopes", "exit_code", "reviews"),
    [(("approval:read",), 1, 0), (("approval:write",), 0, 1)],
    ids=["read", "write"],
)
def test_approval_review_requires_write_scope(
    tmp_path: Path, scopes: tuple[str, ...], exit_code: int, reviews: int
) -> None:
    """(ㄷ) ``approval review`` 는 read 권한만으로 검토 의견을 저장하지 않는다."""
    db_path = str(tmp_path / "approval-3640.db")
    approval_id = asyncio.run(_seed_approval(db_path))
    args = ["approval", "review", approval_id, "--result", "pass", "--db-path", db_path]
    result = _invoke(_agent(*scopes), args)
    assert result.exit_code == exit_code, result.output
    if exit_code:
        assert json.loads(result.stdout)["code"] == "permission_denied"
    assert asyncio.run(_review_count(db_path, approval_id)) == reviews


def _is_enforce_scope(func: ast.expr) -> bool:
    if isinstance(func, ast.Name):
        return func.id == "enforce_scope"
    return isinstance(func, ast.Attribute) and func.attr == "enforce_scope"


def _enforced_scopes_by_function() -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted(_COMMANDS_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = [top.name for top in tree.body if isinstance(top, ast.FunctionDef)]
        for top in tree.body:
            for node in ast.walk(top):
                if not (isinstance(node, ast.Call) and _is_enforce_scope(node.func)):
                    continue
                assert isinstance(top, ast.FunctionDef), (
                    f"{path.name}:{node.lineno}: 명령 함수 밖의 enforce_scope"
                )
                scopes = node.args[1:]
                assert scopes and all(
                    isinstance(a, ast.Constant) and isinstance(a.value, str)
                    for a in scopes
                ), f"{path.name}:{node.lineno}: enforce_scope 의 권한은 문자열 상수"
                assert names.count(top.name) == 1, (
                    f"{path.name}: 같은 이름의 함수 {top.name} 가 둘 이상이다"
                )
                key = (str(path.resolve()), top.name)
                found.setdefault(key, set()).update(
                    a.value for a in scopes if isinstance(a, ast.Constant)
                )
    return found


def test_enforce_scope_calls_match_option_scopes() -> None:
    """(ㄹ) 본문의 ``enforce_scope`` 권한과 계약의 ``option_scopes`` 가 같다."""
    enforced = _enforced_scopes_by_function()
    assert enforced, "enforce_scope 호출을 하나도 찾지 못했다."
    by_function: dict[tuple[str, str], tuple[str, ...]] = {}
    for leaf in iter_click_leaf_commands():
        callback = inspect.unwrap(leaf.command.callback)  # type: ignore[arg-type]
        source = inspect.getsourcefile(callback)
        if source is not None:
            key = (str(Path(source).resolve()), callback.__name__)
            assert key not in by_function, (
                f"{leaf.path} 와 {by_function.get(key)} 가 같은 함수 키 {key} 를 쓴다"
            )
            by_function[key] = leaf.path
    unmapped = sorted(set(enforced) - set(by_function))
    assert not unmapped, f"명령의 콜백이 아닌 함수의 enforce_scope: {unmapped}"
    body = {by_function[key]: scopes for key, scopes in enforced.items()}
    declared = {
        path: {s for _, scopes in contract.auth.option_scopes for s in scopes}
        for path, contract in CLI_COMMAND_REGISTRY.items()
        if contract.auth.option_scopes
    }
    assert body == declared
