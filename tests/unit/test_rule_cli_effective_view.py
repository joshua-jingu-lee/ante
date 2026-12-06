"""``rule list``·``rule info`` 가 실제로 적용되는 규칙을 보인다 (#2814).

두 명령은 서버 기동과 같은 해석(``RuleEngineManager.initialize_all`` 뒤
``load_stored_strategy_rules``)으로 만든 엔진의 규칙을 보인다. 임시 설정
디렉터리의 실제 DB 로 직접 경로를 돌리고, 같은 DB 의 계좌 서비스가 돌려준
완전한 계좌 객체로 따로 만든 엔진과 출력을 대조한다.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from cryptography.fernet import Fernet

from ante.member.models import Member, MemberRole, MemberStatus, MemberType

_MASTER = Member(
    member_id="m",
    type=MemberType.HUMAN,
    role=MemberRole.MASTER,
    org="default",
    name="m",
    status=MemberStatus.ACTIVE,
    scopes=[],
)

_MARKER = "raw-marker-2814"

_FULL_ACCOUNT = {
    "account_id": "acc-kis",
    "name": "KIS",
    "exchange": "KRX",
    "currency": "KRW",
    "timezone": "America/New_York",
    "trading_hours_start": "10:00",
    "trading_hours_end": "14:00",
    "trading_mode": "live",
    "broker_type": "kis-domestic",
    "broker_config": json.dumps({"product_code": "01"}),
    "status": "suspended",
}


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTE_CONFIG_DIR", str(tmp_path / "unused-config"))
    monkeypatch.setenv("ANTE_DB_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("ANTE_MEMBER_TOKEN", raising=False)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    path = tmp_path / "cfg"
    (path / "db").mkdir(parents=True)
    return path


def _db_path(config_dir: Path) -> Path:
    return config_dir / "db" / "ante.db"


def _write_toml(config_dir: Path, body: str) -> None:
    (config_dir / "system.toml").write_text(body, encoding="utf-8")


def _seed(
    config_dir: Path,
    *,
    accounts: list[dict[str, Any]],
    dynamic: dict[str, Any] | None = None,
    raw_dynamic: dict[str, str] | None = None,
    with_dynamic_table: bool = True,
) -> None:
    """계좌 행과 동적 설정 값을 임시 DB 에 넣는다."""
    from ante.account.crypto import encrypt_credentials
    from ante.account.service import AccountService
    from ante.config import DynamicConfigService
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus

    async def _run() -> None:
        db = Database(str(_db_path(config_dir)))
        await db.connect()
        try:
            bus = EventBus()
            await AccountService(db=db, eventbus=bus).initialize()
            for row in accounts:
                values = {"credentials": encrypt_credentials({}), **row}
                columns = ", ".join(values)
                marks = ", ".join("?" for _ in values)
                await db.execute(
                    f"INSERT INTO accounts ({columns}) VALUES ({marks})",
                    tuple(values.values()),
                )
            if not with_dynamic_table:
                return
            dyn = DynamicConfigService(db=db, eventbus=bus)
            await dyn.initialize()
            for key, value in (dynamic or {}).items():
                await dyn.set(key, value, category="rule", changed_by="test")
            for key, raw in (raw_dynamic or {}).items():
                await db.execute(
                    "INSERT INTO dynamic_config (key, value, category, updated_at) "
                    "VALUES (?, ?, 'rule', datetime('now'))",
                    (key, raw),
                )
        finally:
            await db.close()

    asyncio.run(_run())


def _account(account_id: str, broker_type: str = "test") -> dict[str, Any]:
    return {
        "account_id": account_id,
        "name": account_id,
        "exchange": "KRX",
        "currency": "KRW",
        "broker_type": broker_type,
    }


def _invoke(config_dir: Path, args: list[str], *, json_mode: bool = True):  # noqa: ANN202
    from ante.cli.main import cli

    head = ["--config-dir", str(config_dir)]
    if json_mode:
        head += ["--format", "json"]
    with (
        patch(
            "ante.cli.main.authenticate_member",
            side_effect=lambda ctx: ctx.obj.update({"member": _MASTER}),
        ),
        patch("ante.cli.cold_path.is_active_runtime", return_value=False),
    ):
        return CliRunner(mix_stderr=False).invoke(cli, [*head, *args])


def _payload(result: Any) -> dict[str, Any]:
    text = result.stdout.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith("{")]
        assert lines, (result.stdout, result.exception)
        return json.loads(lines[-1])


def _rows(config_dir: Path, account_id: str, *extra: str) -> list[dict[str, Any]]:
    result = _invoke(config_dir, ["rule", "list", "--account", account_id, *extra])
    assert result.exit_code == 0, (result.stdout, result.exception)
    return _payload(result)["data"]["rules"]


def _ids(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(r["rule_id"], r["scope"]) for r in rows]


def _schema(config_dir: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(_db_path(config_dir))
    try:
        return conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()


class TestStoredRulesAreShown:
    def test_rule_update_result_appears_in_list_and_info(
        self, config_dir: Path
    ) -> None:
        _seed(config_dir, accounts=[_account("acc-1")])
        updated = _invoke(
            config_dir,
            [
                "rule",
                "update",
                "daily_loss_limit",
                "--account",
                "acc-1",
                "--param",
                "max_daily_loss_percent=0.05",
            ],
        )
        assert updated.exit_code == 0, (updated.stdout, updated.exception)

        assert _ids(_rows(config_dir, "acc-1")) == [("daily_loss_limit", "global")]
        info = _invoke(
            config_dir, ["rule", "info", "daily_loss_limit", "--account", "acc-1"]
        )
        assert info.exit_code == 0, (info.stdout, info.exception)
        assert _payload(info)["data"]["scope"] == "global"
        text = _invoke(
            config_dir, ["rule", "list", "--account", "acc-1"], json_mode=False
        )
        assert text.exit_code == 0
        assert "daily_loss_limit" in text.stdout

    def test_stored_strategy_rules_are_shown_and_filtered(
        self, config_dir: Path
    ) -> None:
        _seed(
            config_dir,
            accounts=[_account("acc-1")],
            dynamic={
                "accounts.acc-1.rules": [
                    {"type": "daily_loss_limit", "max_daily_loss_percent": 0.05}
                ],
                "accounts.acc-1.strategy_rules": {
                    "mom_v1": [{"type": "trade_frequency", "max_trades_per_hour": 3}]
                },
            },
        )

        assert _ids(_rows(config_dir, "acc-1")) == [
            ("daily_loss_limit", "global"),
            ("trade_frequency", "strategy:mom_v1"),
        ]
        assert _ids(_rows(config_dir, "acc-1", "--scope", "strategy")) == [
            ("trade_frequency", "strategy:mom_v1")
        ]
        assert _ids(_rows(config_dir, "acc-1", "--scope", "global")) == [
            ("daily_loss_limit", "global")
        ]
        info = _invoke(
            config_dir, ["rule", "info", "trade_frequency", "--account", "acc-1"]
        )
        assert _payload(info)["data"]["scope"] == "strategy:mom_v1"


class TestSeedAndBrokerDefaults:
    def test_seed_and_trading_hours_without_stored_value(
        self, config_dir: Path
    ) -> None:
        _write_toml(
            config_dir,
            '[accounts."acc-kis"]\n'
            'rules = [{type = "total_exposure_limit", max_exposure_percent = 0.5}]\n',
        )
        _seed(config_dir, accounts=[_account("acc-kis", "kis-domestic")])

        assert sorted(_ids(_rows(config_dir, "acc-kis"))) == [
            ("total_exposure_limit", "global"),
            ("trading_hours", "global"),
        ]

    def test_stored_value_wins_over_seed(self, config_dir: Path) -> None:
        _write_toml(
            config_dir,
            '[accounts."acc-kis"]\n'
            'rules = [{type = "total_exposure_limit", max_exposure_percent = 0.5}]\n'
            '[accounts."acc-empty"]\n'
            'rules = [{type = "total_exposure_limit", max_exposure_percent = 0.5}]\n',
        )
        _seed(
            config_dir,
            accounts=[
                _account("acc-kis", "kis-domestic"),
                _account("acc-empty", "kis-domestic"),
            ],
            dynamic={
                "accounts.acc-kis.rules": [
                    {"type": "daily_loss_limit", "max_daily_loss_percent": 0.05}
                ],
                "accounts.acc-empty.rules": [],
            },
        )

        assert sorted(_ids(_rows(config_dir, "acc-kis"))) == [
            ("daily_loss_limit", "global"),
            ("trading_hours", "global"),
        ]
        assert _ids(_rows(config_dir, "acc-empty")) == [("trading_hours", "global")]

    def test_disabled_default_is_one_disabled_row(self, config_dir: Path) -> None:
        _seed(
            config_dir,
            accounts=[_account("acc-kis", "kis-domestic")],
            dynamic={
                "accounts.acc-kis.rules": [{"type": "trading_hours", "enabled": False}]
            },
        )

        rows = _rows(config_dir, "acc-kis")
        assert [(r["rule_id"], r["enabled"]) for r in rows] == [
            ("trading_hours", False)
        ]

    def test_static_rules_global_is_not_shown(self, config_dir: Path) -> None:
        _write_toml(
            config_dir,
            "[rules]\n"
            'global = [{type = "daily_loss_limit", max_daily_loss_percent = 0.1}]\n'
            "[rules.strategy]\n"
            'mom_v1 = [{type = "trade_frequency", max_trades_per_hour = 3}]\n',
        )
        _seed(config_dir, accounts=[_account("acc-1")])

        result = _invoke(config_dir, ["rule", "list", "--account", "acc-1"])
        assert result.exit_code == 0, (result.stdout, result.exception)
        assert _payload(result)["data"]["rules"] == []


class TestBlockedAccounts:
    @pytest.mark.parametrize(
        ("toml", "dynamic_raw", "scope", "cause"),
        [
            pytest.param(
                "",
                {"accounts.acc-1.rules": json.dumps(_MARKER)},
                "계좌",
                "not_list",
                id="account-not-list",
            ),
            pytest.param(
                "",
                {"accounts.acc-1.rules": json.dumps([{"type": _MARKER}])},
                "계좌",
                "invalid_item",
                id="account-invalid-item",
            ),
            pytest.param(
                f'[accounts."acc-1"]\nrules = [{{type = "{_MARKER}"}}]\n',
                {},
                "계좌",
                "invalid_item",
                id="seed-invalid-item",
            ),
            pytest.param(
                "",
                {"accounts.acc-1.strategy_rules": json.dumps([_MARKER])},
                "전략",
                "not_dict",
                id="strategy-not-dict",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "args",
        [
            ["rule", "list", "--account", "acc-1"],
            ["rule", "info", "x", "--account", "acc-1"],
        ],
        ids=["list", "info"],
    )
    def test_blocked_account_is_rule_config_error(
        self,
        config_dir: Path,
        toml: str,
        dynamic_raw: dict[str, str],
        scope: str,
        cause: str,
        args: list[str],
    ) -> None:
        if toml:
            _write_toml(config_dir, toml)
        _seed(config_dir, accounts=[_account("acc-1")], raw_dynamic=dynamic_raw)

        result = _invoke(config_dir, args)

        assert result.exit_code == 1, (result.stdout, result.exception)
        payload = _payload(result)
        assert payload["code"] == "RULE_CONFIG_ERROR"
        assert f"{scope} 규칙={cause}" in payload["message"]
        assert _MARKER not in payload["message"]
        assert _MARKER not in result.stdout

    def test_deleted_account_has_no_rules(self, config_dir: Path) -> None:
        _seed(
            config_dir,
            accounts=[{**_account("acc-1", "kis-domestic"), "status": "deleted"}],
            dynamic={
                "accounts.acc-1.rules": [
                    {"type": "daily_loss_limit", "max_daily_loss_percent": 0.05}
                ]
            },
        )

        assert _rows(config_dir, "acc-1") == []


class TestReadOnly:
    def test_missing_dynamic_table_is_not_created(self, config_dir: Path) -> None:
        _write_toml(
            config_dir,
            '[accounts."acc-kis"]\n'
            'rules = [{type = "total_exposure_limit", max_exposure_percent = 0.5}]\n',
        )
        _seed(
            config_dir,
            accounts=[_account("acc-kis", "kis-domestic")],
            with_dynamic_table=False,
        )
        before = _schema(config_dir)

        rows = _rows(config_dir, "acc-kis")

        assert _schema(config_dir) == before
        assert "dynamic_config" not in {name for _, name, _ in before}
        assert sorted(_ids(rows)) == [
            ("total_exposure_limit", "global"),
            ("trading_hours", "global"),
        ]

    def test_credentials_are_not_decrypted(self, config_dir: Path) -> None:
        _seed(
            config_dir,
            accounts=[_account("acc-kis", "kis-domestic")],
            dynamic={
                "accounts.acc-kis.strategy_rules": {
                    "mom_v1": [{"type": "trade_frequency", "max_trades_per_hour": 3}]
                }
            },
        )
        spy = MagicMock(side_effect=AssertionError("decrypt called"))

        with (
            patch("ante.account.service.decrypt_credentials", spy),
            patch("ante.account.crypto.decrypt_credentials", spy),
        ):
            rows = _rows(config_dir, "acc-kis")

        spy.assert_not_called()
        assert ("trade_frequency", "strategy:mom_v1") in _ids(rows)


class TestSameAsEngine:
    def test_cli_rows_match_manager_engine_built_from_full_account(
        self, config_dir: Path
    ) -> None:
        """같은 DB 의 계좌 서비스가 돌려준 완전한 계좌로 만든 엔진과 같다."""
        _write_toml(
            config_dir,
            '[accounts."acc-kis"]\n'
            'rules = [{type = "total_exposure_limit", max_exposure_percent = 0.5}]\n',
        )
        _seed(
            config_dir,
            accounts=[_FULL_ACCOUNT],
            dynamic={
                "accounts.acc-kis.strategy_rules": {
                    "mom_v1": [
                        {"type": "position_size", "max_position_percent": 0.2},
                        {"type": "trade_frequency", "max_trades_per_hour": 3},
                    ]
                }
            },
        )

        expected = asyncio.run(_engine_rows(config_dir, "acc-kis"))
        rows = _rows(config_dir, "acc-kis")

        assert [
            (r["rule_id"], r["enabled"], r["priority"], r["scope"]) for r in rows
        ] == expected
        assert len(expected) >= 4


async def _engine_rows(
    config_dir: Path, account_id: str
) -> list[tuple[str, bool, int, str]]:
    from ante.account.models import AccountStatus, TradingMode
    from ante.account.service import AccountService
    from ante.config import Config, DynamicConfigService
    from ante.core.database import Database
    from ante.eventbus.bus import EventBus
    from ante.rule import RuleEngineManager

    db = Database(str(_db_path(config_dir)))
    await db.connect()
    try:
        bus = EventBus()
        accounts = AccountService(db=db, eventbus=bus)
        await accounts.initialize()
        account = await accounts.get(account_id)
        assert account.timezone == "America/New_York"
        assert account.trading_mode is TradingMode.LIVE
        assert account.broker_config == {"product_code": "01"}
        assert account.status is AccountStatus.SUSPENDED
        dyn = DynamicConfigService(db=db, eventbus=bus)
        manager = RuleEngineManager(eventbus=bus, account_service=accounts)
        await manager.initialize_all(
            [account], config=Config.load(config_dir=config_dir), dynamic_config=dyn
        )
        await manager.load_stored_strategy_rules(dyn)
        engine = manager.get(account_id)
        assert engine.rules_unavailable_cause is None
        assert engine.strategy_rules_unavailable_cause is None
        rows = [
            (r.rule_id, r.enabled, r.priority, "global") for r in engine._global_rules
        ]
        for strategy_id, rules in engine._strategy_rules.items():
            rows += [
                (r.rule_id, r.enabled, r.priority, f"strategy:{strategy_id}")
                for r in rules
            ]
        await manager.aclose()
        return rows
    finally:
        await db.close()
