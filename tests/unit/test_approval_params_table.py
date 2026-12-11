"""예산 변경 결재 매개변수의 표 테스트 (#3547).

검증기·실행기·전결 평가기가 같은 ``BudgetChangeParams``를 parse하는지, 그리고
#3530·#3531의 브랜치 리뷰가 만든 비교 표(검증기와 실행기가 같은 형식 판정을 쓰는가)를
고정 칸으로 남긴다. 의존성은 모두 가짜이고 DB는 임시 디렉터리에 있다.
"""

from __future__ import annotations

import inspect
from collections import UserDict
from collections.abc import AsyncIterator
from decimal import Decimal
from fractions import Fraction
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


class _Text(str):
    pass


class _Real(float):
    pass


class _Whole(int):
    pass


_AMOUNT_MESSAGE = "amount는 불리언이 아닌 0 이상의 유한한 숫자여야 합니다"
_CURRENT_MESSAGE = "current는 불리언이 아닌 0 이상의 유한한 숫자여야 합니다"
_REJECTED_AMOUNTS: list[Any] = [
    Decimal("5"),
    Fraction(1, 2),
    complex(1, 0),
    b"5",
    (500,),
]
_PASSED_THROUGH: list[tuple[str, Any]] = [
    ("amount", _Real(5.0)),
    ("amount", _Whole(5)),
    ("bot_id", _Text("b-stopped")),
    ("current", _Whole(3)),
    ("current", _Real(3.0)),
]


@pytest.mark.parametrize(
    "amount", _REJECTED_AMOUNTS, ids=[f"r{i}" for i in range(len(_REJECTED_AMOUNTS))]
)
async def test_amount_outside_the_judgement_is_rejected_on_every_site(
    run: matrix._Run, amount: Any
) -> None:
    service = run.s.approval_service
    params = {**_VALID, "amount": amount}
    results = await _call(service._validators["budget_change"], dict(params))
    assert [(r.grade, r.detail) for r in results] == [
        ("fail", _FORMAT_PREFIX + _AMOUNT_MESSAGE)
    ]
    with pytest.raises(ValueError):
        await _call(service._executors["budget_change"], dict(params))
    evaluator = service._auto_approve
    assert await evaluator.should_auto_approve("budget_change", dict(params)) is False
    assert not [c for c in run.log.calls if c[0] == "treasury.update_budget"]


async def test_current_outside_the_judgement_is_rejected(run: matrix._Run) -> None:
    service = run.s.approval_service
    params = {**_VALID, "current": Decimal(3)}
    results = await _call(service._validators["budget_change"], dict(params))
    assert [(r.grade, r.detail) for r in results] == [
        ("fail", _FORMAT_PREFIX + _CURRENT_MESSAGE)
    ]


@pytest.mark.parametrize(
    ("key", "value"),
    _PASSED_THROUGH,
    ids=[f"p{i}" for i in range(len(_PASSED_THROUGH))],
)
async def test_accepted_values_reach_the_treasury_as_they_came(
    run: matrix._Run, key: str, value: Any
) -> None:
    service = run.s.approval_service
    params = {**_VALID, key: value}
    results = await _call(service._validators["budget_change"], dict(params))
    assert [r.grade for r in results] == ["pass"]
    await _call(service._executors["budget_change"], dict(params))
    updates = [c[1] for c in run.log.calls if c[0] == "treasury.update_budget"]
    assert len(updates) == 1
    bot_id, amount = updates[0]
    assert bot_id is params["bot_id"]
    assert amount is params["amount"]


@pytest.mark.parametrize("shape", [["x"], "x", 7], ids=["n0", "n1", "n2"])
async def test_non_object_params_end_as_before(run: matrix._Run, shape: Any) -> None:
    service = run.s.approval_service
    with pytest.raises(AttributeError):
        await _call(service._validators["budget_change"], shape)
    with pytest.raises(AttributeError):
        await _call(service._executors["budget_change"], shape)
    with pytest.raises(AttributeError):
        await service._auto_approve.should_auto_approve("budget_change", shape)


async def test_mapping_that_is_not_a_dict_is_read_like_a_dict(
    run: matrix._Run,
) -> None:
    service = run.s.approval_service
    params = UserDict(_VALID)
    results = await _call(service._validators["budget_change"], params)
    assert [r.grade for r in results] == ["pass"]
    evaluator = service._auto_approve
    assert await evaluator.should_auto_approve("budget_change", params) is True
    await _call(service._executors["budget_change"], params)
    updates = [c[1] for c in run.log.calls if c[0] == "treasury.update_budget"]
    assert updates == [(_VALID["bot_id"], _VALID["amount"])]
