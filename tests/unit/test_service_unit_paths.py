"""#3770 systemd 단위 파일과 설치 스크립트가 서버의 쓰기 경로를 덮는지 잠근다.

스펙: ``docs/specs/config/03-design-decisions.md`` §Ante instance/path contract.
파일의 글자만 읽는다 — systemd와 설치 스크립트는 실행하지 않는다.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import ante
from ante.config.config import _PATH_KEYS, Config, resolve_config_dir

_SRC = Path(ante.__file__).resolve().parent
_ROOT = Path(__file__).resolve().parents[2]
_UNIT = _ROOT / "deploy" / "ante.service"
_INSTALLER = _ROOT / "scripts" / "install-service.sh"


def _service_values(key: str) -> list[str]:
    """``[Service]`` 절에서 ``key``의 값을 적힌 차례로 모은다."""
    section = ""
    values: list[str] = []
    for raw in _UNIT.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
        elif section == "[Service]" and line.partition("=")[0] == key:
            values.append(line.partition("=")[2])
    return values


def _unit_environment() -> dict[str, str]:
    pairs = [word for value in _service_values("Environment") for word in value.split()]
    return dict(pair.split("=", 1) for pair in pairs)


def _writable_dirs() -> set[Path]:
    return {
        Path(word)
        for value in _service_values("ReadWritePaths")
        for word in value.split()
    }


def _linux_created_dirs() -> set[Path]:
    """설치 스크립트의 Linux 갈래가 ``mkdir -p``로 만드는 디렉터리를 읽는다."""
    text = _INSTALLER.read_text(encoding="utf-8")
    home = re.search(r'^ANTE_HOME="\$\{ANTE_HOME:-([^}]+)\}"$', text, re.MULTILINE)
    branch = re.search(r"^ +Linux\)$(.*?)^ +;;$", text, re.MULTILINE | re.DOTALL)
    assert home is not None
    assert branch is not None
    groups = re.findall(
        r'^ *mkdir -p "\$\{ANTE_HOME\}"/\{([^}]+)\}$', branch[1], re.MULTILINE
    )
    return {Path(home[1]) / name for group in groups for name in group.split(",")}


def _path_defaults() -> dict[str, set[str]]:
    """``resolve_path(<키>, <기본값>)`` 호출의 키마다 기본값을 모은다."""
    found: dict[str, set[str]] = {}
    for path in sorted(_SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "resolve_path"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            where = f"{path.relative_to(_SRC)}:{node.lineno}"
            assert len(node.args) == 2, where
            default = node.args[1]
            assert isinstance(default, ast.Constant), where
            assert isinstance(default.value, str), where
            found.setdefault(node.args[0].value, set()).add(default.value)
    return found


@pytest.fixture
def unit_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """단위 파일의 환경에서 서버가 고를 설정 디렉터리를 제품의 판정으로 얻는다."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANTE_CONFIG_DIR", raising=False)
    for name, value in _unit_environment().items():
        monkeypatch.setenv(name, value)
    (workdir,) = _service_values("WorkingDirectory")
    return Path(workdir) / resolve_config_dir()


def test_lists_read_from_both_files_are_not_empty() -> None:
    assert _writable_dirs()
    assert _linux_created_dirs()


def test_collected_path_keys_match_config() -> None:
    assert set(_path_defaults()) == _PATH_KEYS


def test_every_server_path_is_writable_in_unit(unit_config_dir: Path) -> None:
    config = Config({}, {}, unit_config_dir)
    writable = _writable_dirs()
    read_only = {
        key: str(path)
        for key, defaults in sorted(_path_defaults().items())
        for path in (config.resolve_path(key, default) for default in defaults)
        if not any(path.is_relative_to(directory) for directory in writable)
    }
    assert read_only == {}


def test_installer_creates_every_writable_dir() -> None:
    assert _writable_dirs() - _linux_created_dirs() == set()


def test_unit_refuses_to_start_without_system_toml(unit_config_dir: Path) -> None:
    config_dir = _unit_environment().get("ANTE_CONFIG_DIR", "")
    commands = [
        value.replace("${ANTE_CONFIG_DIR}", config_dir).split()
        for value in _service_values("ExecStartPre")
    ]
    assert commands == [["/usr/bin/test", "-f", str(unit_config_dir / "system.toml")]]
