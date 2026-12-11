"""예산 변경과 봇 유형 결재 매개변수의 표 테스트 (#3547, #3575).

검증기·실행기·전결 평가기가 같은 ``BudgetChangeParams``를 parse하는지, 그리고
#3530·#3531의 브랜치 리뷰가 만든 비교 표(검증기와 실행기가 같은 형식 판정을 쓰는가)를
고정 칸으로 남긴다. 봇 유형 다섯은 검증기와 실행기가 같은 모델을 parse하고 봇
관리자에 원값을 넘기는지 본다. 의존성은 모두 가짜이고 DB는 임시 디렉터리에 있다.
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

from tests.unit import approval_params_changes as changes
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


_BOT_TYPES = tuple(changes.BOT_KEYS)
_BOT_CALLS = {
    "bot_stop": "bot_manager.stop_bot",
    "bot_resume": "bot_manager.resume_bot",
    "bot_delete": "bot_manager.delete_bot",
    "bot_assign_strategy": "bot_manager.assign_strategy",
    "bot_change_strategy": "bot_manager.change_strategy",
}
_OFF_FORMAT: list[Any] = [7, True, ["x"], {"k": 1}, 1.5, b"x"]


def _bot_message(approval_type: str, key: str) -> str:
    return f"{approval_type} params.{key}는 문자열이어야 합니다"


def _count_bot_parses(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    from ante.approval.params import BotStrategyParams, BotTargetParams

    seen: list[tuple[str, Any]] = []
    for model in (BotTargetParams, BotStrategyParams):
        original = model.model_validate

        def _counting(
            obj: Any, *args: Any, _o: Any = original, _m: Any = model, **kw: Any
        ) -> Any:
            seen.append((_m.__name__, obj))
            return _o(obj, *args, **kw)

        monkeypatch.setattr(model, "model_validate", _counting)
    return seen


@pytest.mark.parametrize("approval_type", _BOT_TYPES)
async def test_bot_validator_and_executor_parse_the_same_model(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch, approval_type: str
) -> None:
    parses = _count_bot_parses(monkeypatch)
    service = run.s.approval_service
    valid = dict(matrix.VALID[approval_type])
    results = await _call(service._validators[approval_type], dict(valid))
    assert [r.grade for r in results] == ["pass"]
    validated = list(parses)
    await _call(service._executors[approval_type], dict(valid))
    executed = parses[len(validated) :]
    assert len(validated) == 1
    assert validated == executed
    assert validated[0][1] == valid


@pytest.mark.parametrize("approval_type", _BOT_TYPES)
async def test_bot_values_reach_the_manager_as_they_came(
    run: matrix._Run, approval_type: str
) -> None:
    service = run.s.approval_service
    params = {key: _Text(value) for key, value in matrix.VALID[approval_type].items()}
    results = await _call(service._validators[approval_type], dict(params))
    assert [r.grade for r in results] == ["pass"]
    await _call(service._executors[approval_type], dict(params))
    calls = [c for c in run.log.calls if c[0] == _BOT_CALLS[approval_type]]
    assert len(calls) == 1
    passed = calls[0][1]
    expected = [params[key] for key in changes.BOT_KEYS[approval_type]]
    assert len(passed) == len(expected)
    assert all(a is b for a, b in zip(passed, expected, strict=True))


@pytest.mark.parametrize("approval_type", _BOT_TYPES)
@pytest.mark.parametrize(
    "value", _OFF_FORMAT, ids=[f"v{i}" for i in range(len(_OFF_FORMAT))]
)
async def test_bot_off_format_is_rejected_on_every_site(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    service = run.s.approval_service
    for key in changes.BOT_KEYS[approval_type]:
        params = {**matrix.VALID[approval_type], key: value}
        message = _bot_message(approval_type, key)
        results = await _call(service._validators[approval_type], dict(params))
        assert [(r.grade, r.detail) for r in results] == [("fail", message)]
        with pytest.raises(ValueError) as caught:
            await _call(service._executors[approval_type], dict(params))
        assert str(caught.value) == message
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", _BOT_TYPES)
async def test_bot_off_format_submit_answers_with_the_validation_code(
    run: matrix._Run, approval_type: str
) -> None:
    from ante.approval.models import ApprovalValidationError
    from ante.contracts.helpers import error_spec_for_exception

    service = run.s.approval_service
    params = {**matrix.VALID[approval_type], "bot_id": ["x"]}
    with pytest.raises(ApprovalValidationError) as caught:
        await service.create(
            approval_type, matrix.REQUESTER, "가짜 제목", params=params
        )
    assert str(caught.value) == _bot_message(approval_type, "bot_id")
    assert error_spec_for_exception(caught.value).code == "APPROVAL_VALIDATION_ERROR"
    assert await service.count() == 0
    assert run.events == []


@pytest.mark.parametrize(
    "approval_type", ["bot_assign_strategy", "bot_change_strategy"]
)
async def test_bot_strategy_reports_the_first_declared_key(
    run: matrix._Run, approval_type: str
) -> None:
    service = run.s.approval_service
    params = {"bot_id": 7, "strategy_id": 7}
    results = await _call(service._validators[approval_type], dict(params))
    assert [r.detail for r in results] == [_bot_message(approval_type, "bot_id")]


_STOP_PASSES: list[Any] = [None, "", "b-missing", "b-running", "b-stopped"]


@pytest.mark.parametrize(
    "value", _STOP_PASSES, ids=[f"s{i}" for i in range(len(_STOP_PASSES))]
)
async def test_bot_stop_validator_sees_only_the_format(
    run: matrix._Run, value: Any
) -> None:
    validator = run.s.approval_service._validators["bot_stop"]
    assert not inspect.iscoroutinefunction(validator)
    for params in ({"bot_id": value}, {}):
        results = await _call(validator, params)
        assert [r.grade for r in results] == ["pass"]
    assert run.log.calls == []


def _not_objects(approval_type: str) -> list[Any]:
    pairs = [
        [key, matrix.VALID[approval_type][key]]
        for key in changes.BOT_KEYS[approval_type]
    ]
    return [pairs, "bot_id"]


def _raised(read: Any) -> tuple[type[BaseException], str]:
    try:
        read()
    except Exception as exc:
        return type(exc), str(exc)
    raise AssertionError("읽기가 예외 없이 끝났다")


@pytest.mark.parametrize("approval_type", _BOT_TYPES)
@pytest.mark.parametrize("index", [0, 1], ids=["o0", "o1"])
async def test_bot_params_that_are_not_objects_end_as_before(
    run: matrix._Run, approval_type: str, index: int
) -> None:
    from ante.approval.models import ApprovalStatus

    shape = _not_objects(approval_type)[index]
    service = run.s.approval_service
    validated = _raised(lambda: shape.get("bot_id", ""))
    executed = _raised(lambda: shape["bot_id"])
    with pytest.raises(validated[0]) as caught:
        await _call(service._validators[approval_type], shape)
    assert str(caught.value) == validated[1]
    with pytest.raises(validated[0]):
        await service.create(approval_type, matrix.REQUESTER, "가짜 제목", params=shape)
    assert await service.count() == 0
    with pytest.raises(executed[0]) as caught:
        await _call(service._executors[approval_type], shape)
    assert str(caught.value) == executed[1]
    cell = matrix.Cell("stored", approval_type, shape, "approve", False)
    await matrix._store(run, cell, ApprovalStatus.PENDING, shape)
    approved = await service.approve(matrix.FIXED_ID, "user-fake")
    assert approved.status == ApprovalStatus.EXECUTION_FAILED
    assert approved.history[-1]["detail"] == executed[1]
    assert run.log.calls == []
