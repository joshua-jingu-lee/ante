"""전결의 한도는 원화의 금액이다 — 원화가 아닌 계좌의 예산 변경은 결재로 간다 (#3924).

판정의 표는 기동이 주입하는 할당의 읽기와 평가기를 그대로 쓰고 자금만 가짜로 둔다.
고치기 전의 판정은 ``old_verdict`` 에 손으로 적는다 — 제품의 함수를 부르지 않는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from ante.approval.auto_approve import AutoApproveEvaluator
from ante.core.database import Database
from ante.eventbus.bus import EventBus

LIMIT = 5_000_000
ACCOUNT = "acc-table"
BOT = "bot-table"
FRESH = "bot-fresh"
BASE = 10_000_000

SETTINGS: dict[str, tuple[bool, int]] = {
    "off": (False, LIMIT),
    "zero": (True, 0),
    "on": (True, LIMIT),
}
ALLOCATIONS: tuple[float | None, ...] = (None, 0.0, float(BASE))
DELTAS = (0, 1, LIMIT, LIMIT + 1, -1, -LIMIT, -(LIMIT + 1))


class Cell(NamedTuple):
    """판정의 표의 한 칸. ``allocated`` 가 ``None`` 이면 그 계좌의 자금이 없다."""

    setting: str
    currency: Any
    allocated: float | None
    delta: int

    @property
    def amount(self) -> float:
        return (BASE if self.allocated is None else self.allocated) + self.delta


def cells(*currencies: Any) -> list[Cell]:
    return [
        Cell(*parts)
        for parts in itertools.product(SETTINGS, currencies, ALLOCATIONS, DELTAS)
    ]


def old_verdict(
    enabled: bool, limit: float, allocated: float | None, amount: float
) -> bool:
    """고치기 전의 판정의 사본. 음수의 금액은 요청의 형식에서 거부된다."""
    if amount < 0:
        return False
    return (
        enabled
        and limit > 0
        and allocated is not None
        and abs(amount - allocated) <= limit
    )


class FakeTreasuries:
    """한 계좌의 할당과 통화만 답하는 자금 관리자의 가짜."""

    def __init__(self) -> None:
        self.currency: Any = "KRW"
        self.allocated: float | None = None

    def get(self, account_id: str) -> Any:
        if account_id != ACCOUNT or self.allocated is None:
            raise KeyError(account_id)
        budgets = {BOT: SimpleNamespace(allocated=self.allocated)}
        return SimpleNamespace(currency=self.currency, get_budget=budgets.get)


async def stop_expire(services: Any) -> None:
    task = services.approval_expire_task
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def wired_evaluator(
    tmp: Path, treasuries: Any, enabled: bool, limit: float, **services: Any
) -> AutoApproveEvaluator:
    """기동의 조립(``_init_approval``)이 주입한 평가기. DB와 만료의 태스크는 닫는다."""
    from ante.main import Services, _init_approval

    db = Database(str(tmp / f"wired-{enabled}-{limit}.db"))
    await db.connect()
    s = Services(
        config={
            "approval.auto_approve": {
                "enabled": enabled,
                "rules": {"budget_change_max": limit},
            }
        },
        db=db,
        eventbus=EventBus(),
        treasury_manager=treasuries,
        **services,
    )
    try:
        await _init_approval(s)
        assert s.approval_service is not None
        return s.approval_service._auto_approve
    finally:
        await stop_expire(s)
        await db.close()


async def judge(
    evaluator: AutoApproveEvaluator, treasuries: FakeTreasuries, cell: Cell
) -> bool:
    treasuries.currency = cell.currency
    treasuries.allocated = cell.allocated
    return await evaluator.should_auto_approve(
        "budget_change",
        {"account_id": ACCOUNT, "bot_id": BOT, "amount": cell.amount},
    )


class Table(NamedTuple):
    treasuries: FakeTreasuries
    evaluators: dict[str, AutoApproveEvaluator]

    async def verdicts(self, *currencies: Any) -> dict[Cell, tuple[bool, bool]]:
        """칸마다 (고치기 전의 판정의 사본, 지금의 판정)."""
        return {
            cell: (
                old_verdict(*SETTINGS[cell.setting], cell.allocated, cell.amount),
                await judge(self.evaluators[cell.setting], self.treasuries, cell),
            )
            for cell in cells(*currencies)
        }


@pytest.fixture
async def table(tmp_path: Path) -> AsyncIterator[Table]:
    treasuries = FakeTreasuries()
    yield Table(
        treasuries,
        {
            name: await wired_evaluator(tmp_path, treasuries, enabled, limit)
            for name, (enabled, limit) in SETTINGS.items()
        },
    )


async def test_krw_verdicts_equal_the_old_ones(table: Table) -> None:
    """원화의 계좌의 판정은 고치기 전과 칸마다 같다."""
    verdicts = await table.verdicts("KRW")
    assert len(verdicts) == 63
    assert {c: v for c, v in verdicts.items() if v[0] is not v[1]} == {}
    assert sum(old for old, _ in verdicts.values()) == 8
