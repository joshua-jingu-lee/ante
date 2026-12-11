"""예산 변경과 봇 유형과 규칙 변경의 결재 매개변수의 속성 테스트 (#3547, #3575, #3579).

예산 변경의 매개변수의 변형(계좌, 봇 ID, 금액, 현재 금액의 유무와 타입, 모르는 키)을
생성해 실제 ``ApprovalService``와 임시 DB와 가짜 의존성으로 세 불변식을 본다. 같은 꼴의
고정 칸은 고정 자료와 ``tests/unit/test_approval_params_table.py``에 있다.

- (가) 제출은 저장되거나 ``ApprovalValidationError``·``InvalidAccountIdError``로 끝난다.
- (나) 저장된 것(제출로, 또는 행을 직접 넣어)의 승인은 ``executed`` 또는
  ``execution_failed``로 끝나고, 실패면 할당이 그대로다.
- (다) 거부된 제출은 행을 남기지 않고 할당을 바꾸지 않는다.

봇 유형 다섯(정지, 재개, 삭제, 전략의 배정과 교체)은 봇 ID와 전략 ID의 변형으로 같은
세 불변식을 보되, 할당 대신 봇 관리자의 변경 호출이 없음을 본다. 규칙 변경은 계좌와
봇 ID와 규칙의 변형으로 같은 세 불변식을 보되, 규칙 엔진의 저장 호출이 없음을 본다.
전략의 채택과 폐기는 전략 ID와 리포트 ID의 변형으로 (가)와 (다)를 보고, 제출로 저장된
것의 승인이 실패하면 레지스트리와 저장소의 변경 호출이 없음을 본다. 행을 직접 넣은
것은 ``executed`` 또는 ``execution_failed``로 끝나는 것만 본다(폐기의 실행기의 호출
순서로 인한 반쯤 적용은 이 테스트의 범위 밖이다).
"""

from __future__ import annotations

import asyncio
import math
import tempfile
from pathlib import Path
from typing import Any

from hypothesis import event, given
from hypothesis import strategies as st

from ante.account.errors import InvalidAccountIdError
from ante.approval.models import ApprovalStatus, ApprovalValidationError
from tests.unit import approval_params_changes as changes
from tests.unit import approval_params_matrix as matrix

_ABSENT = object()
_REJECTIONS = (ApprovalValidationError, InvalidAccountIdError)

_leaves = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**20), max_value=10**20)
    | st.just(10**400)
    | st.floats()
    | st.text(max_size=6)
    | st.sampled_from(["b-stopped", "b-running", "b-new", "", "500"])
)
_values = st.one_of(
    _leaves,
    _leaves.map(lambda v: [v]),
    _leaves.map(lambda v: {"k": v}),
)
_accounts = (
    st.sampled_from(["acc-a", "acc-b", "default", "", "a!b", "ab"])
    | st.text(max_size=8)
    | _values
)


def _mostly(
    draw: st.DrawFn, valid: st.SearchStrategy[Any], other: st.SearchStrategy[Any]
) -> Any:
    return draw(other if draw(st.integers(min_value=0, max_value=3)) == 0 else valid)


_valid_amounts = st.integers(min_value=0, max_value=10**7) | st.floats(
    min_value=0, max_value=1e7
)


@st.composite
def _params(draw: st.DrawFn) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "account_id": _mostly(draw, st.just("acc-a"), st.just(_ABSENT) | _accounts),
        "bot_id": _mostly(
            draw, st.sampled_from(["b-stopped", "b-new"]), st.just(_ABSENT) | _values
        ),
        "amount": _mostly(draw, _valid_amounts, st.just(_ABSENT) | _values),
        "current": _mostly(draw, st.just(_ABSENT) | _valid_amounts, _values),
        "reason": draw(st.just(_ABSENT) | _values),
    }
    return {k: v for k, v in fields.items() if v is not _ABSENT}


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a):
        return math.isnan(b)
    return type(a) is type(b) and a == b


def _unchanged(before: dict[str, Any], after: dict[str, Any]) -> bool:
    return before.keys() == after.keys() and all(
        _same(before[k], after[k]) for k in before
    )


async def _finish(run: matrix._Run, request_id: str, before: dict[str, Any]) -> str:
    service = run.s.approval_service
    stored = await service.get(request_id)
    assert stored is not None
    if stored.status == ApprovalStatus.PENDING:
        await service.approve(request_id, "user-fake")
        stored = await service.get(request_id)
        assert stored is not None
    actions = [h["action"] for h in stored.history]
    if stored.status == ApprovalStatus.APPROVED:
        assert actions[-1] == "executed"
        return "executed"
    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert actions[-1] == "execution_failed"
    assert _unchanged(before, run.treasury.allocations)
    return "execution_failed"


async def _submit_then_approve(params: dict[str, Any], auto: bool) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=auto)
        try:
            service = run.s.approval_service
            before = dict(run.treasury.allocations)
            try:
                request = await service.create(
                    "budget_change", matrix.REQUESTER, "가짜 제목", params=params
                )
            except _REJECTIONS:
                assert await service.count() == 0
                assert _unchanged(before, run.treasury.allocations)
                return "rejected"
            return await _finish(run, request.id, before)
        finally:
            await matrix._close(run)


