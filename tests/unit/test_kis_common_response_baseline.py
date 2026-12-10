"""KIS 공통 응답 처리의 결과가 고치기 전의 고정 자료와 칸마다 같다 (#3548).

고정 자료(``tests/fixtures/kis_common_response_baseline.json``)는 고치기 전의 코드에서
``tests.unit.kis_response_matrix``로 한 번 뽑았다. 어긋나는 칸은 코드를 고친다 —
고정 자료를 다시 뽑지 않는다. 세션은 모두 가짜라 외부 주소에 닿지 않는다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import kis_response_matrix as matrix

_CELLS = matrix.cells()


@pytest.fixture(scope="module")
def _baseline() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = json.loads(
        matrix.FIXTURE.read_text(encoding="utf-8")
    )
    return loaded


def test_cell_names_match_the_fixture(_baseline: dict[str, dict[str, Any]]) -> None:
    assert sorted(c.name for c in _CELLS) == sorted(_baseline)


def test_table_size_and_axes() -> None:
    assert 400 <= len(_CELLS) <= 600
    assert {c.status for c in _CELLS} == set(matrix.STATUSES)
    assert {c.tr_id for c in _CELLS} == set(matrix.TRS.values())
    assert {c.content_type for c in _CELLS} == {matrix.JSON_CT, matrix.HTML_CT}


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_cell_matches_the_fixture(
    cell: matrix.Cell, _baseline: dict[str, dict[str, Any]]
) -> None:
    assert await matrix.run_cell(cell) == _baseline[cell.name]


def test_write_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text("{}\n", encoding="utf-8")
    assert matrix.main(["--write"], path=target) == 1
    assert target.read_text(encoding="utf-8") == "{}\n"
