"""예외가 없을 때의 규칙의 판정의 결과를 글자로 잠근다 (#3901).

새 주문과 정정, 매수와 매도, 룰의 네 결과, 그리고 판정의 앞을 막거나 값으로 채우는
자리의 곱이다. 칸마다 나간 이벤트의 차례와 내용(ID와 시각은 빼고), 전략에 간 통보,
증권사에 간 요청의 수를 ``fixtures/rule_verdict_table.json`` 의 글과 견준다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ante.account.models import AccountStatus
from ante.rule.base import RuleResult
from tests.unit._rule_verdict_rig import (
    BUDGET,
    MODIFY,
    NEW,
    POSITIONS,
    REALIZED,
    SNAPSHOT,
    SUMMARY,
    Bench,
    bench,
)

TABLE = Path(__file__).resolve().parents[1] / "fixtures" / "rule_verdict_table.json"
RESULTS = (RuleResult.PASS, RuleResult.WARN, RuleResult.REJECT, RuleResult.BLOCK)
FILLS = (SUMMARY, BUDGET, SNAPSHOT, POSITIONS, REALIZED)
SITUATIONS = (
    "plain",
    "suspended",
    "status_unreadable",
    "rules_unavailable",
    "bad_price",
    *FILLS,
    "account_fields",
)


async def _cell(made: Bench, lane: str, side: str, situation: str, result: str) -> str:
    made.reset()
    made.rule(RuleResult(result))
    price: dict[str, float] = {}
    if situation == "suspended":
        made.desk.account.status = AccountStatus.SUSPENDED
    elif situation == "status_unreadable":
        made.accounts.fail_from = 1
    elif situation == "rules_unavailable":
        made.engine.mark_rules_unavailable("read_error")
    elif situation == "bad_price":
        price = {"price": -1.0}
    elif situation == "account_fields":
        made.accounts.fail_from = 2
    elif situation != "plain":
        made.inputs.fail = {situation}
    event = made.request(side, **price) if lane == NEW else made.modify(**price)
    seen = await made.publish(event)
    seen.assert_addressed()
    return "\n".join(seen.trace())


async def table(made: Bench, lane: str, side: str) -> dict[str, str]:
    """그 길과 방향의 칸 전부의 글."""
    if lane == MODIFY:
        await made.rest(side)
    return {
        f"{lane}/{side}/{situation}/{result.value}": await _cell(
            made, lane, side, situation, result.value
        )
        for situation in SITUATIONS
        for result in RESULTS
    }


def _written() -> dict[str, str]:
    rows = json.loads(TABLE.read_text(encoding="utf-8"))
    return {cell: "\n".join(row["trace"]) for row in rows for cell in row["cells"]}


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("lane", [NEW, MODIFY])
async def test_the_verdicts_are_the_written_ones(
    tmp_path: Path, lane: str, side: str
) -> None:
    """판정의 결과가 적어 둔 글과 같다."""
    written = {
        cell: trace
        for cell, trace in _written().items()
        if cell.startswith(f"{lane}/{side}/")
    }
    assert len(written) == len(SITUATIONS) * len(RESULTS)
    async with bench(tmp_path / "ledger.db") as made:
        assert await table(made, lane, side) == written
