"""예산 변경·봇 유형·전략·규칙 변경의 결재 매개변수의 표 테스트 (#3547, #3575, #3579).

검증기·실행기·전결 평가기가 같은 ``BudgetChangeParams``를 parse하는지, 그리고
#3530·#3531의 브랜치 리뷰가 만든 비교 표(검증기와 실행기가 같은 형식 판정을 쓰는가)를
고정 칸으로 남긴다. 봇 유형 다섯은 검증기와 실행기가 같은 모델을 parse하고 봇
관리자에 원값을 넘기는지 본다. 전략의 채택과 폐기와 규칙 변경도 같은 모델을 읽고
원값을 레지스트리와 저장소와 규칙 엔진에 넘기는지 본다. 의존성은 모두 가짜이고 DB는
임시 디렉터리에 있다.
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


_NOT_AN_OBJECT = "결재 params는 객체여야 합니다"


@pytest.mark.parametrize("shape", [["x"], "x", 7], ids=["n0", "n1", "n2"])
async def test_non_object_params_are_rejected_on_every_site(
    run: matrix._Run, shape: Any
) -> None:
    service = run.s.approval_service
    results = await _call(service._validators["budget_change"], shape)
    assert [(r.grade, r.detail) for r in results] == [("fail", _NOT_AN_OBJECT)]
    with pytest.raises(ValueError) as caught:
        await _call(service._executors["budget_change"], shape)
    assert str(caught.value) == _NOT_AN_OBJECT
    evaluator = service._auto_approve
    assert await evaluator.should_auto_approve("budget_change", shape) is False
    assert run.log.calls == []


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


@pytest.mark.parametrize("approval_type", _BOT_TYPES)
@pytest.mark.parametrize("index", [0, 1], ids=["o0", "o1"])
async def test_bot_params_that_are_not_objects_are_rejected(
    run: matrix._Run, approval_type: str, index: int
) -> None:
    from ante.approval.models import ApprovalStatus, ApprovalValidationError

    shape = _not_objects(approval_type)[index]
    service = run.s.approval_service
    results = await _call(service._validators[approval_type], shape)
    assert [(r.grade, r.detail) for r in results] == [("fail", _NOT_AN_OBJECT)]
    with pytest.raises(ApprovalValidationError) as caught:
        await service.create(approval_type, matrix.REQUESTER, "가짜 제목", params=shape)
    assert str(caught.value) == _NOT_AN_OBJECT
    assert await service.count() == 0
    with pytest.raises(ValueError) as raised:
        await _call(service._executors[approval_type], shape)
    assert str(raised.value) == _NOT_AN_OBJECT
    cell = matrix.Cell("stored", approval_type, shape, "approve", False)
    await matrix._store(run, cell, ApprovalStatus.PENDING, shape)
    approved = await service.approve(matrix.FIXED_ID, "user-fake")
    assert approved.status == ApprovalStatus.EXECUTION_FAILED
    assert approved.history[-1]["detail"] == _NOT_AN_OBJECT
    assert run.log.calls == []


_NOT_OBJECTS: list[Any] = [["x"], "x", 7, UserDict({"k": 1})]
_EMPTY_VALUES: list[Any] = [None, [], "", 0, False]
_NOT_OBJECT_IDS = [f"n{i}" for i in range(len(_NOT_OBJECTS))]
_EMPTY_IDS = [f"e{i}" for i in range(len(_EMPTY_VALUES))]
_READING_EXECUTORS = (
    "budget_change",
    "rule_change",
    *changes.BOT_KEYS,
    *changes.STRATEGY_TYPES,
)


async def _fresh_create(tmp: Path, approval_type: str, params: Any) -> Any:
    tmp.mkdir()
    built = await matrix._build(tmp, auto=False)
    try:
        service = built.s.approval_service
        try:
            request = await service.create(
                approval_type, matrix.REQUESTER, "가짜 제목", params=params
            )
        except Exception as exc:
            return type(exc).__name__, getattr(exc, "code", None), str(exc)
        return "stored", request.status, request.params, built.log.calls
    finally:
        await matrix._close(built)


@pytest.mark.parametrize("approval_type", matrix.TYPES)
@pytest.mark.parametrize("shape", _NOT_OBJECTS, ids=_NOT_OBJECT_IDS)
async def test_non_object_submit_and_reopen_answer_with_the_validation_code(
    run: matrix._Run, approval_type: str, shape: Any
) -> None:
    from ante.approval.models import ApprovalStatus, ApprovalValidationError
    from ante.contracts.helpers import error_spec_for_exception

    service = run.s.approval_service
    with pytest.raises(ApprovalValidationError) as caught:
        await service.create(approval_type, matrix.REQUESTER, "가짜 제목", params=shape)
    assert str(caught.value) == _NOT_AN_OBJECT
    assert error_spec_for_exception(caught.value).code == "APPROVAL_VALIDATION_ERROR"
    assert await service.count() == 0
    assert run.events == []
    cell = matrix.Cell("stored", approval_type, shape, "reopen", False)
    await matrix._store(run, cell, ApprovalStatus.REJECTED, matrix.VALID[approval_type])
    with pytest.raises(ApprovalValidationError) as reopened:
        await service.reopen(matrix.FIXED_ID, matrix.REQUESTER, params=shape)
    assert str(reopened.value) == _NOT_AN_OBJECT
    stored = await service.get(matrix.FIXED_ID)
    assert stored is not None
    assert stored.status == ApprovalStatus.REJECTED
    assert stored.params == matrix.VALID[approval_type]
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", matrix.TYPES)
@pytest.mark.parametrize("value", _EMPTY_VALUES, ids=_EMPTY_IDS)
async def test_empty_params_on_submit_are_read_as_an_empty_object(
    tmp_path: Path, approval_type: str, value: Any
) -> None:
    empty = await _fresh_create(tmp_path / "a", approval_type, {})
    given = await _fresh_create(tmp_path / "b", approval_type, value)
    assert given == empty


@pytest.mark.parametrize("approval_type", matrix.TYPES)
@pytest.mark.parametrize("value", _EMPTY_VALUES[1:], ids=_EMPTY_IDS[1:])
async def test_empty_non_object_params_on_reopen_are_rejected(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    from ante.approval.models import ApprovalStatus, ApprovalValidationError
    from ante.contracts.helpers import error_spec_for_exception

    service = run.s.approval_service
    cell = matrix.Cell("stored", approval_type, value, "reopen", False)
    await matrix._store(run, cell, ApprovalStatus.REJECTED, matrix.VALID[approval_type])
    with pytest.raises(ApprovalValidationError) as caught:
        await service.reopen(matrix.FIXED_ID, matrix.REQUESTER, params=value)
    assert str(caught.value) == _NOT_AN_OBJECT
    assert error_spec_for_exception(caught.value).code == "APPROVAL_VALIDATION_ERROR"
    stored = await service.get(matrix.FIXED_ID)
    assert stored is not None
    assert stored.status == ApprovalStatus.REJECTED
    assert stored.params == matrix.VALID[approval_type]
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", matrix.TYPES)
@pytest.mark.parametrize("shape", _NOT_OBJECTS[:3], ids=_NOT_OBJECT_IDS[:3])
async def test_stored_non_object_params_fail_without_calls(
    run: matrix._Run, approval_type: str, shape: Any
) -> None:
    from ante.approval.models import ApprovalStatus

    service = run.s.approval_service
    cell = matrix.Cell("stored", approval_type, shape, "approve", False)
    await matrix._store(run, cell, ApprovalStatus.PENDING, shape)
    approved = await service.approve(matrix.FIXED_ID, "user-fake")
    assert approved.status == ApprovalStatus.EXECUTION_FAILED
    if approval_type in _READING_EXECUTORS:
        assert approved.history[-1]["detail"] == _NOT_AN_OBJECT
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", _READING_EXECUTORS)
@pytest.mark.parametrize("shape", _NOT_OBJECTS[:3], ids=_NOT_OBJECT_IDS[:3])
async def test_executors_reject_non_object_params(
    run: matrix._Run, approval_type: str, shape: Any
) -> None:
    service = run.s.approval_service
    with pytest.raises(ValueError) as caught:
        await _call(service._executors[approval_type], shape)
    assert str(caught.value) == _NOT_AN_OBJECT
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", matrix.TYPES)
@pytest.mark.parametrize("shape", _NOT_OBJECTS[:3], ids=_NOT_OBJECT_IDS[:3])
async def test_evaluator_does_not_approve_non_object_params(
    run: matrix._Run, approval_type: str, shape: Any
) -> None:
    evaluator = run.s.approval_service._auto_approve
    verdict = await evaluator.should_auto_approve(approval_type, shape)
    assert verdict is (approval_type == "bot_stop")
    assert run.log.calls == []


async def test_service_and_evaluator_read_the_account_through_one_entry(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ante.approval import auto_approve, params, service

    entry = params.approval_account_id
    assert service.approval_account_id is entry
    assert auto_approve.approval_account_id is entry
    seen: list[Any] = []

    def _counting(obj: Any) -> Any:
        seen.append(obj)
        return entry(obj)

    monkeypatch.setattr(service, "approval_account_id", _counting)
    monkeypatch.setattr(auto_approve, "approval_account_id", _counting)
    shape = dict(matrix.VALID["bot_create"])
    await run.s.approval_service.create(
        "bot_create", matrix.REQUESTER, "가짜 제목", params=shape
    )
    assert len(seen) == 2
    assert all(obj is shape for obj in seen)


_OFF_ACCOUNTS: list[Any] = [7, True, ["acc-a"], {"k": 1}, 1.5, b"x"]
_OFF_ACCOUNT_IDS = [f"a{i}" for i in range(len(_OFF_ACCOUNTS))]


def _account_message(approval_type: str, step: str) -> str:
    return f"(approval.{approval_type}.{step}) account_id는 문자열이어야 합니다"


@pytest.mark.parametrize("approval_type", ["budget_change", "rule_change"])
@pytest.mark.parametrize("value", _OFF_ACCOUNTS, ids=_OFF_ACCOUNT_IDS)
async def test_top_account_off_format_behind_a_config_account_is_a_validation_error(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    from ante.approval.models import ApprovalStatus, ApprovalValidationError
    from ante.contracts.helpers import error_spec_for_exception

    service = run.s.approval_service
    shape = {
        **matrix.VALID[approval_type],
        "config": {"account_id": "acc-a"},
        "account_id": value,
    }
    with pytest.raises(ApprovalValidationError) as caught:
        await service.create(approval_type, matrix.REQUESTER, "가짜 제목", params=shape)
    assert str(caught.value) == _account_message(approval_type, "validate")
    assert error_spec_for_exception(caught.value).code == "APPROVAL_VALIDATION_ERROR"
    assert await service.count() == 0
    cell = matrix.Cell("stored", approval_type, shape, "reopen", False)
    await matrix._store(run, cell, ApprovalStatus.REJECTED, matrix.VALID[approval_type])
    with pytest.raises(ApprovalValidationError) as reopened:
        await service.reopen(matrix.FIXED_ID, matrix.REQUESTER, params=shape)
    assert str(reopened.value) == _account_message(approval_type, "validate")


@pytest.mark.parametrize("approval_type", ["budget_change", "rule_change"])
@pytest.mark.parametrize("value", _OFF_ACCOUNTS, ids=_OFF_ACCOUNT_IDS)
@pytest.mark.parametrize("config", [{"account_id": None}, {}], ids=["c0", "c1"])
async def test_first_account_off_format_is_an_account_validation_error(
    run: matrix._Run, approval_type: str, value: Any, config: dict[str, Any]
) -> None:
    from ante.account.errors import InvalidAccountIdError
    from ante.contracts.helpers import error_spec_for_exception

    service = run.s.approval_service
    for shape in (
        {**matrix.VALID[approval_type], "config": {"account_id": value}},
        {**matrix.VALID[approval_type], "config": config, "account_id": value},
    ):
        with pytest.raises(InvalidAccountIdError) as caught:
            await service.create(
                approval_type, matrix.REQUESTER, "가짜 제목", params=shape
            )
        assert str(caught.value) == _account_message(approval_type, "create")
        assert error_spec_for_exception(caught.value).code == "VALIDATION_ERROR"
    assert await service.count() == 0
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", ["budget_change", "rule_change"])
async def test_config_account_and_top_account_that_are_both_strings_end_as_before(
    tmp_path: Path, approval_type: str
) -> None:
    shape = {**matrix.VALID[approval_type], "config": {"account_id": "acc-b"}}
    outcome = await _fresh_create(tmp_path / "a", approval_type, shape)
    assert outcome[:3] == ("stored", "pending", shape)


@pytest.mark.parametrize("value", _OFF_ACCOUNTS, ids=_OFF_ACCOUNT_IDS)
async def test_bot_create_evaluator_does_not_look_up_an_off_format_account(
    run: matrix._Run, value: Any
) -> None:
    evaluator = run.s.approval_service._auto_approve
    config = dict(matrix.VALID["bot_create"]["config"])
    in_config = {"config": {**config, "account_id": value}}
    config.pop("account_id")
    on_top = {"config": config, "account_id": value}
    for shape in (in_config, on_top):
        assert await evaluator.should_auto_approve("bot_create", shape) is False
    assert run.log.calls == []


async def test_account_values_reach_the_lookups_as_they_came(
    run: matrix._Run,
) -> None:
    service = run.s.approval_service
    budget = {**_VALID, "account_id": _Text("acc-a")}
    await _call(service._executors["budget_change"], budget)
    gets = [c[1] for c in run.log.calls if c[0] == "treasury_manager.get"]
    assert len(gets) == 1
    assert gets[0][0] is budget["account_id"]
    account = _Text("acc-a")
    shape = {"config": {**matrix.VALID["bot_create"]["config"], "account_id": account}}
    evaluator = service._auto_approve
    assert await evaluator.should_auto_approve("bot_create", shape) is True
    lookups = [c[1] for c in run.log.calls if c[0] == "account_service.get"]
    assert len(lookups) == 1
    assert lookups[0][0] is account


_STRATEGY_TYPES = changes.STRATEGY_TYPES
_STRATEGY_KEYS = ("strategy_id", "report_id")


def _count_model_parses(monkeypatch: pytest.MonkeyPatch, model_name: str) -> list[Any]:
    from ante.approval import params as params_module

    model = getattr(params_module, model_name)
    seen: list[Any] = []
    original = model.model_validate

    def _counting(obj: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(obj)
        return original(obj, *args, **kwargs)

    monkeypatch.setattr(model, "model_validate", _counting)
    return seen


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
async def test_strategy_validator_and_executor_parse_the_same_model(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch, approval_type: str
) -> None:
    parses = _count_model_parses(monkeypatch, "StrategyRefParams")
    service = run.s.approval_service
    valid = dict(matrix.VALID[approval_type])
    results = await _call(service._validators[approval_type], dict(valid))
    assert [r.grade for r in results] == ["pass"]
    validated = list(parses)
    await _call(service._executors[approval_type], dict(valid))
    executed = parses[len(validated) :]
    assert validated == [valid]
    assert executed == [valid]


_STRATEGY_CALLS = {
    "strategy_adopt": (
        "strategy_registry.adopt_via_approval",
        "report_store.update_status",
    ),
    "strategy_retire": (
        "report_store.update_status",
        "strategy_registry.update_status",
    ),
}


def _strategy_mutations(run: matrix._Run, approval_type: str) -> list[Any]:
    names = _STRATEGY_CALLS[approval_type]
    return [c for c in run.log.calls if c[0] in names]


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
async def test_strategy_values_reach_the_registry_and_store_as_they_came(
    run: matrix._Run, approval_type: str
) -> None:
    service = run.s.approval_service
    params = {key: _Text(value) for key, value in matrix.VALID[approval_type].items()}
    results = await _call(service._validators[approval_type], dict(params))
    assert [r.grade for r in results] == ["pass"]
    looked_up = [c[1][0] for c in run.log.calls if c[0] == "strategy_registry.get"]
    assert looked_up == [params["strategy_id"]]
    assert looked_up[0] is params["strategy_id"]
    reports = [c[1][0] for c in run.log.calls if c[0] == "report_store.get"]
    assert reports == [params["report_id"]]
    assert reports[0] is params["report_id"]
    before = len(run.log.calls)
    await _call(service._executors[approval_type], dict(params))
    mutations = [c for c in _strategy_mutations(run, approval_type)]
    assert [c[0] for c in mutations] == list(_STRATEGY_CALLS[approval_type])
    by_name = {c[0]: c[1][0] for c in mutations}
    strategy_name = next(n for n in by_name if n.startswith("strategy_registry"))
    assert by_name[strategy_name] is params["strategy_id"]
    assert by_name["report_store.update_status"] is params["report_id"]
    looked_after = [
        c[1][0] for c in run.log.calls[before:] if c[0] == "strategy_registry.get"
    ]
    assert looked_after == [params["strategy_id"]]
    assert looked_after[0] is params["strategy_id"]


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
@pytest.mark.parametrize(
    "value", _OFF_FORMAT, ids=[f"v{i}" for i in range(len(_OFF_FORMAT))]
)
async def test_strategy_id_off_format_is_rejected_on_every_site(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    from ante.approval.models import ApprovalValidationError
    from ante.contracts.helpers import error_spec_for_exception

    service = run.s.approval_service
    params = {**matrix.VALID[approval_type], "strategy_id": value}
    message = _bot_message(approval_type, "strategy_id")
    results = await _call(service._validators[approval_type], dict(params))
    assert [(r.grade, r.detail) for r in results] == [("fail", message)]
    with pytest.raises(ValueError) as caught:
        await _call(service._executors[approval_type], dict(params))
    assert str(caught.value) == message
    with pytest.raises(ApprovalValidationError) as submitted:
        await service.create(
            approval_type, matrix.REQUESTER, "가짜 제목", params=params
        )
    assert str(submitted.value) == message
    assert error_spec_for_exception(submitted.value).code == "APPROVAL_VALIDATION_ERROR"
    assert await service.count() == 0
    assert run.log.calls == []


_STORED_OFF_FORMAT = _OFF_FORMAT[:5]
_STORED_IDS = [f"j{i}" for i in range(len(_STORED_OFF_FORMAT))]


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
@pytest.mark.parametrize("value", _STORED_OFF_FORMAT, ids=_STORED_IDS)
async def test_stored_strategy_id_off_format_fails_without_calls(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    from ante.approval.models import ApprovalStatus

    service = run.s.approval_service
    params = {**matrix.VALID[approval_type], "strategy_id": value}
    cell = matrix.Cell("stored", approval_type, params, "approve", False)
    await matrix._store(run, cell, ApprovalStatus.PENDING, params)
    approved = await service.approve(matrix.FIXED_ID, "user-fake")
    assert approved.status == ApprovalStatus.EXECUTION_FAILED
    assert approved.history[-1]["detail"] == _bot_message(approval_type, "strategy_id")
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
@pytest.mark.parametrize(
    "value", _OFF_FORMAT, ids=[f"v{i}" for i in range(len(_OFF_FORMAT))]
)
async def test_report_id_off_format_is_rejected_on_submit_and_reopen(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    from ante.approval.models import ApprovalStatus, ApprovalValidationError

    service = run.s.approval_service
    params = {**matrix.VALID[approval_type], "report_id": value}
    message = _bot_message(approval_type, "report_id")
    results = await _call(service._validators[approval_type], dict(params))
    assert [(r.grade, r.detail) for r in results] == [("fail", message)]
    with pytest.raises(ApprovalValidationError) as submitted:
        await service.create(
            approval_type, matrix.REQUESTER, "가짜 제목", params=params
        )
    assert str(submitted.value) == message
    assert await service.count() == 0
    cell = matrix.Cell("stored", approval_type, params, "reopen", False)
    await matrix._store(run, cell, ApprovalStatus.REJECTED, matrix.VALID[approval_type])
    with pytest.raises(ApprovalValidationError) as reopened:
        await service.reopen(matrix.FIXED_ID, matrix.REQUESTER, params=params)
    assert str(reopened.value) == message
    stored = await service.get(matrix.FIXED_ID)
    assert stored is not None
    assert stored.status == ApprovalStatus.REJECTED
    assert run.log.calls == []


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
@pytest.mark.parametrize("value", _STORED_OFF_FORMAT, ids=_STORED_IDS)
async def test_stored_report_id_off_format_is_executed_as_before(
    run: matrix._Run, approval_type: str, value: Any
) -> None:
    from ante.approval.models import ApprovalStatus

    service = run.s.approval_service
    params = {**matrix.VALID[approval_type], "report_id": value}
    cell = matrix.Cell("stored", approval_type, params, "approve", False)
    await matrix._store(run, cell, ApprovalStatus.PENDING, params)
    approved = await service.approve(matrix.FIXED_ID, "user-fake")
    assert approved.status == ApprovalStatus.APPROVED
    assert approved.history[-1]["action"] == "executed"
    mutations = _strategy_mutations(run, approval_type)
    assert [c[0] for c in mutations] == list(_STRATEGY_CALLS[approval_type])
    (report_args,) = [c[1] for c in mutations if c[0] == "report_store.update_status"]
    assert report_args[0] == value


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
async def test_strategy_model_reports_the_first_declared_key(
    run: matrix._Run, approval_type: str
) -> None:
    service = run.s.approval_service
    params = {"strategy_id": 7, "report_id": 7}
    message = _bot_message(approval_type, "strategy_id")
    results = await _call(service._validators[approval_type], dict(params))
    assert [r.detail for r in results] == [message]
    with pytest.raises(ValueError) as caught:
        await _call(service._executors[approval_type], dict(params))
    assert str(caught.value) == message


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
@pytest.mark.parametrize("key", _STRATEGY_KEYS)
@pytest.mark.parametrize("value", [None, ""], ids=["k0", "k1"])
async def test_strategy_empty_values_are_missing_as_before(
    run: matrix._Run, approval_type: str, key: str, value: Any
) -> None:
    service = run.s.approval_service
    params = {**matrix.VALID[approval_type], key: value}
    results = await _call(service._validators[approval_type], dict(params))
    assert [(r.grade, r.detail) for r in results] == [
        ("fail", f"{key}가 누락되었습니다")
    ]


@pytest.mark.parametrize("approval_type", _STRATEGY_TYPES)
@pytest.mark.parametrize("shape", _NOT_OBJECTS[:3], ids=_NOT_OBJECT_IDS[:3])
async def test_strategy_validators_reject_non_object_params(
    run: matrix._Run, approval_type: str, shape: Any
) -> None:
    service = run.s.approval_service
    results = await _call(service._validators[approval_type], shape)
    assert [(r.grade, r.detail) for r in results] == [("fail", _NOT_AN_OBJECT)]
    assert run.log.calls == []


async def test_rule_values_reach_the_rule_engine_as_they_came(
    run: matrix._Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    parses = _count_model_parses(monkeypatch, "RuleChangeParams")
    service = run.s.approval_service
    params = dict(matrix.VALID["rule_change"])
    rules = params["rules"]
    results = await _call(service._validators["rule_change"], params)
    assert [r.grade for r in results] == ["pass"]
    (checked,) = [
        c[1]
        for c in run.log.calls
        if c[0] == "rule_engine_manager.strategy_rules_error"
    ]
    assert checked[1] is rules
    await _call(service._executors["rule_change"], params)
    (stored,) = [
        c[2]
        for c in run.log.calls
        if c[0] == "rule_engine_manager.store_strategy_rules"
    ]
    assert stored["rules"] is rules
    assert parses == [params, params]
