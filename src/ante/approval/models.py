"""Approval 데이터 모델."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ApprovalStatus(StrEnum):
    """결재 상태."""

    PENDING = "pending"
    APPROVED = "approved"
    EXECUTION_FAILED = "execution_failed"
    REJECTED = "rejected"
    ABANDONED = "abandoned"
    ON_HOLD = "on_hold"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


APPROVAL_STATUS_TRANSITIONS: dict[str, set[str]] = {
    ApprovalStatus.PENDING: {
        ApprovalStatus.APPROVED,
        ApprovalStatus.REJECTED,
        ApprovalStatus.ON_HOLD,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.EXPIRED,
    },
    ApprovalStatus.APPROVED: {ApprovalStatus.EXECUTION_FAILED},
    ApprovalStatus.EXECUTION_FAILED: {
        ApprovalStatus.APPROVED,
        ApprovalStatus.ABANDONED,
        ApprovalStatus.ON_HOLD,
        ApprovalStatus.CANCELLED,
    },
    ApprovalStatus.REJECTED: {ApprovalStatus.PENDING},
    ApprovalStatus.ABANDONED: set(),
    ApprovalStatus.ON_HOLD: {ApprovalStatus.PENDING, ApprovalStatus.CANCELLED},
    ApprovalStatus.EXPIRED: set(),
    ApprovalStatus.CANCELLED: set(),
}


class HistoryAction(StrEnum):
    """결재 이력(``history``)의 항목이 기록하는 액션."""

    CREATED = "created"
    APPROVED = "approved"
    """사용자의 승인과 전결의 자동 승인(``create``)이 함께 쓴다."""
    REJECTED = "rejected"
    REOPENED = "reopened"
    HELD = "held"
    RESUMED = "resumed"
    CANCELLED = "cancelled"
    CANCELLED_INVALID_TYPE = "cancelled_invalid_type"
    """유효하지 않은 유형의 요청을 관리자가 정리하며 취소했다."""
    REVIEW_ADDED = "review_added"
    EXPIRED = "expired"
    EXECUTED = "executed"
    EXECUTION_FAILED = "execution_failed"
    NO_EXECUTOR = "no_executor"
    """승인했으나 그 유형의 실행기가 등록되지 않아 실행하지 못했다."""


class ApprovalType(StrEnum):
    """결재 유형."""

    STRATEGY_ADOPT = "strategy_adopt"
    STRATEGY_RETIRE = "strategy_retire"
    BOT_CREATE = "bot_create"
    BOT_ASSIGN_STRATEGY = "bot_assign_strategy"
    BOT_CHANGE_STRATEGY = "bot_change_strategy"
    BOT_STOP = "bot_stop"
    BOT_RESUME = "bot_resume"
    BOT_DELETE = "bot_delete"
    BUDGET_CHANGE = "budget_change"
    RULE_CHANGE = "rule_change"


@dataclass
class ApprovalRequest:
    """결재 요청."""

    id: str
    type: str
    status: str
    requester: str
    title: str
    body: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    reference_id: str = ""
    expires_at: str = ""
    created_at: str = ""
    resolved_at: str = ""
    resolved_by: str = ""
    reject_reason: str = ""


@dataclass(frozen=True)
class ValidationResult:
    """사전 검증 결과.

    grade:
        - "fail": 논리적으로 실행 불가능 — 요청 생성 차단
        - "warn": 판단 여지 있음 — 경고를 reviews에 첨부
        - "pass": 검증 통과
    """

    grade: str
    detail: str
    reviewer: str


class ApprovalValidationError(Exception):
    """사전 검증 실패 — 요청 생성 차단.

    클래스 레벨 ``code`` 속성은 IPC 서버 envelope 이 안정 코드
    ``"APPROVAL_VALIDATION_ERROR"`` 로 surface 하도록 한다
    (CLI ``approval request`` 의 ``--params`` / ``--type`` / ``--expires-in``
    ingress validation 과 동일한 안정 코드). helper
    (``error_spec_for_exception``) 의 registry MRO lookup 도 동일 코드로
    resolve 한다.
    """

    code: str = "APPROVAL_VALIDATION_ERROR"

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)
