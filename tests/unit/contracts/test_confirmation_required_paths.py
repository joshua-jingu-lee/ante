"""확인 옵션(``--yes``)이 필요한 명령의 정본을 Click의 명령 트리와 묶는다 (#3624).

정본은 ``ante.contracts.cli_registry.CONFIRMATION_REQUIRED_PATHS``다. 이 상수를
읽는 운영 코드는 없다 — 이 테스트가 양방향 대조로 그 값을 정본으로 만든다.

* Click의 트리에서 ``--yes`` 옵션을 가진 잎의 집합이 상수와 같다(레지스트리에
  등록되지 않은 ``ante update``도 트리에서 센다).
* 상수의 경로는 모두 실제 잎 명령이다.
* ``raise CliConfirmationRequiredError``는 ``src/ante/cli``에서 상수의 명령의
  함수 안에만 있고, 그 명령마다 하나 이상 있다(AST).
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from ante.contracts.cli_registry import CONFIRMATION_REQUIRED_PATHS
from tests.unit.contracts.helpers import iter_click_leaf_commands

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CLI_DIR = _REPO_ROOT / "src" / "ante" / "cli"
_ERROR_NAME = "CliConfirmationRequiredError"
_OPTION = "--yes"


def _leaf_paths_with_yes() -> set[tuple[str, ...]]:
    """Click 트리에서 ``--yes`` 옵션을 가진 잎의 경로를 모은다."""
    found: set[tuple[str, ...]] = set()
    for leaf in iter_click_leaf_commands():
        for param in leaf.command.params:
            opts = [*getattr(param, "opts", ()), *getattr(param, "secondary_opts", ())]
            if _OPTION in opts:
                found.add(leaf.path)
    return found


def _callback_location(path: tuple[str, ...]) -> tuple[Path, str]:
    """잎 명령의 원래 함수의 (파일, 이름)을 돌려준다."""
    leaves = {leaf.path: leaf.command for leaf in iter_click_leaf_commands()}
    callback = leaves[path].callback
    assert callback is not None, f"{path}: Click 명령에 callback이 없다"
    func = inspect.unwrap(callback)
    source = inspect.getsourcefile(func)
    assert source is not None, f"{path}: 함수의 소스 파일을 찾지 못했다"
    return Path(source).resolve(), func.__name__


def _raises_confirmation(node: ast.AST) -> bool:
    """``node``가 ``raise CliConfirmationRequiredError(...)``인지 본다."""
    if not isinstance(node, ast.Raise) or node.exc is None:
        return False
    exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
    if isinstance(exc, ast.Name):
        return exc.id == _ERROR_NAME
    return isinstance(exc, ast.Attribute) and exc.attr == _ERROR_NAME


def _raise_sites() -> set[tuple[Path, str]]:
    """``src/ante/cli``의 확인 거부를 (파일, 그것을 담은 모듈 수준의 정의)로 센다."""
    sites: set[tuple[Path, str]] = set()
    for path in sorted(_CLI_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for top in tree.body:
            if not any(_raises_confirmation(node) for node in ast.walk(top)):
                continue
            name = getattr(top, "name", f"<module:{top.lineno}>")
            sites.add((path.resolve(), name))
    return sites


def test_constant_shape() -> None:
    """상수는 비지 않은 경로 튜플의 frozenset이다."""
    assert isinstance(CONFIRMATION_REQUIRED_PATHS, frozenset)
    assert CONFIRMATION_REQUIRED_PATHS
    for path in CONFIRMATION_REQUIRED_PATHS:
        assert isinstance(path, tuple) and path
        assert all(isinstance(segment, str) and segment for segment in path)


def test_constant_paths_are_real_leaf_commands() -> None:
    """상수의 경로는 모두 Click 트리의 잎 명령이다."""
    leaf_paths = {leaf.path for leaf in iter_click_leaf_commands()}
    missing = CONFIRMATION_REQUIRED_PATHS - leaf_paths
    assert not missing, f"Click 트리에 없는 경로: {sorted(missing)}"


def test_yes_option_leaves_equal_constant() -> None:
    """``--yes`` 옵션을 가진 잎의 집합이 상수와 같다(양방향)."""
    with_yes = _leaf_paths_with_yes()
    unlisted = with_yes - CONFIRMATION_REQUIRED_PATHS
    without_option = CONFIRMATION_REQUIRED_PATHS - with_yes
    assert not unlisted, f"상수에 없는 --yes 명령: {sorted(unlisted)}"
    assert not without_option, f"--yes가 없는 상수의 경로: {sorted(without_option)}"


def test_confirmation_raise_only_in_listed_commands() -> None:
    """확인 거부는 상수의 명령의 함수마다 있고, 그 밖의 함수에는 없다."""
    expected = {_callback_location(path) for path in CONFIRMATION_REQUIRED_PATHS}
    sites = _raise_sites()
    missing = expected - sites
    extra = sites - expected
    assert not missing, f"확인 거부가 없는 명령: {sorted(n for _, n in missing)}"
    assert not extra, f"상수 밖의 확인 거부: {sorted(n for _, n in extra)}"
