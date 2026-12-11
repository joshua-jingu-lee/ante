"""예산 변경 결재 매개변수의 표 테스트 (#3547).

검증기·실행기·전결 평가기가 같은 ``BudgetChangeParams``를 parse하는지, 그리고
#3530·#3531의 브랜치 리뷰가 만든 비교 표(검증기와 실행기가 같은 형식 판정을 쓰는가)를
고정 칸으로 남긴다. 의존성은 모두 가짜이고 DB는 임시 디렉터리에 있다.
"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.unit import approval_params_matrix as matrix

_VALID = dict(matrix.VALID["budget_change"])
_BUDGET_SHAPES = matrix.SHAPES["budget_change"]
_FORMAT_PREFIX = "budget_change params."


@pytest.fixture
async def run(tmp_path: Path) -> AsyncIterator[matrix._Run]:
    built = await matrix._build(tmp_path, auto=True)
    try:
        yield built
    finally:
        await matrix._close(built)


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    from ante.approval.params import BudgetChangeParams

    seen: list[dict[str, Any]] = []
    original = BudgetChangeParams.model_validate

    def _counting(obj: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(obj)
        return original(obj, *args, **kwargs)

    monkeypatch.setattr(BudgetChangeParams, "model_validate", _counting)
    return seen


async def _call(fn: Any, *args: Any) -> Any:
    result = fn(*args)
    if inspect.isawaitable(result):
        result = await result
    return result


async def test_validator_parses_the_model(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    parses = _count_parses(monkeypatch)
    service = run.s.approval_service
    await _call(service._validators["budget_change"], dict(_VALID))
    assert parses == [_VALID]


async def test_executor_parses_the_model(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    parses = _count_parses(monkeypatch)
    service = run.s.approval_service
    await _call(service._executors["budget_change"], dict(_VALID))
    assert parses == [_VALID]


async def test_evaluator_parses_the_model(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    parses = _count_parses(monkeypatch)
    evaluator = run.s.approval_service._auto_approve
    assert await evaluator.should_auto_approve("budget_change", dict(_VALID))
    assert parses == [_VALID]


async def _format_verdicts(
    run: matrix._Run, params: dict[str, Any]
) -> tuple[str | None, str | None]:
    service = run.s.approval_service
    results = await _call(service._validators["budget_change"], dict(params))
    validated = next(
        (r.detail for r in results if r.detail.startswith(_FORMAT_PREFIX)), None
    )
    try:
        await _call(service._executors["budget_change"], dict(params))
    except ValueError as exc:
        executed: str | None = str(exc)
    else:
        executed = None
    return validated, executed


@pytest.mark.parametrize(
    "index",
    [i for i, shape in enumerate(_BUDGET_SHAPES) if shape.get("account_id") == "acc-a"],
)
async def test_validator_and_executor_share_the_format_verdict(
    run: matrix._Run, index: int
) -> None:
    params = _BUDGET_SHAPES[index]
    validated, executed = await _format_verdicts(run, params)
    if validated is not None and validated.startswith(_FORMAT_PREFIX + "current"):
        assert executed is None
    else:
        assert validated == executed
