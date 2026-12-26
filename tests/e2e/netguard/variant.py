"""버리는 브랜치에만 있다: 새 시나리오가 실패하는 것을 보는 변형 (#3826).

V1부터 V4는 제품의 메서드를 감싼다. V5는 ``sitecustomize.py``가 시계의 끼움을 싣지
않고, V6은 ``harness.py``가 데몬의 환경에만 싣는다(둘은 그 파일에 있다).
"""

from __future__ import annotations

import os
import sys
from datetime import date, timedelta, timezone
from typing import Any

VARIANT_ENV = "ANTE_E2E_VARIANT"
MARKER_ENV = "ANTE_E2E_VARIANT_MARKER"
DAY = timedelta(days=1)


def _v1() -> None:
    from ante.trade.daily_report import DailyReportScheduler

    original = DailyReportScheduler.run_once

    async def run_once(self: Any, target_date: date | None = None) -> bool:
        assert target_date is not None
        return await original(self, target_date=target_date + DAY)

    DailyReportScheduler.run_once = run_once  # type: ignore[method-assign]


def _v2() -> None:
    from ante.treasury.treasury import Treasury

    original = Treasury.get_prev_day_snapshot

    async def get_prev(self: Any, before_date: str) -> Any:
        return await original(self, (date.fromisoformat(before_date) + DAY).isoformat())

    Treasury.get_prev_day_snapshot = get_prev  # type: ignore[method-assign]


def _v3() -> None:
    from ante.trade.daily_report import DailyReportScheduler

    async def start(self: Any) -> None: ...

    DailyReportScheduler.start = start  # type: ignore[method-assign]


def _v4() -> None:
    from ante.core import clock
    from ante.rule.engine import RuleEngine

    original = RuleEngine._query_daily_realized_pnl
    kst = timezone(timedelta(hours=9))

    async def query(self: Any, today: date | None = None) -> float | None:
        return await original(self, (today or clock.now(kst).date()) - DAY)

    RuleEngine._query_daily_realized_pnl = query  # type: ignore[method-assign]


PRODUCT = {"v1": _v1, "v2": _v2, "v3": _v3, "v4": _v4}
ELSEWHERE = ("v5", "v6")


def install(name: str) -> None:
    """데몬에만 싣는다. 감싼 뒤에만 표지에 pid를 남긴다. CLI는 느려지지 않는다."""
    if name in ELSEWHERE or "ante.main" not in sys.orig_argv:
        return
    PRODUCT[name]()
    with open(os.environ[MARKER_ENV], "a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\n")


if os.environ.get(VARIANT_ENV):
    install(os.environ[VARIANT_ENV])