async def _approve_stored(params: dict[str, Any]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=False)
        try:
            before = dict(run.treasury.allocations)
            cell = matrix.Cell("stored", "budget_change", params, "approve", False)
            await matrix._store(run, cell, ApprovalStatus.PENDING, params)
            return await _finish(run, matrix.FIXED_ID, before)
        finally:
            await matrix._close(run)


@given(params=_params(), auto=st.booleans())
def test_submit_is_stored_or_rejected_and_never_half_applied(
    params: dict[str, Any], auto: bool
) -> None:
    event(asyncio.run(_submit_then_approve(params, auto)))


@given(params=_params())
def test_stored_request_is_executed_or_fails_without_half_applying(
    params: dict[str, Any],
) -> None:
    event(asyncio.run(_approve_stored(params)))


_BOT_TYPES = tuple(changes.BOT_KEYS)
_BOT_MUTATIONS = frozenset(
    {
        "bot_manager.stop_bot",
        "bot_manager.resume_bot",
        "bot_manager.delete_bot",
        "bot_manager.assign_strategy",
        "bot_manager.change_strategy",
    }
)
_bot_names = st.sampled_from(["b-stopped", "b-running", "b-error", "b-missing"])
_strategy_names = st.sampled_from(["s-adopted", "s-registered", "s-missing"])


@st.composite
def _bot_params(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    approval_type = draw(st.sampled_from(_BOT_TYPES))
    fields: dict[str, Any] = {
        "bot_id": _mostly(draw, _bot_names, st.just(_ABSENT) | _values),
        "reason": draw(st.just(_ABSENT) | _values),
    }
    if "strategy_id" in changes.BOT_KEYS[approval_type]:
        fields["strategy_id"] = _mostly(
            draw, _strategy_names, st.just(_ABSENT) | _values
        )
    return approval_type, {k: v for k, v in fields.items() if v is not _ABSENT}


def _bot_mutations(run: matrix._Run) -> list[Any]:
    return [c for c in run.log.calls if c[0] in _BOT_MUTATIONS]


async def _bot_finish(run: matrix._Run, request_id: str) -> str:
    service = run.s.approval_service
    stored = await service.get(request_id)
    assert stored is not None
    if stored.status == ApprovalStatus.PENDING:
        await service.approve(request_id, "user-fake")
        stored = await service.get(request_id)
        assert stored is not None
    actions = [h["action"] for h in stored.history]
    if stored.status == ApprovalStatus.APPROVED:
        assert actions[-1] == "executed"
        return "executed"
    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert actions[-1] == "execution_failed"
    assert _bot_mutations(run) == []
    return "execution_failed"


async def _bot_submit_then_approve(
    approval_type: str, params: dict[str, Any], auto: bool
) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=auto)
        try:
            service = run.s.approval_service
            try:
                request = await service.create(
                    approval_type, matrix.REQUESTER, "가짜 제목", params=params
                )
            except ApprovalValidationError:
                assert await service.count() == 0
                assert _bot_mutations(run) == []
                return "rejected"
            return await _bot_finish(run, request.id)
        finally:
            await matrix._close(run)


async def _bot_approve_stored(approval_type: str, params: dict[str, Any]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=False)
        try:
            cell = matrix.Cell("stored", approval_type, params, "approve", False)
            await matrix._store(run, cell, ApprovalStatus.PENDING, params)
            return await _bot_finish(run, matrix.FIXED_ID)
        finally:
            await matrix._close(run)


@given(drawn=_bot_params(), auto=st.booleans())
def test_bot_submit_is_stored_or_rejected_and_never_half_applied(
    drawn: tuple[str, dict[str, Any]], auto: bool
) -> None:
    approval_type, params = drawn
    event(asyncio.run(_bot_submit_then_approve(approval_type, params, auto)))


@given(drawn=_bot_params())
def test_bot_stored_request_is_executed_or_fails_without_half_applying(
    drawn: tuple[str, dict[str, Any]],
) -> None:
    approval_type, params = drawn
    event(asyncio.run(_bot_approve_stored(approval_type, params)))


_RULE_STORE = "rule_engine_manager.store_strategy_rules"


@st.composite
def _rule_params(draw: st.DrawFn) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "account_id": _mostly(draw, st.just("acc-a"), st.just(_ABSENT) | _accounts),
        "bot_id": _mostly(draw, _bot_names, st.just(_ABSENT) | _values),
        "rules": _mostly(
            draw, st.just([{"type": "fake"}]) | st.just([]), st.just(_ABSENT) | _values
        ),
        "reason": draw(st.just(_ABSENT) | _values),
    }
    return {k: v for k, v in fields.items() if v is not _ABSENT}


def _rule_stores(run: matrix._Run) -> list[Any]:
    return [c for c in run.log.calls if c[0] == _RULE_STORE]


