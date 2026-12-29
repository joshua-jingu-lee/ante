"""KIS 공통 응답 처리의 결과가 고치기 전의 고정 자료와 칸마다 같다 (#3548).

고정 자료(``tests/fixtures/kis_common_response_baseline.json``)는 고치기 전의 코드에서
``tests.unit.kis_response_matrix``로 한 번 뽑았다. 어긋나는 칸은 코드를 고친다 —
고정 자료를 다시 뽑지 않는다. #3951이 바꾼 칸은 차단기의 값만 다르고,
그 칸은 응답의 꼴에서 고른다(``_uncounted``).
세션은 모두 가짜라 외부 주소에 닿지 않는다.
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


def _uncounted(cell: matrix.Cell, before: dict[str, Any]) -> bool:
    """증권사가 답한 거부라 이제 차단기의 실패로 세지 않는 칸인지(#3951)."""
    if not before["breaker"] or not isinstance(cell.body, bytes):
        return False
    try:
        fields = json.loads(cell.body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(fields, dict) or fields.get("rt_cd") != "1":
        return False
    code = fields.get("msg_cd", "")
    if cell.status == 200:
        return code in ("", "FAKE3548")
    query = cell.tr_id == matrix.QUERY_TR
    return cell.status in (500, 503) and query and code == "FAKE3548"


def test_only_the_answered_refusals_are_no_longer_counted(
    _baseline: dict[str, dict[str, Any]],
) -> None:
    assert sum(_uncounted(c, _baseline[c.name]) for c in _CELLS) == 23


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_cell_matches_the_fixture(
    cell: matrix.Cell, _baseline: dict[str, dict[str, Any]]
) -> None:
    before = _baseline[cell.name]
    after = {**before, "breaker": 0} if _uncounted(cell, before) else before
    assert await matrix.run_cell(cell) == after


def test_write_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text("{}\n", encoding="utf-8")
    assert matrix.main(["--write"], path=target) == 1
    assert target.read_text(encoding="utf-8") == "{}\n"
