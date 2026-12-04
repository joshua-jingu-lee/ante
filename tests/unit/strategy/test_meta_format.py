"""전략 이름·버전의 형식 검사와 백테스트 결과 파일을 쓰는 쪽의 방어.

새로 제출하는 전략의 이름·버전은 형식을 지켜야 하고(CLI 검증·제출만), 이미 등록된
전략과 백테스트에는 형식 검사를 걸지 않는다. 백테스트 결과 파일은 이름·버전의 값과
무관하게 결과 디렉터리 안에만 쓰인다.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ante.backtest.service import BacktestService
from ante.core import Database
from ante.strategy.loader import StrategyLoader
from ante.strategy.validator import StrategyValidator, meta_format_errors
from tests.unit.strategy.test_validator_deep_nesting import _TOO_DEEP, _deep_file
from tests.unit.test_strategy_registered_copy import _cli, _store, _submit
from tests.unit.test_strategy_store import (
    _dirs,
    _legacy,
    _pin,
    _rows_in_cli_db,
    _submit_fail,
)

_NAME_ERROR = "Invalid meta name: use 1-30 characters of letters, digits, '_' or '-'"
_VERSION_ERROR = (
    "Invalid meta version: use 1-3 dot-separated numbers of 1-6 digits each"
)

_REPO = Path(__file__).resolve().parents[3]

_SOURCE = """from ante.strategy import Strategy, StrategyMeta
{pre}


class Probe(Strategy):
    meta = StrategyMeta({args}, description="meta format probe")
{body}
    async def on_step(self, context):
        return []
