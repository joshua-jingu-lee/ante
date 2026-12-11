"""결재 요청 매개변수 처리의 결과가 고치기 전의 고정 자료와 칸마다 같다 (#3547).

고정 자료(``tests/fixtures/approval_params_baseline.json``)는 고치기 전의 코드에서
``tests.unit.approval_params_matrix``로 한 번 뽑았다. 어긋나는 칸은 코드를 고친다 —
고정 자료를 다시 뽑지 않는다. 의존성은 모두 가짜이고 DB는 임시 디렉터리에 있다.
판정으로 바뀐 칸은 고정 자료를 그대로 두고 ``approval_params_overrides.json``의
새 기록을 겹친다 — 그 칸의 집합은 아래 테스트가 리터럴로 잠근다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import approval_params_matrix as matrix

_CELLS = matrix.cells()
_OVERRIDES = matrix.FIXTURE.with_name("approval_params_overrides.json")
_OVERRIDDEN = {
    "budget_change-18-evaluate-on",
    "budget_change-63-evaluate-on",
    "budget_change-64-evaluate-on",
}


@pytest.fixture(scope="module")
def _baseline() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = json.loads(
        matrix.FIXTURE.read_text(encoding="utf-8")
    )
    return loaded


@pytest.fixture(scope="module")
def _expected(_baseline: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    return _baseline | {name: entry["record"] for name, entry in overrides.items()}


def test_overrides_are_exactly_the_judged_cells() -> None:
    overrides = json.loads(_OVERRIDES.read_text(encoding="utf-8"))
    assert set(overrides) == _OVERRIDDEN
    assert all(set(entry) == {"reason", "record"} for entry in overrides.values())
    assert all(entry["reason"] for entry in overrides.values())


def test_cell_names_match_the_fixture(_baseline: dict[str, dict[str, Any]]) -> None:
    assert sorted(c.name for c in _CELLS) == sorted(_baseline)


def test_table_axes() -> None:
    assert {c.type for c in _CELLS} == set(matrix.TYPES)
    assert len(matrix.TYPES) == 10
    assert {c.path for c in _CELLS} == set(matrix.PATHS)
    for approval_type in matrix.TYPES:
        for path in matrix.AUTO_PATHS:
            autos = {
                c.auto for c in _CELLS if (c.type, c.path) == (approval_type, path)
            }
            assert autos == {False, True}


def test_budget_change_cells_carry_the_locked_records(
    _baseline: dict[str, dict[str, Any]],
) -> None:
    budget = {k: v for k, v in _baseline.items() if k.startswith("budget_change-")}
    evaluated = [
        v for k, v in budget.items() if k.endswith("-evaluate-on") and v["value"]
    ]
    assert any(
        call[0] == "treasury.get_budget" and call[1] == [["str", "''"]]
        for record in evaluated
        for call in record["calls"]
    )
    updates = [
        call[1][1][0]
        for k, v in budget.items()
        if k.endswith("-exec-off")
        for call in v["calls"]
        if call[0] == "treasury.update_budget"
    ]
    assert {"int", "float"} <= set(updates)
    exec_errors = {
        v["type"]
        for k, v in budget.items()
        if k.endswith("-exec-off") and v["outcome"] == "error"
    }
    assert {"InvalidAccountIdError", "ValueError", "KeyError"} <= exec_errors


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_cell_matches_the_fixture(
    cell: matrix.Cell, _expected: dict[str, dict[str, Any]]
) -> None:
    assert await matrix.run_cell(cell) == _expected[cell.name]


def test_write_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text("{}\n", encoding="utf-8")
    assert matrix.main(["--write"], path=target) == 1
    assert target.read_text(encoding="utf-8") == "{}\n"


def test_only_rewrites_one_type_and_keeps_the_rest(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text(
        json.dumps({"bot_stop-00-exec-off": {"kept": 1}, "bot_resume-99-x": {}}),
        encoding="utf-8",
    )
    assert matrix.main(["--write", "--only", "bot_resume"], path=target) == 0
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["bot_stop-00-exec-off"] == {"kept": 1}
    assert "bot_resume-99-x" not in written
    assert sorted(k for k in written if k.startswith("bot_resume-")) == sorted(
        c.name for c in matrix.cells("bot_resume")
    )
