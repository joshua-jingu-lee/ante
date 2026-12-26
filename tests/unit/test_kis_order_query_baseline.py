"""KIS 주문의 조회와 일별 체결의 결과가 고정 자료와 같다 (#3576).

고정 자료(``tests/fixtures/kis_order_query_baseline.json``)는 고치기 전의 코드에서
``tests.unit.kis_order_query_matrix``로 한 번 뽑았다.
``tests.unit.kis_order_query_changes``가 칸의 이름에서 고른 칸만 뒤의 기대로 덮고,
나머지 칸은 고정 자료와 같아야 한다. 일별 체결의 행에 더해진 네 칸(#3858)은 이 표의
원시 행에 없으므로 늘 빈 값이고, 그 값을 기대에 더한다. 어긋나는 칸은 코드를
고친다 — 고정 자료를 다시 뽑지 않는다. 세션은 모두 가짜다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import kis_order_query_changes as changes
from tests.unit import kis_order_query_matrix as matrix

_CELLS = matrix.cells()

_NOT_GIVEN = {
    "original_order_id": "",
    "stop_price": None,
    "rejected_quantity": None,
    "cancelled": None,
}


@pytest.fixture(scope="module")
def _baseline() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = json.loads(
        matrix.FIXTURE.read_text(encoding="utf-8")
    )
    return loaded


def _expected(name: str, baseline: dict[str, dict[str, Any]]) -> dict[str, Any]:
    after = changes.after(name)
    expected = baseline[name] if after is None else after
    if not (name.startswith("history__") and isinstance(expected.get("value"), list)):
        return expected
    return {**expected, "value": [{**row, **_NOT_GIVEN} for row in expected["value"]]}


def test_cell_names_match_the_fixture(_baseline: dict[str, dict[str, Any]]) -> None:
    assert sorted(c.name for c in _CELLS) == sorted(_baseline)


def test_table_size_and_kinds() -> None:
    assert 900 <= len(_CELLS) <= 1000
    assert {c.kind for c in _CELLS} == set(matrix.KINDS)


def test_every_chosen_cell_changes(_baseline: dict[str, dict[str, Any]]) -> None:
    chosen = [n for n in _baseline if changes.after(n) is not None]
    assert len(chosen) == 380
    for name in chosen:
        assert changes.after(name) != _baseline[name], name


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
