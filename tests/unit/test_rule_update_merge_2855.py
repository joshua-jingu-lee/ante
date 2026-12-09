"""#2855 ``rule update``의 params는 저장된 같은 type의 첫 항목 위에 병합한다.

요청에 없는 key와 저장된 ``id``는 남고, 병합한 결과를 다시 검증한다. 깨진 첫 항목은
현행대로 요청의 값으로 다시 쓴다(알려진 한계 — 유효한 값과 ``id``도 사라진다).
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from ante.cli.main import cli
from ante.config.dynamic import StoredValue
from ante.core.database import Database
from ante.rule.base import Rule, RuleAction, RuleContext, RuleEvaluation, RuleResult
from ante.rule.config_update import update_account_rule_config
from ante.rule.engine import RULE_REGISTRY
from tests.unit.test_rule_config_keys_2583 import _cli, _seed_cli, _stored_cli, _World
from tests.unit.test_rule_update_daemon_seed_3043 import _config, _ipc

KEY = "accounts.domestic.rules"
EXPOSURE = "total_exposure_limit"
DAILY = "daily_loss_limit"
STORED_EXPOSURE = {
    "type": EXPOSURE,
    "id": "x",
    "enabled": True,
    "max_exposure_percent": 0.5,
    "max_exposure_amount": 1000,
}
OTHER = {"type": DAILY, "enabled": True, "max_daily_loss_percent": 0.02}


async def _update(
    stored: list[Any],
    rule_type: str,
    params: dict[str, Any],
    *,
    config: Any | None = None,
    **enabled: Any,
) -> tuple[MagicMock, dict[str, Any]]:
    dynamic_config = MagicMock()
    dynamic_config.read = AsyncMock(
        return_value=StoredValue("value", copy.deepcopy(stored))
    )
    dynamic_config.set = AsyncMock(return_value=None)
    result = await update_account_rule_config(
        account_service=AsyncMock(),
        dynamic_config=dynamic_config,
        account_id="domestic",
        rule_type=rule_type,
        params=dict(params),
        changed_by="tester",
        config=config,
        **enabled,
    )
    return dynamic_config, result


def _saved(dynamic_config: MagicMock) -> list[Any]:
    dynamic_config.set.assert_awaited_once()
    assert dynamic_config.set.await_args.args[0] == KEY
    return dynamic_config.set.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_enabled_only_update_keeps_params_and_id(enabled: bool) -> None:
    dyn, result = await _update([OTHER, STORED_EXPOSURE], EXPOSURE, {}, enabled=enabled)

    assert _saved(dyn) == [OTHER, {**STORED_EXPOSURE, "enabled": enabled}]
    assert result["rule"] == {
        "type": EXPOSURE,
        "enabled": enabled,
        "params": {"max_exposure_percent": 0.5, "max_exposure_amount": 1000},
    }


@pytest.mark.asyncio
async def test_one_key_update_keeps_the_other_keys_of_the_item() -> None:
    stored = {**STORED_EXPOSURE, "enabled": False}

    dyn, result = await _update([stored], EXPOSURE, {"max_exposure_percent": 0.4})

    assert _saved(dyn) == [{**stored, "max_exposure_percent": 0.4}]
    assert result["rule"]["enabled"] is False
    assert result["rule"]["params"] == {
        "max_exposure_percent": 0.4,
        "max_exposure_amount": 1000,
    }


@pytest.mark.asyncio
async def test_update_merges_over_the_seed_without_mutating_it() -> None:
    seed_item = dict(STORED_EXPOSURE)
    seed = [seed_item]
    before = copy.deepcopy(seed)
    config = MagicMock()
    config.get = MagicMock(return_value=seed)

    dyn, _ = await _update(
        [], EXPOSURE, {"max_exposure_percent": 0.4}, config=config, enabled=False
    )

    assert _saved(dyn) == [
        {**STORED_EXPOSURE, "enabled": False, "max_exposure_percent": 0.4}
    ]
    assert seed == before
    assert seed[0] is seed_item
    assert seed_item == STORED_EXPOSURE


@pytest.mark.asyncio
async def test_new_type_is_added_as_before() -> None:
    dyn, result = await _update([OTHER], EXPOSURE, {"max_exposure_percent": 0.4})

    assert _saved(dyn) == [
        OTHER,
        {"type": EXPOSURE, "enabled": True, "max_exposure_percent": 0.4},
    ]
    assert result["rule"]["params"] == {"max_exposure_percent": 0.4}


@pytest.mark.asyncio
async def test_only_the_first_item_of_the_type_is_merged() -> None:
    second = {"type": EXPOSURE, "enabled": False, "max_exposure_percent": 0.9}

    dyn, _ = await _update(
        [STORED_EXPOSURE, second], EXPOSURE, {"max_exposure_amount": 2000}
    )

    assert _saved(dyn) == [{**STORED_EXPOSURE, "max_exposure_amount": 2000}, second]


@pytest.mark.asyncio
async def test_stored_float_priority_is_kept_by_the_merge() -> None:
    stored = {**OTHER, "priority": 2.5}

    dyn, _ = await _update([stored], DAILY, {"max_daily_loss_percent": 0.03})

    assert _saved(dyn) == [{**stored, "max_daily_loss_percent": 0.03}]


BROKEN_FIRST = [
    pytest.param({"max_loss_pct": 1}, id="unknown-key"),
    pytest.param({"max_daily_loss_percent": 5}, id="out-of-range"),
    pytest.param({"id": 987654}, id="non-string-id"),
    pytest.param({"priority": "high"}, id="string-priority"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("breaker", BROKEN_FIRST)
async def test_broken_first_item_is_rewritten_from_the_request(
    breaker: dict[str, Any],
) -> None:
    broken = {
        "type": DAILY,
        "id": "keep",
        "enabled": False,
        "priority": 7,
        "max_daily_loss_percent": 0.02,
        **breaker,
    }
    request = {"description": "새 설명"}

    dyn, result = await _update([broken], DAILY, request)

    assert _saved(dyn) == [{"type": DAILY, "enabled": False, **request}]
    assert result["rule"]["params"] == request
    assert result["dropped_items"] == []


class _ComboRule(Rule):
    """Fake rule whose validation rejects a combination of keys."""

    CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset({"low", "high"})

    @classmethod
    def validate_config(cls, params: dict[str, Any]) -> list[str]:
        if "low" in params and "high" in params and params["low"] > params["high"]:
            return ["low must be <= high"]
        return []

    def evaluate(self, context: RuleContext) -> RuleEvaluation:
        return RuleEvaluation(
            rule_id=self.rule_id,
            rule_name=self.name,
            result=RuleResult.PASS,
            action=RuleAction.LOG,
            message="",
        )


@pytest.mark.asyncio
async def test_merged_result_failing_validation_is_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(RULE_REGISTRY, "combo", _ComboRule)
    stored = {"type": "combo", "enabled": True, "low": 1, "high": 5}
    assert _ComboRule.config_errors(stored) == []
    assert _ComboRule.config_errors({"type": "combo", "low": 9}) == []

    dynamic_config = MagicMock()
    dynamic_config.read = AsyncMock(return_value=StoredValue("value", [stored]))
    dynamic_config.set = AsyncMock(return_value=None)
    with pytest.raises(ValueError, match="^룰 config 검증 실패: low must be <= high$"):
        await update_account_rule_config(
            account_service=AsyncMock(),
            dynamic_config=dynamic_config,
            account_id="domestic",
            rule_type="combo",
            params={"low": 9},
            changed_by="tester",
        )

    dynamic_config.set.assert_not_awaited()
    assert stored == {"type": "combo", "enabled": True, "low": 1, "high": 5}


SEED_WITH_ID = (
    "[accounts.acc1]\n"
    "rules = [\n"
    '  { type = "daily_loss_limit", id = "dl", enabled = true, '
    'max_daily_loss_percent = 0.03, priority = 5, name = "일손실" },\n'
    '  { type = "total_exposure_limit", enabled = true, max_exposure_percent = 0.5 },\n'
    "]\n"
)
MERGED = [
    {
        "type": "daily_loss_limit",
        "id": "dl",
        "enabled": False,
        "max_daily_loss_percent": 0.03,
        "priority": 5,
        "name": "일손실",
    },
    {"type": "total_exposure_limit", "enabled": True, "max_exposure_percent": 0.5},
]


async def _daemon_stored(tmp_path: Path) -> tuple[str | None, dict[str, Any]]:
    database = Database(str(tmp_path / "ipc.db"))
    await database.connect()
    try:
        world = _World(database)
        await world.dyn.initialize()
        response = await _ipc(
            world, _config(tmp_path, SEED_WITH_ID, "ipc"), {}, enabled=False
        )
        return await world.raw(), response["result"]
    finally:
        await database.close()


def test_direct_and_daemon_paths_merge_to_the_same_value(tmp_path: Path) -> None:
    cli_dir = tmp_path / "cli"
    db_path = _seed_cli(cli_dir)
    (cli_dir / "system.toml").write_text(SEED_WITH_ID)
    output = _cli(cli_dir, "--disabled")
    assert output.exit_code == 0, output.output
    direct = _stored_cli(db_path)

    daemon, result = asyncio.run(_daemon_stored(tmp_path))

    assert direct is not None
    assert daemon == direct
    assert json.loads(direct) == MERGED
    assert result["rule"] == {
        "type": "daily_loss_limit",
        "enabled": False,
        "params": {"max_daily_loss_percent": 0.03, "priority": 5, "name": "일손실"},
    }


def test_param_wins_over_params_json_for_the_same_key(tmp_path: Path) -> None:
    db_path = _seed_cli(tmp_path)
    both = '{"max_daily_loss_percent": 0.05, "priority": 3}'
    extra = ("--params-json", both, "--param", "max_daily_loss_percent=0.01")
    output = _cli(tmp_path, *extra, "--param", "name=개별")
    assert output.exit_code == 0, output.output

    stored = _stored_cli(db_path)
    assert stored is not None
    (item,) = [i for i in json.loads(stored) if i["type"] == "daily_loss_limit"]
    assert item["max_daily_loss_percent"] == 0.01
    assert item["priority"] == 3
    assert item["name"] == "개별"


def test_help_of_both_param_options_says_omitted_keys_are_kept(tmp_path: Path) -> None:
    args = ["--config-dir", str(tmp_path), "rule", "update", "--help"]
    output = CliRunner().invoke(cli, args, env={"ANTE_MEMBER_TOKEN": ""})
    assert output.exit_code == 0, output.output
    text = " ".join(output.output.split())
    note = "생략한 key는 저장된 값을 유지"
    for option in ("--param TEXT", "--params-json TEXT"):
        help_text = text.split(option, 1)[1].split(" --", 1)[0]
        assert note in help_text, option
