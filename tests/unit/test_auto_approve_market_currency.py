"""전결의 한도가 보는 통화는 계좌의 시장의 통화다 (#3920).

스펙: ``docs/specs/approval/02-design-decisions.md`` 의 「전결 (자동 승인)」. 앞의
판정은 #3924처럼 저장된 통화를 그대로 받은 자금의 것이고, 뒤의 판정은 관리자가 만든
자금의 것이다. 둘 다 기동이 조립한 평가기가 낸다.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from ante.core.database import Database
from ante.eventbus import EventBus
from ante.treasury.manager import TreasuryManager
from ante.treasury.treasury import Treasury
from tests.unit._account_day import ACCT, BOT
from tests.unit._account_day_totals import opened
from tests.unit._money_desk import wallet
from tests.unit.test_auto_approve_currency import LIMIT, wired_evaluator

APPROVED, ASKED = "전결", "결재"
OLD_TYPE = "old-broker"
VERDICTS = {
    ("kis-domestic", "KRW"): (APPROVED, APPROVED),
    ("kis-domestic", "USD"): (ASKED, APPROVED),
    ("kis-domestic", ""): (ASKED, APPROVED),
    ("kis-domestic", "krw"): (ASKED, APPROVED),
    ("mock", "KRW"): (APPROVED, APPROVED),
    ("mock", "USD"): (ASKED, ASKED),
    ("test", "KRW"): (APPROVED, APPROVED),
    ("test", "USD"): (ASKED, ASKED),
    (OLD_TYPE, "KRW"): (APPROVED, APPROVED),
    (OLD_TYPE, "USD"): (ASKED, ASKED),
}
"(증권사 타입, 저장된 통화)마다 한도 안의 예산 변경의 (앞, 뒤)의 판정."


async def _treasuries(
    db: Database, broker_type: str, currency: str
) -> tuple[Treasury, Treasury]:
    given = wallet(broker_type, currency)
    stored = Treasury(db, EventBus(), account_id=ACCT, currency=given.currency)
    await stored.initialize()
    return stored, await TreasuryManager(db, EventBus()).create_treasury(given)


async def _verdicts(
    tmp_path: Path, broker_type: str, currency: str, amount: float
) -> tuple[str, str]:
    where = tmp_path / str(len(list(tmp_path.iterdir())))
    where.mkdir()
    out = []
    async with opened(where / "money.db") as db:
        for name, treasury in zip(
            ("before", "after"),
            await _treasuries(db, broker_type, currency),
            strict=True,
        ):
            (where / name).mkdir()
            evaluator = await wired_evaluator(
                where / name,
                SimpleNamespace(get=lambda _, found=treasury: found),
                True,
                LIMIT,
            )
            approved = await evaluator.should_auto_approve(
                "budget_change",
                {"account_id": ACCT, "bot_id": BOT, "amount": amount},
            )
            out.append(APPROVED if approved else ASKED)
    return out[0], out[1]


async def test_only_the_mismatched_domestic_accounts_change_their_verdict(
    tmp_path: Path,
) -> None:
    found = {cell: await _verdicts(tmp_path, *cell, LIMIT) for cell in VERDICTS}
    assert found == VERDICTS
    changed = {cell for cell, (before, after) in found.items() if before != after}
    assert changed == {("kis-domestic", stored) for stored in ("USD", "", "krw")}


async def test_the_limit_still_holds_for_every_account(tmp_path: Path) -> None:
    """한도를 넘는 변경은 어느 계좌에서도 앞뒤가 모두 결재다."""
    for cell in VERDICTS:
        assert await _verdicts(tmp_path, *cell, LIMIT + 1) == (ASKED, ASKED), cell
