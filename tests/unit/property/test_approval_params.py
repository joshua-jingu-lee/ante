"""예산 변경 결재 매개변수의 속성 테스트 (#3547).

예산 변경의 매개변수의 변형(봇 ID, 금액, 현재 금액의 유무와 타입, 모르는 키)을 생성해
실제 ``ApprovalService``와 임시 DB와 가짜 의존성으로 세 불변식을 본다. 계좌는
문자열만 생성한다. 같은 꼴의 고정 칸은
``tests/fixtures/approval_params_baseline.json``에 있다.

- (가) 제출은 저장되거나 ``ApprovalValidationError``·``InvalidAccountIdError``로 끝난다.
- (나) 저장된 것(제출로, 또는 행을 직접 넣어)의 승인은 ``executed`` 또는
  ``execution_failed``로 끝나고, 실패면 할당이 그대로다.
- (다) 거부된 제출은 행을 남기지 않고 할당을 바꾸지 않는다.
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
    st.lists(_leaves, max_size=2),
    st.dictionaries(st.text(max_size=3), _leaves, max_size=2),
)
_accounts = st.sampled_from(["acc-a", "acc-b", "default", "", "a!b", "ab"]) | st.text(
    max_size=8
)


def _mostly(valid: st.SearchStrategy[Any], other: st.SearchStrategy[Any]) -> Any:
    return st.integers(min_value=0, max_value=3).flatmap(
        lambda pick: other if pick == 0 else valid
    )


_valid_amounts = st.integers(min_value=0, max_value=10**7) | st.floats(
    min_value=0, max_value=1e7
)


@st.composite
def _params(draw: st.DrawFn) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "account_id": draw(_mostly(st.just("acc-a"), st.just(_ABSENT) | _accounts)),
        "bot_id": draw(
            _mostly(st.sampled_from(["b-stopped", "b-new"]), st.just(_ABSENT) | _values)
        ),
        "amount": draw(_mostly(_valid_amounts, st.just(_ABSENT) | _values)),
        "current": draw(_mostly(st.just(_ABSENT) | _valid_amounts, _values)),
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
