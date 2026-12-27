"""KIS 조회(잔고·보유 종목·매수 가능·현재가)의 결과가 고정 자료와 같다 (#3563).

고정 자료(``tests/fixtures/kis_query_output_baseline.json``)는 고치기 전의 코드에서
``tests.unit.kis_query_matrix``로 한 번 뽑았다. ``tests.unit.kis_query_changes``가
칸의 이름에서 고른 칸만 뒤의 기대로 덮고, 나머지 칸은 고정 자료와 같아야 한다.
어긋나는 칸은 코드를 고친다 — 고정 자료를 다시 뽑지 않는다. 세션은 모두 가짜다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import kis_query_changes as changes
from tests.unit import kis_query_matrix as matrix

_CELLS = matrix.cells()


@pytest.fixture(scope="module")
def _baseline() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = json.loads(
        matrix.FIXTURE.read_text(encoding="utf-8")
    )
    return loaded


def _expected(name: str, baseline: dict[str, dict[str, Any]]) -> dict[str, Any]:
    after = changes.query_after(name, baseline)
    return baseline[name] if after is None else after


def test_cell_names_match_the_fixture(_baseline: dict[str, dict[str, Any]]) -> None:
    assert sorted(c.name for c in _CELLS) == sorted(_baseline)


def test_table_size_and_kinds() -> None:
    assert 550 <= len(_CELLS) <= 700
    assert {c.kind for c in _CELLS} == set(matrix.KINDS)


def test_every_chosen_cell_changes(_baseline: dict[str, dict[str, Any]]) -> None:
    chosen = [n for n in _baseline if changes.query_after(n, _baseline) is not None]
    assert len(chosen) == 278 + 6
    assert [changes.query_rule(name) for name in chosen].count("U") == 6
    for name in chosen:
        assert changes.query_after(name, _baseline) != _baseline[name], name


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_cell_matches_the_fixture(
    cell: matrix.Cell, _baseline: dict[str, dict[str, Any]]
) -> None:
    assert await matrix.run_cell(cell) == _expected(cell.name, _baseline)


def test_write_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text("{}\n", encoding="utf-8")
    assert matrix.main(["--write"], path=target) == 1
    assert target.read_text(encoding="utf-8") == "{}\n"
