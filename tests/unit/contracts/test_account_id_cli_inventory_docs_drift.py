"""계좌 ID 계약 결정표 ↔ CLI 명령 트리 대조 (#3456).

``docs/specs/account/14-account-id-contract.md`` 의 「결정표」는 계좌 ID 를
입력받는 모든 Click 표면(``account_id`` 인자, ``--account``·``--account-id``
옵션)에 행 하나씩을 요구한다. 본 테스트는 명령 트리에서 모은 말단 명령의
경로 집합과 결정표 첫 칸에서 읽은 경로 집합이 같은지 확인한다.

옵션은 선언된 플래그(긴 이름과 보조 이름)로 고르고 매개변수의 이름으로
고르지 않는다(``account create`` 의 옵션은 매개변수 이름이 다르다). 인자는
이름이 ``account_id`` 인지로 고른다. 결정표의 다른 칸과 집계 문단의 수는
검증하지 않는다.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import click

_ACCOUNT_OPTION_FLAGS = frozenset({"--account", "--account-id"})
_TABLE_HEADING = "### 결정표"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent.parent


def _spec_path() -> Path:
    return _repo_root() / "docs" / "specs" / "account" / "14-account-id-contract.md"


def _takes_account_id(command: click.Command) -> bool:
    for param in command.params:
        if isinstance(param, click.Argument) and param.name == "account_id":
            return True
        if isinstance(param, click.Option) and _ACCOUNT_OPTION_FLAGS.intersection(
            [*param.opts, *param.secondary_opts]
        ):
            return True
    return False


def _walk(group: click.Group, prefix: tuple[str, ...]) -> Iterator[tuple[str, ...]]:
    for name, command in group.commands.items():
        path = (*prefix, name)
        if isinstance(command, click.Group):
            yield from _walk(command, path)
        elif _takes_account_id(command):
            yield path


def collect_code_paths() -> set[str]:
    from ante.cli.main import cli

    return {"ante " + " ".join(path) for path in _walk(cli, ())}


def _first_table_lines(text: str) -> list[str]:
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == _TABLE_HEADING]
    if not starts:
        return []
    table: list[str] = []
    for line in lines[starts[0] + 1 :]:
        stripped = line.strip()
        if stripped.startswith("|"):
            table.append(stripped)
        elif table:
            break
        elif stripped.startswith("#"):
            break
    return table


def _path_from_first_cell(cell: str) -> str:
    tokens = cell.strip().strip("`").split()
    kept: list[str] = []
    for token in tokens:
        if token.startswith(("<", "--")):
            break
        kept.append(token)
    return " ".join(kept)


def collect_docs_paths(text: str) -> list[str]:
    paths: list[str] = []
    for line in _first_table_lines(text):
        if not line.startswith("| `ante "):
            continue
        first_cell = line.split("|")[1]
        paths.append(_path_from_first_cell(first_cell))
    return paths


def test_decision_table_matches_cli_command_tree() -> None:
    """결정표 첫 칸의 명령 경로 집합 == 계좌 ID 를 받는 CLI 말단 명령 집합."""
    docs_rows = collect_docs_paths(_spec_path().read_text(encoding="utf-8"))
    assert docs_rows, (
        f"{_spec_path().name} 의 '{_TABLE_HEADING}' 표에서 명령 행을 하나도 읽지 못했다"
    )
    docs_paths = set(docs_rows)
    duplicated = sorted(p for p in docs_paths if docs_rows.count(p) > 1)
    assert not duplicated, f"결정표에 같은 명령 경로가 두 번 있다: {duplicated}"

    code_paths = collect_code_paths()
    only_code = sorted(code_paths - docs_paths)
    only_docs = sorted(docs_paths - code_paths)
    assert not only_code and not only_docs, (
        "계좌 ID 계약 결정표와 CLI 명령 트리가 어긋난다.\n"
        f"  코드에만 있음(결정표에 행 추가 필요): {only_code}\n"
        f"  결정표에만 있음(코드에 없는 명령): {only_docs}"
    )
