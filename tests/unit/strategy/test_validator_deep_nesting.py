"""아주 깊게 중첩된 소스는 예외가 아니라 고정 문구의 검증 실패로 거부된다."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ante.backtest.exceptions import BacktestConfigError
from ante.backtest.service import BacktestService
from ante.core import Database
from ante.strategy.validator import StrategyValidator
from tests.unit.test_strategy_registered_copy import _cli, _store
from tests.unit.test_strategy_store import (
    _dirs,
    _legacy,
    _pin,
    _row,
    _submit_fail,
)

_TOO_DEEP = "전략 소스가 너무 깊게 중첩되어 분석할 수 없습니다."

_HEAD = """from ante.strategy import Strategy, StrategyMeta


class Deep(Strategy):
    meta = StrategyMeta(name="deep", version="1.0.0", description="deep")

    async def on_step(self, context):
        return []

"""


def _site_a() -> str:
    return _HEAD + "def helper():\n    return " + "+".join(["1"] * 200_000) + "\n"


def _site_b() -> str:
    return _HEAD + "x = " + "-" * 200_000 + "1\n"


def _site_c() -> str:
    return _HEAD + "x = " + "-" * (sys.getrecursionlimit() + 500) + "1\n"


def _parse_raises(kind: type[BaseException]) -> Callable[[str], None]:
    def check(source: str) -> None:
        with pytest.raises(kind):
            ast.parse(source)

    return check


def _parses(source: str) -> None:
    ast.parse(source)


_SITES = {
    "a": (_site_a, _parse_raises(RecursionError)),
    "b": (_site_b, _parse_raises(MemoryError)),
    "c": (_site_c, _parses),
}


def _deep_file(tmp_path: Path, site: str) -> Path:
    build, precondition = _SITES[site]
    source = build()
    precondition(source)
    path = tmp_path / "src" / f"deep_{site}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, "utf-8")
    return path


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


@pytest.fixture(params=sorted(_SITES))
def site(request: pytest.FixtureRequest) -> str:
    return str(request.param)


class TestValidator:
    def test_rejects_with_the_fixed_message(self, tmp_path, site):
        path = _deep_file(tmp_path, site)
        result = StrategyValidator().validate(path)
        assert result.valid is False
        assert result.errors == [_TOO_DEEP]
        assert result.warnings == []
        joined = " ".join(result.errors).lower()
        for token in ("recursion", "memory", "maximum", "stack", "deep_", "1+1"):
            assert token not in joined

    def test_the_same_shapes_at_a_normal_depth_still_pass(self, tmp_path):
        path = tmp_path / "normal.py"
        path.write_text(
            _HEAD
            + "x = "
            + "-" * 50
            + "1\n"
            + "def helper():\n    return "
            + "+".join(["1"] * 500)
            + "\n",
            "utf-8",
        )
        result = StrategyValidator().validate(path)
        assert (result.valid, result.errors) == (True, [])

    def test_a_violation_found_before_is_not_reported(self, tmp_path):
        path = tmp_path / "both.py"
        path.write_text(
            "import os\n" + _site_c(),
            "utf-8",
        )
        _parses(path.read_text("utf-8"))
        result = StrategyValidator().validate(path)
        assert (result.valid, result.errors, result.warnings) == (
            False,
            [_TOO_DEEP],
            [],
        )

    def test_a_memory_error_after_parsing_is_not_swallowed(self, tmp_path):
        path = tmp_path / "ok.py"
        path.write_text(_HEAD, "utf-8")
        with (
            patch.object(
                StrategyValidator,
                "_find_forbidden_toplevel",
                side_effect=MemoryError(),
            ),
            pytest.raises(MemoryError),
        ):
            StrategyValidator().validate(path)


class TestCli:
    def test_submit_is_a_validation_failure_without_a_copy(self, tmp_path, site):
        path = _deep_file(tmp_path, site)
        payload = _submit_fail(path)
        assert payload["code"] == "STRATEGY_VALIDATION_ERROR"
        assert payload["details"] == {"stage": "validate", "errors": [_TOO_DEEP]}
        assert _dirs(_store()) == []

    def test_submit_exit_code(self, tmp_path):
        path = _deep_file(tmp_path, "c")
        result = _cli(["--format", "json", "strategy", "submit", str(path)])
        assert result.exit_code == 1

    def test_validate_is_a_validation_failure(self, tmp_path, site):
        path = _deep_file(tmp_path, site)
        result = _cli(["--format", "json", "strategy", "validate", str(path)])
        assert result.exit_code == 1, result.output
        payload = json.loads(result.output)
        assert payload["code"] == "STRATEGY_VALIDATION_FAILED"
        assert payload["details"] == {"errors": [_TOO_DEEP], "warnings": []}


class TestPinLegacyRecords:
    async def test_pinned_as_invalid_once(self, tdb, tmp_path, caplog, site):
        path = _deep_file(tmp_path, site)
        registry = await _legacy(tdb, [("deep_v1", str(path))])
        db_path = tmp_path / "db" / "ante.db"
        with caplog.at_level(logging.WARNING, logger="ante.strategy.registry"):
            await _pin(registry, db_path)
        row = await _row(tdb, "deep_v1")
        assert row["source_filepath"] == str(path)
        assert Path(row["filepath"]).read_bytes() == path.read_bytes()
        messages = [r.getMessage() for r in caplog.records]
        assert "정적 검증에 실패한 채 고정한 전략: ['deep_v1']" in messages
        assert all(r.exc_info is None for r in caplog.records)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="ante.strategy.registry"):
            await _pin(registry, db_path)
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert await _row(tdb, "deep_v1") == row


class TestBacktest:
    async def test_run_is_a_validation_failure(self, tmp_path):
        path = _deep_file(tmp_path, "c")
        service = BacktestService(data_path=str(tmp_path / "data"))
        config: dict[str, Any] = {
            "strategy_path": str(path),
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "symbols": ["005930"],
            "timeframe": "1d",
            "data_path": str(tmp_path / "data"),
        }
        with (
            patch("ante.backtest.service.StrategyLoader.load") as load,
            pytest.raises(BacktestConfigError, match="전략 검증 실패"),
        ):
            await service.run(config)
        load.assert_not_called()


class TestReadAndValidate:
    def test_is_the_same_failure_without_text(self, tmp_path, site):
        path = _deep_file(tmp_path, site)
        result, text = StrategyValidator().read_and_validate(path)
        assert (result.valid, result.errors, result.warnings) == (
            False,
            [_TOO_DEEP],
            [],
        )
        assert text == ""
