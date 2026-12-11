"""Report Store 데이터 모델."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, cast


class ReportStatus(StrEnum):
    """리포트 상태."""

    DRAFT = "draft"
    SUBMITTED = "submitted"
    REVIEWED = "reviewed"
    ADOPTED = "adopted"
    REJECTED = "rejected"
    ARCHIVED = "archived"


REPORT_STATUS_TRANSITIONS: dict[ReportStatus, set[ReportStatus]] = {
    ReportStatus.DRAFT: {
        ReportStatus.DRAFT,
        ReportStatus.SUBMITTED,
        ReportStatus.REVIEWED,
        ReportStatus.ADOPTED,
        ReportStatus.REJECTED,
        ReportStatus.ARCHIVED,
    },
    ReportStatus.SUBMITTED: {
        ReportStatus.DRAFT,
        ReportStatus.SUBMITTED,
        ReportStatus.REVIEWED,
        ReportStatus.ADOPTED,
        ReportStatus.REJECTED,
        ReportStatus.ARCHIVED,
    },
    ReportStatus.REVIEWED: {
        ReportStatus.DRAFT,
        ReportStatus.SUBMITTED,
        ReportStatus.REVIEWED,
        ReportStatus.ADOPTED,
        ReportStatus.REJECTED,
        ReportStatus.ARCHIVED,
    },
    ReportStatus.ADOPTED: {
        ReportStatus.DRAFT,
        ReportStatus.SUBMITTED,
        ReportStatus.REVIEWED,
        ReportStatus.ADOPTED,
        ReportStatus.REJECTED,
        ReportStatus.ARCHIVED,
    },
    ReportStatus.REJECTED: {
        ReportStatus.DRAFT,
        ReportStatus.SUBMITTED,
        ReportStatus.REVIEWED,
        ReportStatus.ADOPTED,
        ReportStatus.REJECTED,
        ReportStatus.ARCHIVED,
    },
    ReportStatus.ARCHIVED: {
        ReportStatus.DRAFT,
        ReportStatus.SUBMITTED,
        ReportStatus.REVIEWED,
        ReportStatus.ADOPTED,
        ReportStatus.REJECTED,
        ReportStatus.ARCHIVED,
    },
}


def validate_strategy_report_metrics(
    total_trades: int,
    win_rate: float | None,
    total_return_pct: float | None,
    sharpe_ratio: float | None,
    max_drawdown_pct: float | None,
) -> None:
    """``StrategyReport`` metric invariant 명시 검증.

    저장 경로 (CLI submit 등 새 값을 DB에 쓰는 경계)에서만 호출한다.
    DB read path (``ReportStore._row_to_report``)는 **legacy invalid row**를 허용하기
    위해 호출하지 않는다 — 그렇지 않으면 저장된 invalid row가 존재할 때
    list/detail 조회가 ``ValueError``로 fail해 사용자가 정리할 수 없다.

    Raises:
        ValueError: invariant 위반 시.
    """
    if total_trades < 0:
        raise ValueError(f"total_trades must be >= 0 (got {total_trades})")
    if win_rate is not None and not (0.0 <= win_rate <= 100.0):
        raise ValueError(f"win_rate must be in [0.0, 100.0] (got {win_rate})")
    for name, v in (
        ("total_return_pct", total_return_pct),
        ("sharpe_ratio", sharpe_ratio),
        ("max_drawdown_pct", max_drawdown_pct),
        ("win_rate", win_rate),
    ):
        if v is not None and not math.isfinite(v):
            raise ValueError(f"{name} must be finite (got {v!r})")


@dataclass
class StrategyReport:
    """전략 검증 리포트.

    note:
        metric invariant 검증은 ``validate_strategy_report_metrics`` 함수로 분리되어
        있다. dataclass ``__post_init__`` 검증을 두지 않는 이유는
        ``ReportStore._row_to_report``의 DB read path가 legacy invalid row를 재구성할
        때 raise되면 사용자가 list/detail 조회로 잘못된 row를 확인하거나 정리할 길이
        없어지기 때문이다. 저장 경계 (CLI/Web submit)에서 명시 검증을 수행한다.
    """

    report_id: str
    strategy_name: str
    strategy_version: str
    strategy_path: str
    status: ReportStatus
    submitted_at: datetime
    submitted_by: str = "agent"

    backtest_period: str = ""
    """사람이 읽는 기간(예: "2024-01 ~ 2026-03"). 형식은 검사하지 않는다."""
    backtest_run_id: str = ""
    """참조한 백테스트의 run_id. 빈 문자열은 참조 없음. CLI `--run` 또는 제출 payload의
    `backtest_run_id`로 지정하고(비어 있지 않은 `--run`이 이긴다), 비어 있지 않으면
    백테스트의 실행 기록에서 존재를 검증한 뒤 저장한다."""
    total_return_pct: float = 0.0
    """백분율."""
    total_trades: int = 0
    sharpe_ratio: float | None = None
    max_drawdown_pct: float | None = None
    """백분율."""
    win_rate: float | None = None
    """백분율 0.0~100.0. 제출과 저장이 범위 밖의 값을 거부한다."""

    summary: str = ""
    rationale: str = ""
    risks: str = ""
    recommendations: str = ""

    detail_json: str = "{}"
    """JSON 문자열. 키의 구조는 리포트 저장소 스펙의 「detail_json 내부 구조」."""

    user_notes: str = ""
    reviewed_at: datetime | None = None
    """검토 시각. UTC로 저장한다. 이 규칙 이전의 옛 값은 시간대 없이 저장돼 있어
    KST로 읽는데, 기록한 호스트의 로컬 시각이라 호스트가 KST가 아니던 설치에서는
    실제 시각과 다르다(이 값은 출력되지 않는다)."""

    def get_equity_curve(self) -> list[dict[str, Any]]:
        """detail_json에서 자산 곡선 데이터를 추출.

        Returns:
            ``[{"date": "2025-01-01", "value": 10000000}, ...]`` 형식 리스트.
            equity_curve가 없으면 빈 리스트.
        """
        import json

        try:
            data = json.loads(self.detail_json)
        except (json.JSONDecodeError, TypeError):
            return []
        return cast("list[dict[str, Any]]", data.get("equity_curve", []))
