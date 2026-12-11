"""KIS 신규 주문의 출력·연속 조회·토큰·접속키의 결과가 고정 자료와 칸마다 같다 (#3560).

고정 자료(``tests/fixtures/kis_output_response_baseline.json``)는 고치기 전의 코드에서
``tests.unit.kis_output_matrix``로 한 번 뽑았다. #3563이 바꾼 연속 조회의 칸은
``tests.unit.kis_query_changes``가 고른 칸만, #3568이 바꾼 신규 주문의 조직번호의 칸도
같은 모듈이 고른 칸만 뒤의 기대로 덮는다. 어긋나는 칸은 코드를
고친다 — 고정 자료를 다시 뽑지 않는다. 세션은 모두 가짜라 외부 주소에 닿지 않는다.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import kis_output_matrix as matrix
from tests.unit import kis_query_changes as changes

_CELLS = matrix.cells()


@pytest.fixture(scope="module")
def _baseline() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = json.loads(
        matrix.FIXTURE.read_text(encoding="utf-8")
    )
    return loaded


def test_cell_names_match_the_fixture(_baseline: dict[str, dict[str, Any]]) -> None:
    assert sorted(c.name for c in _CELLS) == sorted(_baseline)


def test_table_size_and_kinds() -> None:
    assert 300 <= len(_CELLS) <= 450
    assert {c.kind for c in _CELLS} == {"order", "page", "token", "approval"}


_ORGNO_CELLS = frozenset(
    f"order_odno_text_orgno_{g}_{side}"
    for g in ("int", "list", "true")
    for side in ("buy", "sell")
)


def _after(name: str, record: dict[str, Any]) -> dict[str, Any] | None:
    after = changes.page_after(name, record)
    return changes.order_after(name, record) if after is None else after


def _expected(name: str, baseline: dict[str, dict[str, Any]]) -> dict[str, Any]:
    after = _after(name, baseline[name])
    return baseline[name] if after is None else after


def test_only_the_page_and_orgno_cells_change(
    _baseline: dict[str, dict[str, Any]],
) -> None:
    chosen = [n for n in _baseline if _after(n, _baseline[n]) is not None]
    assert len(chosen) == 101
    assert {n for n in chosen if not n.startswith("page_")} == _ORGNO_CELLS
    for name in chosen:
        assert _after(name, _baseline[name]) != _baseline[name], name


@pytest.mark.parametrize("cell", _CELLS, ids=[c.name for c in _CELLS])
async def test_cell_matches_the_fixture(
    cell: matrix.Cell,
    _baseline: dict[str, dict[str, Any]],
    kis_stream_external_guard: Any,
) -> None:
    result = await matrix.run_cell(
        cell, kis_stream_external_guard.original_get_approval_key
    )
    assert result == _expected(cell.name, _baseline)


def test_write_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "baseline.json"
    target.write_text("{}\n", encoding="utf-8")
    assert matrix.main(["--write"], path=target) == 1
    assert target.read_text(encoding="utf-8") == "{}\n"
