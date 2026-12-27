"""정정은 규칙의 승인이 있어야 증권사로 나간다 (#3911).

- 규칙이 승인한 정정의 결과는 ``fixtures/rule_verdict_table.json`` 의 글과 같다. 그
  표(``test_rule_verdict_unchanged``)가 보지 않는 승인의 길을 여기서 본다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from ante.account.models import TradingMode
from ante.rule.base import RuleResult
from tests.unit._rule_verdict_rig import ACCOUNT, STRATEGY, Bench, ScriptedRule, bench
from tests.unit.test_rule_verdict_unchanged import _written

SIDES = ("buy", "sell")


@pytest.fixture
async def made(tmp_path: Path) -> AsyncIterator[Bench]:
    async with bench(tmp_path / "ledger.db") as opened:
        yield opened


# ── 승인된 정정 ──


def _strategy_rule(made: Bench, result: RuleResult) -> None:
    made.engine.add_strategy_rule(STRATEGY, ScriptedRule(result))


def _no_rules(made: Bench) -> None:
    assert (made.engine._account_rules, made.engine._strategy_rules) == ([], {})


def _strategy_passes(made: Bench) -> None:
    _strategy_rule(made, RuleResult.PASS)


def _strategy_warns(made: Bench) -> None:
    made.rule(RuleResult.PASS)
    _strategy_rule(made, RuleResult.WARN)


def _account_warns(made: Bench) -> None:
    made.rule(RuleResult.WARN)
    _strategy_rule(made, RuleResult.PASS)


def _virtual_account(made: Bench) -> None:
    made.rule(RuleResult.PASS)
    made.desk.account.trading_mode = TradingMode.VIRTUAL


APPROVED: dict[str, Callable[[Bench], None]] = {
    "no_rules": _no_rules,
    "strategy_passes": _strategy_passes,
    "strategy_warns": _strategy_warns,
    "account_warns": _account_warns,
    "virtual_account": _virtual_account,
}


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("case", APPROVED)
async def test_an_approved_modify_ends_as_written(
    made: Bench, case: str, side: str
) -> None:
    """규칙이 승인한 정정은 요청 하나로 끝나고, 이벤트와 통보가 적어 둔 글과 같다."""
    await made.rest(side)
    made.reset()
    APPROVED[case](made)
    account = await made.accounts.get(ACCOUNT)
    assert (account.trading_mode is TradingMode.VIRTUAL) is (case == "virtual_account")
    for _ in range(2):
        seen = await made.publish(made.modify())
        seen.assert_addressed()
        assert seen.outcome == (0, 1, [])
        assert "\n".join(seen.trace()) == _written()[f"modify/{side}/plain/pass"]