"""


def _source(args: str, *, pre: str = "", body: str = "") -> str:
    return _SOURCE.format(args=args, pre=pre, body=body)


def _write(tmp_path: Path, source: str, filename: str = "probe.py") -> Path:
    path = tmp_path / "src" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, "utf-8")
    return path


def _kw(name: str, version: str = "1.0.0") -> str:
    return f"name={name!r}, version={version!r}"


_BAD_NAMES = [
    "a/b",
    "../probe",
    "한글전략",
    "a b",
    "a" * 31,
    "",
    "a.b",
    "abc\n",
    "a\x00b",
]
_BAD_VERSIONS = [
    "1.0.0-rc1",
    "v1",
    "1.2.3.4",
    "",
    "1..0",
    "1234567",
    "1.0/x",
    "1.0.0\n",
    "１",
]
_GOOD = [
    ("a", "1"),
    ("a" * 30, "123456.0.999999"),
    ("Ab-_9", "0.1"),
    ("momentum_breakout", "1.0.0"),
]


def _check(path: Path) -> Any:
    return StrategyValidator(check_meta_format=True).validate(path)


class TestValidatorStatic:
    @pytest.mark.parametrize("name", _BAD_NAMES)
    def test_rejects_a_name_outside_the_format(self, tmp_path, name):
        path = _write(tmp_path, _source(_kw(name)))
        result = _check(path)
        assert (result.valid, result.errors) == (False, [_NAME_ERROR])

    @pytest.mark.parametrize("version", _BAD_VERSIONS)
    def test_rejects_a_version_outside_the_format(self, tmp_path, version):
        path = _write(tmp_path, _source(_kw("probe", version)))
        result = _check(path)
        assert (result.valid, result.errors) == (False, [_VERSION_ERROR])

    def test_reports_both_fields_without_the_values(self, tmp_path):
        path = _write(tmp_path, _source(_kw("a/b\nfake", "1.0\nfake")))
        result = _check(path)
        assert result.errors == [_NAME_ERROR, _VERSION_ERROR]
        assert "fake" not in json.dumps(result.errors)

    @pytest.mark.parametrize(("name", "version"), _GOOD)
    def test_accepts_the_format(self, tmp_path, name, version):
        path = _write(tmp_path, _source(_kw(name, version)))
        result = _check(path)
        assert (result.valid, result.errors) == (True, [])

    def test_reads_positional_arguments(self, tmp_path):
        source = _source('"a/b", "1.0.0-rc1"').replace(
            ', description="meta format probe"', ', "meta format probe"'
        )
        result = _check(_write(tmp_path, source))
        assert result.errors == [_NAME_ERROR, _VERSION_ERROR]

    def test_reads_module_string_constants(self, tmp_path):
        source = _source(
            "name=NAME, version=VERSION",
            pre='NAME = "a/b"\nVERSION: str = "v1"',
        )
        result = _check(_write(tmp_path, source))
        assert result.errors == [_NAME_ERROR, _VERSION_ERROR]

    def test_a_non_string_literal_is_outside_the_format(self, tmp_path):
        result = _check(_write(tmp_path, _source('name="probe", version=1')))
        assert result.errors == [_VERSION_ERROR]

    def test_the_last_meta_assignment_is_checked(self, tmp_path):
        body = '    meta = StrategyMeta(name="a/b", version="1", description="x")\n'
        result = _check(_write(tmp_path, _source(_kw("probe"), body=body)))
        assert result.errors == [_NAME_ERROR]

    def test_an_expression_is_left_to_the_submission(self, tmp_path):
        source = _source('name="a" + "/b", version="1" + "-rc"')
        result = _check(_write(tmp_path, source))
        assert (result.valid, result.errors) == (True, [])

    @pytest.mark.parametrize("name", _BAD_NAMES)
    def test_off_by_default(self, tmp_path, name):
        path = _write(tmp_path, _source(_kw(name, "1.0.0-rc1")))
        validator = StrategyValidator()
        assert (validator.validate(path).valid, validator.validate(path).errors) == (
            True,
            [],
        )
        result, text = validator.read_and_validate(path)
        assert (result.valid, result.errors) == (True, [])
        assert text == path.read_text("utf-8")

    def test_read_and_validate_takes_the_keyword(self, tmp_path):
        path = _write(tmp_path, _source(_kw("a/b")))
        result, text = StrategyValidator(check_meta_format=True).read_and_validate(path)
        assert (result.valid, result.errors, text) == (False, [_NAME_ERROR], "")

    def test_existing_failures_keep_their_place(self, tmp_path):
        source = "import os\n" + _source(_kw("a/b"))
        result = _check(_write(tmp_path, source))
        assert result.errors == [_NAME_ERROR, "Forbidden import: os"]
        assert StrategyValidator().validate(_write(tmp_path, source)).errors == [
            "Forbidden import: os"
        ]

    def test_deep_nesting_still_converges(self, tmp_path):
        path = _deep_file(tmp_path, "c")
        result = _check(path)
        assert (result.valid, result.errors) == (False, [_TOO_DEEP])


class TestMetaFormatErrors:
    @pytest.mark.parametrize(("name", "version"), _GOOD)
    def test_accepts(self, name, version):
        assert meta_format_errors(name, version) == []

    @pytest.mark.parametrize("name", _BAD_NAMES)
    def test_rejects_names(self, name):
        errors = meta_format_errors(name, "1.0.0")
        assert errors == [_NAME_ERROR]

    @pytest.mark.parametrize("version", _BAD_VERSIONS)
    def test_rejects_versions(self, version):
        errors = meta_format_errors("probe", version)
        assert errors == [_VERSION_ERROR]

    def test_the_string_type_is_strict(self):
        class Text(str):
            pass

        errors = meta_format_errors(Text("probe"), Text("1.0"))
        assert errors == [_NAME_ERROR, _VERSION_ERROR]
        assert meta_format_errors(None, 1) == [
            _NAME_ERROR,
            _VERSION_ERROR,
        ]


def _validate_cli(path: Path) -> tuple[int, dict[str, Any]]:
    result = _cli(["--format", "json", "strategy", "validate", str(path)])
    return result.exit_code, json.loads(result.output)


def _assert_rejected_submission(path: Path, errors: list[str]) -> None:
    payload = _submit_fail(path)
    assert payload["code"] == "STRATEGY_VALIDATION_ERROR"
    assert payload["message"] == f"Validation failed: {path}"
    assert payload["details"] == {"stage": "validate", "errors": errors}
    assert _dirs(_store()) == []
    assert asyncio.run(_rows_in_cli_db()) == []


class TestCliValidate:
    def test_rejects_a_name_outside_the_format(self, tmp_path):
        code, payload = _validate_cli(_write(tmp_path, _source(_kw("a/b"))))
        assert code == 1
        assert payload["code"] == "STRATEGY_VALIDATION_FAILED"
        assert payload["details"] == {"errors": [_NAME_ERROR], "warnings": []}

    def test_rejects_a_version_outside_the_format(self, tmp_path):
        path = _write(tmp_path, _source(_kw("probe", "1.0.0-rc1")))
        code, payload = _validate_cli(path)
        assert code == 1
        assert payload["details"] == {"errors": [_VERSION_ERROR], "warnings": []}

    def test_accepts_the_format(self, tmp_path):
        code, payload = _validate_cli(_write(tmp_path, _source(_kw("Ab-_9", "2"))))
        assert code == 0
        assert payload["data"]["valid"] is True


class TestCliSubmit:
    def test_rejects_a_static_value(self, tmp_path):
        path = _write(tmp_path, _source(_kw("../probe")))
        _assert_rejected_submission(path, [_NAME_ERROR])

    def test_rejects_a_static_version(self, tmp_path):
        path = _write(tmp_path, _source(_kw("probe", "1.2.3.4")))
        _assert_rejected_submission(path, [_VERSION_ERROR])

    def test_rejects_an_expression_after_loading(self, tmp_path):
        path = _write(tmp_path, _source('name="a" + "/b", version="1" + ".0"'))
        _assert_rejected_submission(path, [_NAME_ERROR])

    def test_rejects_an_expression_version_after_loading(self, tmp_path):
        path = _write(tmp_path, _source('name="probe", version="1" + "-rc"'))
        _assert_rejected_submission(path, [_VERSION_ERROR])

    def test_checks_the_value_right_before_registering_after_the_constructor(
        self, tmp_path
    ):
        body = (
            "    def __init__(self, ctx):\n"
            "        super().__init__(ctx)\n"
            '        object.__setattr__(self.meta, "name", "a" + "/b")\n'
        )
        path = _write(tmp_path, _source(_kw("probe"), body=body))
        assert _check(path).valid
        _assert_rejected_submission(path, [_NAME_ERROR])

    def test_checks_the_value_right_before_registering_after_the_risks(self, tmp_path):
        body = (
            "    def get_risks(self):\n"
            '        object.__setattr__(self.meta, "version", "1" + "/x")\n'
            "        return []\n"
        )
        path = _write(tmp_path, _source(_kw("probe"), body=body))
        assert _check(path).valid
        _assert_rejected_submission(path, [_VERSION_ERROR])

    def test_the_string_type_is_strict(self, tmp_path):
        source = _source(
            'name=Text("probe"), version=Text("1.0")',
            pre="\n\nclass Text(str):\n    pass",
        )
        path = _write(tmp_path, source)
        assert _check(path).valid
        _assert_rejected_submission(path, [_NAME_ERROR, _VERSION_ERROR])

    def test_registers_the_format(self, tmp_path):
        data = _submit(_write(tmp_path, _source(_kw("Ab-_9", "2.0"))))
        assert (data["strategy_id"], data["name"], data["version"]) == (
            "Ab-_9_v2.0",
            "Ab-_9",
            "2.0",
        )


@pytest.fixture
async def tdb(tmp_path):
    (tmp_path / "db").mkdir()
    database = Database(str(tmp_path / "db" / "ante.db"))
    await database.connect()
    yield database
    try:
        await asyncio.wait_for(database.close(), timeout=5.0)
    except TimeoutError:
        pass


class TestExistingRegistrations:
    @pytest.mark.parametrize(
        ("strategy_id", "name"),
        [("legacy_v1", "한글 전략"), ("../../evil_v1", "../../evil")],
    )
    async def test_pinning_does_not_check_the_format(
        self, tdb, tmp_path, caplog, strategy_id, name
    ):
        path = _write(tmp_path, _source(_kw(name, "1.0.0-rc1")))
        registry = await _legacy(tdb, [(strategy_id, str(path))])
        before = set(tmp_path.rglob("*"))
        with caplog.at_level(logging.WARNING, logger="ante.strategy.registry"):
            await _pin(registry, tmp_path / "db" / "ante.db")
        row = await tdb.fetch_one(
            "SELECT filepath FROM strategies WHERE strategy_id = ?", (strategy_id,)
        )
        assert row is not None
        copy = Path(row["filepath"])
        assert copy.read_bytes() == path.read_bytes()
        assert copy.parent.parent == tmp_path / "db" / "strategy_store"
        assert copy.name == path.name
        new = set(tmp_path.rglob("*")) - before
        assert all(p.is_relative_to(tmp_path / "db") for p in new), new
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "정적 검증에 실패한 채 고정한 전략" not in messages


def _results(data: Path) -> Path:
    return data / ".backtest" / "results"


def _json_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix == ".json")


async def _backtest(tmp_path: Path, source: str) -> tuple[Any, Path]:
    data = tmp_path / "w" / "x" / "y" / "z" / "data"
    (_results(data) / "probe_v1").mkdir(parents=True)
    path = _write(tmp_path, source)
    service = BacktestService(data_path=str(data))
    config: dict[str, Any] = {
        "strategy_path": str(path),
        "start_date": "2026-01-01",
        "end_date": "2026-01-31",
        "symbols": [],
        "timeframe": "1d",
        "data_path": str(data),
    }
    return await service.run(config), data


def _outside_targets(tmp_path: Path) -> list[str]:
    absolute = str(tmp_path / "w" / "abs")
    return [
        _kw("../../../probe"),
        _kw(absolute),
        _kw("probe", "1/../../../v"),
        'name="." + "./../../q", version="1"',
    ]


class TestBacktestResultFile:
    @pytest.mark.parametrize("index", range(4))
    async def test_never_writes_outside_the_results_directory(
        self, tmp_path, caplog, index
    ):
        args = _outside_targets(tmp_path)[index]
        with caplog.at_level(logging.WARNING, logger="ante.backtest.service"):
            result, data = await _backtest(tmp_path, _source(args))
        assert result.result_path == ""
        assert _json_files(tmp_path) == []
        warnings = [
            r.getMessage() for r in caplog.records if "artifact 저장" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert all(token not in warnings[0] for token in ("probe", "abs", "/", "q_v"))

    @pytest.mark.parametrize(
        ("name", "version"), [("a\x00b", "1"), ("probe", "1\ud800")], ids=["0", "1"]
    )
    async def test_an_unwritable_name_is_skipped_without_an_exception(
        self, tmp_path, caplog, name, version
    ):
        with caplog.at_level(logging.WARNING, logger="ante.backtest.service"):
            result, data = await _backtest(tmp_path, _source(_kw(name, version)))
        assert result.result_path == ""
        assert _json_files(tmp_path) == []
        warnings = [
            r.getMessage() for r in caplog.records if "artifact 저장" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert name not in warnings[0] and version not in warnings[0]

    async def test_a_serialization_error_is_not_hidden(self, tmp_path):
        with (
            patch(
                "ante.backtest.result.BacktestResult.to_dict",
                side_effect=ValueError("serialization"),
            ),
            pytest.raises(ValueError, match="serialization"),
        ):
            await _backtest(tmp_path, _source(_kw("momentum")))

    @pytest.mark.parametrize(
        ("name", "version"),
        [("momentum", "1.0.0"), ("한글 전략", "1.0.0-rc1"), ("tab\tname", "1")],
    )
    async def test_a_name_inside_the_directory_is_written_as_is(
        self, tmp_path, name, version
    ):
        result, data = await _backtest(tmp_path, _source(_kw(name, version)))
        saved = _json_files(tmp_path)
        assert len(saved) == 1
        assert saved[0].parent == _results(data)
        assert result.result_path == str(saved[0])
        assert re.fullmatch(
            re.escape(f"{name}_v{version}_") + "[0-9a-f]{32}\\.json",
            saved[0].name,
        )

    async def test_backtest_does_not_check_the_format(self, tmp_path):
        result, _ = await _backtest(tmp_path, _source(_kw("한글 전략", "v1")))
        assert result.strategy_name == "한글 전략"


def _repo_strategies() -> list[Path]:
    return sorted((_REPO / "strategies").rglob("*.py"))


class TestRepositoryStrategiesPass:
    def test_found(self):
        assert len(_repo_strategies()) >= 3

    @pytest.mark.parametrize(
        "path", _repo_strategies(), ids=lambda p: str(p.relative_to(_REPO))
    )
    def test_validates_and_loads(self, path):
        result = _check(path)
        assert (result.valid, result.errors) == (True, [])
        meta = StrategyLoader.load(path).meta
        assert meta_format_errors(meta.name, meta.version) == []


def _meta_constants(tree: ast.AST) -> list[tuple[str, object]]:
    found: list[tuple[str, object]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != "StrategyMeta":
            continue
        for index, field in ((0, "name"), (1, "version")):
            value: ast.expr | None = (
                node.args[index] if len(node.args) > index else None
            )
            for keyword in node.keywords:
                if keyword.arg == field:
                    value = keyword.value
            if isinstance(value, ast.Constant):
                found.append((field, value.value))
    return found


def _sources(path: Path) -> list[str]:
    text = path.read_text("utf-8", errors="replace")
    if path.suffix == ".md":
        return re.findall(r"```python\n(.*?)```", text, re.S)
    sources = [text]
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return sources
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "StrategyMeta(" in node.value:
                sources.append(node.value)
    return sources


def _census() -> list[tuple[str, str, object]]:
    files = [
        *(_REPO / "tests").rglob("*.py"),
        *(_REPO / "guide").rglob("*.md"),
        *(_REPO / "docs" / "specs").rglob("*.md"),
    ]
    rows: list[tuple[str, str, object]] = []
    for path in sorted(files):
        if path.resolve() == Path(__file__).resolve():
            continue
        for source in _sources(path):
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            for field, value in _meta_constants(tree):
                if isinstance(value, str) and re.fullmatch(r"\{\w+\}", value):
                    continue
                rows.append((str(path.relative_to(_REPO)), field, value))
    return rows


def test_repository_meta_constants_pass():
    rows = _census()
    assert len(rows) >= 200
    bad = [
        row
        for row in rows
        if meta_format_errors(
            row[2] if row[1] == "name" else "probe",
            row[2] if row[1] == "version" else "1",
        )
    ]
    assert bad == []