async def _rule_finish(run: matrix._Run, request_id: str) -> str:
    service = run.s.approval_service
    stored = await service.get(request_id)
    assert stored is not None
    if stored.status == ApprovalStatus.PENDING:
        await service.approve(request_id, "user-fake")
        stored = await service.get(request_id)
        assert stored is not None
    actions = [h["action"] for h in stored.history]
    if stored.status == ApprovalStatus.APPROVED:
        assert actions[-1] == "executed"
        return "executed"
    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert actions[-1] == "execution_failed"
    assert _rule_stores(run) == []
    return "execution_failed"


async def _rule_submit_then_approve(params: dict[str, Any], auto: bool) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=auto)
        try:
            service = run.s.approval_service
            try:
                request = await service.create(
                    "rule_change", matrix.REQUESTER, "가짜 제목", params=params
                )
            except _REJECTIONS:
                assert await service.count() == 0
                assert _rule_stores(run) == []
                return "rejected"
            return await _rule_finish(run, request.id)
        finally:
            await matrix._close(run)


async def _rule_approve_stored(params: dict[str, Any]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=False)
        try:
            cell = matrix.Cell("stored", "rule_change", params, "approve", False)
            await matrix._store(run, cell, ApprovalStatus.PENDING, params)
            return await _rule_finish(run, matrix.FIXED_ID)
        finally:
            await matrix._close(run)


@given(params=_rule_params(), auto=st.booleans())
def test_rule_submit_is_stored_or_rejected_and_never_half_applied(
    params: dict[str, Any], auto: bool
) -> None:
    event(asyncio.run(_rule_submit_then_approve(params, auto)))


@given(params=_rule_params())
def test_rule_stored_request_is_executed_or_fails_without_half_applying(
    params: dict[str, Any],
) -> None:
    event(asyncio.run(_rule_approve_stored(params)))


_STRATEGY_MUTATIONS = frozenset(
    {
        "strategy_registry.adopt_via_approval",
        "strategy_registry.update_status",
        "report_store.update_status",
    }
)
_report_names = st.sampled_from(["r-1", "r-other-name", "r-missing"])
_adopt_names = st.sampled_from(["s-registered", "s-adopted", "s-missing"])
_retire_names = st.sampled_from(["s-adopted", "s-archived", "s-missing"])


@st.composite
def _strategy_params(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    approval_type = draw(st.sampled_from(changes.STRATEGY_TYPES))
    names = _adopt_names if approval_type == "strategy_adopt" else _retire_names
    fields: dict[str, Any] = {
        "strategy_id": _mostly(draw, names, st.just(_ABSENT) | _values),
        "report_id": _mostly(draw, _report_names, st.just(_ABSENT) | _values),
        "reason": draw(st.just(_ABSENT) | _values),
    }
    return approval_type, {k: v for k, v in fields.items() if v is not _ABSENT}


def _strategy_mutations(run: matrix._Run) -> list[Any]:
    return [c for c in run.log.calls if c[0] in _STRATEGY_MUTATIONS]


async def _strategy_finish(run: matrix._Run, request_id: str) -> str:
    service = run.s.approval_service
    stored = await service.get(request_id)
    assert stored is not None
    if stored.status == ApprovalStatus.PENDING:
        await service.approve(request_id, "user-fake")
        stored = await service.get(request_id)
        assert stored is not None
    actions = [h["action"] for h in stored.history]
    if stored.status == ApprovalStatus.APPROVED:
        assert actions[-1] == "executed"
        return "executed"
    assert stored.status == ApprovalStatus.EXECUTION_FAILED
    assert actions[-1] == "execution_failed"
    return "execution_failed"


async def _strategy_submit_then_approve(
    approval_type: str, params: dict[str, Any], auto: bool
) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=auto)
        try:
            service = run.s.approval_service
            try:
                request = await service.create(
                    approval_type, matrix.REQUESTER, "가짜 제목", params=params
                )
            except ApprovalValidationError:
                assert await service.count() == 0
                assert _strategy_mutations(run) == []
                return "rejected"
            outcome = await _strategy_finish(run, request.id)
            if outcome == "execution_failed":
                assert _strategy_mutations(run) == []
            return outcome
        finally:
            await matrix._close(run)


async def _strategy_approve_stored(approval_type: str, params: dict[str, Any]) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        run = await matrix._build(Path(tmp), auto=False)
        try:
            cell = matrix.Cell("stored", approval_type, params, "approve", False)
            await matrix._store(run, cell, ApprovalStatus.PENDING, params)
            return await _strategy_finish(run, matrix.FIXED_ID)
        finally:
            await matrix._close(run)


@given(drawn=_strategy_params(), auto=st.booleans())
def test_strategy_submit_is_stored_or_rejected_and_never_half_applied(
    drawn: tuple[str, dict[str, Any]], auto: bool
) -> None:
    approval_type, params = drawn
    event(asyncio.run(_strategy_submit_then_approve(approval_type, params, auto)))


@given(drawn=_strategy_params())
def test_strategy_stored_request_is_executed_or_fails(
    drawn: tuple[str, dict[str, Any]],
) -> None:
    approval_type, params = drawn
    event(asyncio.run(_strategy_approve_stored(approval_type, params)))
