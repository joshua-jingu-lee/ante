"""Config 모듈 단위 테스트."""

import logging
import traceback
from pathlib import Path

import pytest

from ante.config import DEFAULTS, Config, ConfigError
from ante.config import config as config_module

# ── Config 로드 ──────────────────────────────────


class TestConfigLoad:
    """Config.load() 테스트."""

    def test_load_with_toml(self, tmp_path: Path) -> None:
        """TOML 파일에서 설정을 로드한다."""
        toml_file = tmp_path / "system.toml"
        toml_file.write_text(
            '[system]\nlog_level = "DEBUG"\n\n[db]\npath = "custom/db.sqlite"\n'
        )
        config = Config.load(config_dir=tmp_path)

        assert config.get("system.log_level") == "DEBUG"
        assert config.get("db.path") == "custom/db.sqlite"

    def test_load_without_toml(self, tmp_path: Path) -> None:
        """TOML 파일 없이 기본값만으로 Config 생성 가능."""
        config = Config.load(config_dir=tmp_path)

        assert config.get("db.path") == "db/ante.db"
        assert config.get("runtime.socket_path") == "run/ante.sock"

    def test_load_with_dotenv(self, tmp_path: Path) -> None:
        """.env 파일에서 비밀값을 로드한다."""
        env_file = tmp_path / "secrets.env"
        env_file.write_text('MY_SECRET=hello\nQUOTED="world"\n')
        config = Config.load(config_dir=tmp_path)

        assert config.secret("MY_SECRET") == "hello"
        assert config.secret("QUOTED") == "world"


# ── 정적 설정 접근 ────────────────────────────────


class TestConfigGet:
    """Config.get() 테스트."""

    def test_nested_get(self) -> None:
        """점(.) 구분자로 중첩 키에 접근한다."""
        config = Config(
            static={"db": {"path": "my.db"}, "runtime": {"socket_path": "custom.sock"}},
            secrets={},
        )
        assert config.get("db.path") == "my.db"
        assert config.get("runtime.socket_path") == "custom.sock"

    def test_defaults_fallback(self) -> None:
        """TOML에 없는 키는 DEFAULTS에서 가져온다."""
        config = Config(static={}, secrets={})

        for key, expected in DEFAULTS.items():
            assert config.get(key) == expected

    def test_readiness_self_healing_defaults(self) -> None:
        """self-healing backoff 상한은 ~60s 토큰 cooldown 에 맞춘 60초다."""
        config = Config(static={}, secrets={})

        assert config.get("readiness.self_healing_backoff_max_seconds") == 60
        assert config.get("readiness.self_healing_backoff_base_seconds") == 5
        assert config.get("readiness.self_healing_interval_seconds") == 60
        assert config.get("readiness.self_healing_max_attempts_per_burst") == 5

    def test_toml_overrides_defaults(self) -> None:
        """TOML 값이 기본값보다 우선한다."""
        config = Config(
            static={"system": {"log_level": "ERROR"}},
            secrets={},
        )
        assert config.get("system.log_level") == "ERROR"

    def test_missing_key_returns_default(self) -> None:
        """존재하지 않는 키는 default 파라미터 값을 반환한다."""
        config = Config(static={}, secrets={})

        assert config.get("nonexistent.key") is None
        assert config.get("nonexistent.key", "fallback") == "fallback"

    def test_deeply_nested(self) -> None:
        """3단계 이상 중첩도 접근 가능하다."""
        config = Config(
            static={"a": {"b": {"c": 42}}},
            secrets={},
        )
        assert config.get("a.b.c") == 42

    def test_partial_path_returns_default(self) -> None:
        """부분 경로에서 리프가 아닌 노드를 만나면 default 반환."""
        config = Config(
            static={"a": {"b": 1}},
            secrets={},
        )
        assert config.get("a.b.c") is None


# ── 비밀값 접근 ──────────────────────────────────


class TestConfigSecret:
    """Config.secret() 테스트."""

    def test_secret_from_dotenv(self) -> None:
        """.env에서 비밀값을 가져온다."""
        config = Config(static={}, secrets={"API_KEY": "abc123"})
        assert config.secret("API_KEY") == "abc123"

    def test_env_var_overrides_dotenv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """환경변수가 .env 파일보다 우선한다."""
        monkeypatch.setenv("API_KEY", "from_env")
        config = Config(static={}, secrets={"API_KEY": "from_file"})

        assert config.secret("API_KEY") == "from_env"

    def test_missing_secret_raises(self) -> None:
        """비밀값이 없으면 ConfigError를 발생시킨다."""
        config = Config(static={}, secrets={})
        with pytest.raises(ConfigError, match="Secret not found"):
            config.secret("NONEXISTENT")

    def test_empty_env_returns_empty_string(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """환경변수가 빈 문자열이면 그대로 빈 문자열을 반환한다."""
        monkeypatch.setenv("API_KEY", "")
        config = Config(static={}, secrets={"API_KEY": "from_file"})
        # 환경변수가 명시적으로 빈 문자열이면 dotenv로 fallback하지 않는다.
        assert config.secret("API_KEY") == ""

    def test_empty_env_does_not_fallback_to_dotenv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """명시적 빈 환경변수는 .env fallback을 발생시키지 않는다."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
        config = Config(static={}, secrets={"TELEGRAM_BOT_TOKEN": "file_value"})
        assert config.secret("TELEGRAM_BOT_TOKEN") == ""


# ── 유효성 검증 ──────────────────────────────────


class TestConfigValidate:
    """Config.validate() 테스트."""

    def test_validate_passes_with_defaults(self) -> None:
        """기본값만으로도 검증을 통과한다."""
        config = Config(static={}, secrets={})
        config.validate()

    def test_validate_fails_on_wrong_type(self) -> None:
        """잘못된 타입이면 검증에 실패한다."""
        config = Config(
            static={"web": {"port": "not_an_int"}, "db": {"path": 123}},
            secrets={},
        )
        with pytest.raises(ConfigError, match="Invalid type"):
            config.validate()


_SYNC_INTERVAL_ERROR = (
    "Invalid value for treasury.sync_interval_seconds: expected positive finite number"
)


class TestSyncIntervalValidate:
    """treasury.sync_interval_seconds 검증 (Refs #3136)."""

    @pytest.mark.parametrize(
        "value",
        ["300", 0, -5, -0.5, float("nan"), float("inf"), float("-inf"), True, 2**1024],
    )
    def test_rejects_invalid_interval(self, value: object) -> None:
        """유한한 양수가 아니면 ConfigError로 거부한다."""
        config = Config(
            static={"treasury": {"sync_interval_seconds": value}}, secrets={}
        )
        with pytest.raises(ConfigError) as exc_info:
            config.validate()
        assert _SYNC_INTERVAL_ERROR in str(exc_info.value)

    @pytest.mark.parametrize("value", [300, 300.5, 2**63 - 1])
    def test_accepts_valid_interval(self, value: object) -> None:
        """정수·실수의 유한한 양수는 통과한다."""
        config = Config(
            static={"treasury": {"sync_interval_seconds": value}}, secrets={}
        )
        config.validate()
        assert config.get("treasury.sync_interval_seconds") == value

    @pytest.mark.parametrize(
        "static",
        [{}, {"treasury": {}}, {"treasury": {"sync_interval_seconds": None}}],
    )
    def test_missing_key_uses_default(self, static: dict) -> None:
        """키가 없거나 None이면 기본값 300으로 통과한다."""
        config = Config(static=static, secrets={})
        config.validate()
        assert config.get("treasury.sync_interval_seconds") == 300

    @pytest.mark.parametrize("literal", ["nan", "inf", "-inf", "true", '"300"', "0"])
    def test_rejects_invalid_interval_from_toml(
        self, tmp_path: Path, literal: str
    ) -> None:
        """TOML이 실제로 내는 불량 값도 거부한다."""
        (tmp_path / "system.toml").write_text(
            f"[treasury]\nsync_interval_seconds = {literal}\n"
        )
        config = Config.load(config_dir=tmp_path)
        with pytest.raises(ConfigError) as exc_info:
            config.validate()
        assert _SYNC_INTERVAL_ERROR in str(exc_info.value)

    def test_example_config_passes(self) -> None:
        """예제 설정의 주기 값은 검사를 지난다."""
        import tomllib

        example = Path(__file__).resolve().parents[2] / "config" / "system.toml.example"
        static = tomllib.loads(example.read_text(encoding="utf-8"))
        config = Config(static={"treasury": static["treasury"]}, secrets={})
        config.validate()


_SECONDS_KEYS = [
    "readiness.self_healing_interval_seconds",
    "readiness.self_healing_backoff_base_seconds",
    "readiness.self_healing_backoff_max_seconds",
    "reconcile.interval_seconds",
]
_BURST_KEY = "readiness.self_healing_max_attempts_per_burst"
_SIBLING_DEFAULTS = {
    "readiness.self_healing_interval_seconds": 60,
    "readiness.self_healing_backoff_base_seconds": 5,
    "readiness.self_healing_backoff_max_seconds": 60,
    _BURST_KEY: 5,
}


def _static_for(key: str, value: object) -> dict:
    section, name = key.split(".")
    return {section: {name: value}}


def _number_error(key: str) -> str:
    return f"Invalid value for {key}: expected positive finite number"


def _integer_error(key: str) -> str:
    return f"Invalid value for {key}: expected positive integer"


def _validation_message(static: dict) -> str | None:
    try:
        Config(static=static, secrets={}).validate()
    except ConfigError as exc:
        return str(exc)
    return None


class TestSiblingIntervalValidate:
    """자가 복구·대사 주기 다섯 키의 기동 검사 (Refs #3194)."""

    @pytest.mark.parametrize("key", _SECONDS_KEYS)
    @pytest.mark.parametrize(
        "value",
        [
            "60",
            "abc",
            0,
            -5,
            -0.5,
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            2**1024,
        ],
        ids=repr,
    )
    def test_seconds_key_rejects(self, key: str, value: object) -> None:
        """유한한 양수가 아니면 ConfigError로 거부한다."""
        message = _validation_message(_static_for(key, value))
        assert message is not None
        assert _number_error(key) in message

    @pytest.mark.parametrize("key", _SECONDS_KEYS)
    @pytest.mark.parametrize("value", [60, 1, 0.5, 1e-9, 2**63 - 1], ids=repr)
    def test_seconds_key_accepts(self, key: str, value: object) -> None:
        """정수·실수의 유한한 양수는 통과한다."""
        assert _validation_message(_static_for(key, value)) is None

    @pytest.mark.parametrize(
        "value",
        ["5", "abc", 0, -1, 5.0, 0.5, 2.7, float("nan"), float("inf"), True, False],
        ids=repr,
    )
    def test_burst_rejects(self, value: object) -> None:
        """불리언이 아닌 양의 정수가 아니면 ConfigError로 거부한다."""
        message = _validation_message(_static_for(_BURST_KEY, value))
        assert message is not None
        assert _integer_error(_BURST_KEY) in message
        assert _number_error(_BURST_KEY) not in message

    @pytest.mark.parametrize("value", [1, 5, 2**63 - 1], ids=repr)
    def test_burst_accepts(self, value: object) -> None:
        """양의 정수는 통과한다."""
        assert _validation_message(_static_for(_BURST_KEY, value)) is None

    @pytest.mark.parametrize("key", [*_SIBLING_DEFAULTS, "reconcile.interval_seconds"])
    def test_missing_key_passes(self, key: str) -> None:
        """키가 없거나 절이 비어 있으면 기본값으로 통과한다."""
        section = key.split(".")[0]
        assert _validation_message({}) is None
        assert _validation_message({section: {}}) is None
        if key in _SIBLING_DEFAULTS:
            assert Config(static={}, secrets={}).get(key) == _SIBLING_DEFAULTS[key]

    @pytest.mark.parametrize(
        "section",
        [
            {"enabled": False, "interval_seconds": 0},
            {"enabled": 0, "interval_seconds": "abc"},
            {"enabled": False, "interval_seconds": float("nan")},
            5,
            {},
        ],
        ids=repr,
    )
    def test_reconcile_skipped_or_default_passes(self, section: object) -> None:
        """대사가 꺼져 있으면 주기를 검사하지 않고, 절이 표가 아니면 빈 표로 본다."""
        assert _validation_message({"reconcile": section}) is None

    @pytest.mark.parametrize(
        "section",
        [
            {"enabled": True, "interval_seconds": 0},
            {"interval_seconds": "60"},
            {"enabled": "false", "interval_seconds": 0},
            {"interval_seconds": None},
        ],
        ids=repr,
    )
    def test_reconcile_enabled_rejects(self, section: object) -> None:
        """대사가 켜져 있으면(키 없음·문자열 포함) 불량 주기를 거부한다."""
        message = _validation_message({"reconcile": section})
        assert message is not None
        assert _number_error("reconcile.interval_seconds") in message

    @pytest.mark.parametrize("key", [*_SECONDS_KEYS, _BURST_KEY])
    @pytest.mark.parametrize("literal", ["nan", "inf", "true", '"60"', "0", "-5"])
    def test_rejects_from_toml(self, tmp_path: Path, key: str, literal: str) -> None:
        """TOML이 실제로 내는 불량 값도 거부한다."""
        section, name = key.split(".")
        (tmp_path / "system.toml").write_text(f"[{section}]\n{name} = {literal}\n")
        config = Config.load(config_dir=tmp_path)
        with pytest.raises(ConfigError) as exc_info:
            config.validate()
        expected = _integer_error(key) if key == _BURST_KEY else _number_error(key)
        assert expected in str(exc_info.value)

    @pytest.mark.parametrize("key", [*_SECONDS_KEYS, _BURST_KEY])
    @pytest.mark.parametrize("literal", ["60", "1"])
    def test_accepts_from_toml(self, tmp_path: Path, key: str, literal: str) -> None:
        """TOML의 양의 정수는 통과한다."""
        section, name = key.split(".")
        (tmp_path / "system.toml").write_text(f"[{section}]\n{name} = {literal}\n")
        Config.load(config_dir=tmp_path).validate()

    def test_all_invalid_keys_collect_into_one_error(self) -> None:
        """여러 키가 불량이면 한 ConfigError에 모두 모인다."""
        static = {
            "treasury": {"sync_interval_seconds": 0},
            "readiness": {
                "self_healing_interval_seconds": "60",
                "self_healing_backoff_base_seconds": -1,
                "self_healing_backoff_max_seconds": float("nan"),
                "self_healing_max_attempts_per_burst": 5.0,
            },
            "reconcile": {"interval_seconds": True},
        }
        message = _validation_message(static)
        assert message is not None
        for key in [
            "treasury.sync_interval_seconds",
            *_SECONDS_KEYS,
        ]:
            assert _number_error(key) in message
        assert _integer_error(_BURST_KEY) in message

    def test_sync_interval_message_unchanged(self) -> None:
        """잔고 동기화 주기의 오류 문구는 글자 그대로다."""
        message = _validation_message({"treasury": {"sync_interval_seconds": 0}})
        assert message == (
            "Configuration validation failed:\n"
            "  - Invalid value for treasury.sync_interval_seconds: "
            "expected positive finite number"
        )


def _retention_error(key: str) -> str:
    return f"Invalid value for {key}: expected integer"


@pytest.mark.parametrize(
    ("key", "default"),
    [("audit.retention_days", 90), ("db.event_log_retention_days", 30)],
)
class TestRetentionDaysValidate:
    """감사 로그와 이벤트 로그의 보존 일수의 기동 검사 (Refs #3822, #3828)."""

    @pytest.mark.parametrize(
        "value", [True, False, "90", 90.0, 0.5, float("nan"), []], ids=repr
    )
    def test_rejects_non_integer(self, key: str, default: int, value: object) -> None:
        """불리언이 아닌 정수가 아니면 ConfigError로 거부한다."""
        message = _validation_message(_static_for(key, value))
        assert (
            message == f"Configuration validation failed:\n  - {_retention_error(key)}"
        )

    @pytest.mark.parametrize("value", [-1, 0, 1, 90], ids=repr)
    def test_accepts_integer(self, key: str, default: int, value: object) -> None:
        """0 이하도 통과한다(정리를 끄는 값이다)."""
        assert _validation_message(_static_for(key, value)) is None

    def test_missing_key_uses_default(self, key: str, default: int) -> None:
        """키가 없으면 기본값으로 통과한다."""
        assert _validation_message({key.split(".")[0]: {}}) is None
        assert Config(static={}, secrets={}).get(key) == default

    @pytest.mark.parametrize("literal", ["true", '"90"', "90.0"])
    def test_rejects_from_toml(
        self, tmp_path: Path, key: str, default: int, literal: str
    ) -> None:
        """TOML이 실제로 내는 불량 값도 거부한다."""
        section, name = key.split(".")
        (tmp_path / "system.toml").write_text(f"[{section}]\n{name} = {literal}\n")
        with pytest.raises(ConfigError, match=_retention_error(key)):
            Config.load(config_dir=tmp_path).validate()


_PATH_KEYS = ["data.path", "runtime.pid_path", "runtime.socket_path"]


def _type_error(key: str) -> str:
    return f"Invalid type for {key}: expected str"


class TestPathKeyTypeValidate:
    """경로 설정의 값이 있을 때 문자열인지 검사 (Refs #3196)."""

    @pytest.mark.parametrize("key", _PATH_KEYS)
    @pytest.mark.parametrize(
        "value", [5, 1.5, True, False, {}, [], {"a": "b"}, ["x"]], ids=repr
    )
    def test_rejects_non_str(self, key: str, value: object) -> None:
        """문자열이 아니면 ConfigError로 거부한다."""
        message = _validation_message(_static_for(key, value))
        assert message is not None
        assert _type_error(key) in message

    @pytest.mark.parametrize("key", _PATH_KEYS)
    @pytest.mark.parametrize(
        "value", ["data", "/abs/path", "run/x.sock", None], ids=repr
    )
    def test_accepts_str_or_none(self, key: str, value: object) -> None:
        """문자열과 None은 통과한다."""
        assert _validation_message(_static_for(key, value)) is None

    @pytest.mark.parametrize(
        "key", ["data.path", "runtime.socket_path", "db.path", "parquet.base_path"]
    )
    def test_accepts_empty_str_except_pid_path(self, key: str) -> None:
        """PID 경로가 아닌 경로 설정의 빈 문자열은 통과한다."""
        assert _validation_message(_static_for(key, "")) is None

    def test_rejects_empty_pid_path(self) -> None:
        """PID 경로의 빈 문자열은 값 오류로 거부한다 (Refs #3216)."""
        message = _validation_message({"runtime": {"pid_path": ""}})
        assert message == (
            "Configuration validation failed:\n"
            "  - Invalid value for runtime.pid_path: expected non-empty str"
        )

    def test_rejects_empty_pid_path_from_toml(self, tmp_path: Path) -> None:
        """TOML에서 읽은 빈 PID 경로도 값 오류로 거부한다."""
        (tmp_path / "system.toml").write_text('[runtime]\npid_path = ""\n')
        config = Config.load(config_dir=tmp_path)
        with pytest.raises(ConfigError) as exc_info:
            config.validate()
        assert "Invalid value for runtime.pid_path: expected non-empty str" in str(
            exc_info.value
        )

    @pytest.mark.parametrize("key", _PATH_KEYS)
    def test_missing_key_passes(self, key: str) -> None:
        """키·절이 없으면 기본값으로 통과한다."""
        section = key.split(".")[0]
        assert _validation_message({}) is None
        assert _validation_message({section: {}}) is None

    @pytest.mark.parametrize(
        ("section", "line", "key"),
        [
            ("data", "path = 5", "data.path"),
            ("data", "path = true", "data.path"),
            ("data", "path = 2026-01-01", "data.path"),
            ("runtime", "socket_path = 5", "runtime.socket_path"),
            ("runtime", "socket_path = true", "runtime.socket_path"),
            ("runtime", "socket_path = [1]", "runtime.socket_path"),
            ("runtime", "pid_path = 5", "runtime.pid_path"),
            ("runtime", "pid_path = true", "runtime.pid_path"),
            ("runtime", "pid_path = 2026-01-01", "runtime.pid_path"),
            ("runtime", "pid_path = {a = 1}", "runtime.pid_path"),
        ],
    )
    def test_rejects_from_toml(
        self, tmp_path: Path, section: str, line: str, key: str
    ) -> None:
        """TOML이 실제로 내는 비문자열 값도 거부한다."""
        (tmp_path / "system.toml").write_text(f"[{section}]\n{line}\n")
        config = Config.load(config_dir=tmp_path)
        with pytest.raises(ConfigError) as exc_info:
            config.validate()
        assert _type_error(key) in str(exc_info.value)

    def test_parquet_base_path_check_kept(self) -> None:
        """쓰이지 않는 parquet.base_path의 타입 검사는 남는다."""
        message = _validation_message({"parquet": {"base_path": 5}})
        assert message == (
            "Configuration validation failed:\n"
            "  - Invalid type for parquet.base_path: expected str"
        )
        assert _validation_message({"parquet": {"base_path": "/elsewhere"}}) is None

    def test_db_path_message_unchanged(self) -> None:
        """db.path의 오류 문구는 글자 그대로다."""
        message = _validation_message({"db": {"path": 5}})
        assert message == (
            "Configuration validation failed:\n"
            "  - Invalid type for db.path: expected str"
        )

    def test_path_and_interval_errors_collect_into_one(self) -> None:
        """경로 오류와 주기 오류가 한 ConfigError에 모인다."""
        static = {
            "db": {"path": 1},
            "data": {"path": 5},
            "runtime": {"pid_path": 5, "socket_path": True},
            "treasury": {"sync_interval_seconds": 0},
        }
        message = _validation_message(static)
        assert message is not None
        for key in ["db.path", *_PATH_KEYS]:
            assert _type_error(key) in message
        assert _SYNC_INTERVAL_ERROR in message

    def test_shipped_configs_pass(self) -> None:
        """예제 설정과 ante init 템플릿은 검사를 지난다."""
        import tomllib

        from ante.cli.commands.init import SYSTEM_TOML_TEMPLATE

        example = Path(__file__).resolve().parents[2] / "config" / "system.toml.example"
        templates = [
            example.read_text(encoding="utf-8"),
            SYSTEM_TOML_TEMPLATE.format(db_path="db/ante.db"),
        ]
        for text in templates:
            Config(static=tomllib.loads(text), secrets={}).validate()


# ── path-like 정규화 (Refs #1158) ─────────────────


class TestConfigResolvePath:
    """Config.resolve_path() 테스트.

    Spec: docs/specs/config/03-design-decisions.md `Ante instance/path contract`.
    상대 경로는 `config_dir` 기준, 절대 경로는 그대로, 키 미설정 시 default를 사용한다.
    """

    def test_resolve_path_returns_absolute_passthrough(self, tmp_path: Path) -> None:
        """절대 경로로 설정된 키는 `config_dir`과 무관하게 그대로 반환한다."""
        absolute_db = tmp_path / "elsewhere" / "ante.db"
        toml_file = tmp_path / "system.toml"
        toml_file.write_text(f'[db]\npath = "{absolute_db}"\n')

        config = Config.load(config_dir=tmp_path)

        assert config.resolve_path("db.path", "db/ante.db") == absolute_db

    def test_resolve_path_normalizes_relative_against_config_dir(
        self, tmp_path: Path
    ) -> None:
        """상대 경로는 호출 시점 CWD가 아니라 `config_dir` 기준으로 정규화한다."""
        toml_file = tmp_path / "system.toml"
        toml_file.write_text('[db]\npath = "custom/ante.db"\n')

        config = Config.load(config_dir=tmp_path)

        assert (
            config.resolve_path("db.path", "db/ante.db")
            == tmp_path / "custom" / "ante.db"
        )

    def test_resolve_path_uses_default_when_key_missing(self, tmp_path: Path) -> None:
        """TOML에 키가 없으면 default를 `config_dir` 기준으로 정규화한다."""
        config = Config.load(config_dir=tmp_path)

        # 키가 TOML/DEFAULTS 어디에도 없으면 default가 사용되며,
        # 결과는 config_dir 기준의 절대 경로여야 한다.
        assert (
            config.resolve_path("nonexistent.path", "fallback/ante.db")
            == tmp_path / "fallback" / "ante.db"
        )


# ── .env 파서 ────────────────────────────────────


class TestDotenvParser:
    """_load_dotenv 파서 테스트."""

    def test_comments_and_empty_lines(self, tmp_path: Path) -> None:
        """주석과 빈 줄을 무시한다."""
        env_file = tmp_path / "secrets.env"
        env_file.write_text("# comment\n\nKEY=value\n")
        config = Config.load(config_dir=tmp_path)
        assert config.secret("KEY") == "value"

    def test_single_quotes(self, tmp_path: Path) -> None:
        """작은따옴표로 감싼 값을 파싱한다."""
        env_file = tmp_path / "secrets.env"
        env_file.write_text("KEY='single quoted'\n")
        config = Config.load(config_dir=tmp_path)
        assert config.secret("KEY") == "single quoted"

    def test_value_with_equals(self, tmp_path: Path) -> None:
        """값에 등호(=)가 포함된 경우 첫 번째 등호로만 분리한다."""
        env_file = tmp_path / "secrets.env"
        env_file.write_text("KEY=val=ue\n")
        config = Config.load(config_dir=tmp_path)
        assert config.secret("KEY") == "val=ue"


# ── UTF-8이 아닌 secrets.env (#2918) ─────────────────────────

_NON_UTF8_SECRETS = b"ANTE_X=fake-sec\xff\xfe-tail\n"
_DECODE_TRACES = ("0xff", "0xfe", "codec", "position", "fake-sec")


class TestNonUtf8SecretsEnv:
    """UTF-8이 아닌 secrets.env는 멈추되 파일의 바이트·경로를 싣지 않는다."""

    def test_load_raises_config_error_without_bytes_or_chain(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "secrets.env").write_bytes(_NON_UTF8_SECRETS)
        with pytest.raises(ConfigError) as exc_info:
            Config.load(config_dir=tmp_path)
        message = str(exc_info.value)
        assert message == "secrets.env 파일을 UTF-8로 읽을 수 없습니다."
        for trace in (*_DECODE_TRACES, str(tmp_path)):
            assert trace not in message
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

    def test_load_error_has_no_codec_chain(self, tmp_path: Path) -> None:
        fake = "TEST0CHAIN0FAKE"
        (tmp_path / "secrets.env").write_bytes(f"ANTE_X={fake}\xff\n".encode("latin-1"))
        with pytest.raises(ConfigError) as exc_info:
            Config.load(config_dir=tmp_path)
        exc = exc_info.value
        assert exc.__context__ is None
        assert exc.__cause__ is None
        surfaces = [
            str(exc),
            repr(exc),
            *(repr(arg) for arg in exc.args),
            "".join(traceback.format_exception(exc)),
        ]
        for surface in surfaces:
            assert fake not in surface

    def test_utf8_value_is_read_as_utf8(self, tmp_path: Path) -> None:
        (tmp_path / "secrets.env").write_bytes("KEY=가나다\n".encode())
        config = Config.load(config_dir=tmp_path)
        assert config.secret("KEY") == "가나다"

    def test_daemon_startup_stderr_has_no_decode_trace(self, tmp_path: Path) -> None:
        import os
        import subprocess
        import sys

        import ante

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "system.toml").write_text("")
        (config_dir / "secrets.env").write_bytes(_NON_UTF8_SECRETS)
        home = tmp_path / "home"
        home.mkdir()
        src_dir = str(Path(ante.__file__).resolve().parent.parent)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "ANTE_CONFIG_DIR": str(config_dir),
            "PYTHONPATH": src_dir,
        }
        proc = subprocess.run(
            [sys.executable, "-m", "ante.main"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode != 0
        assert "secrets.env 파일을 UTF-8로 읽을 수 없습니다." in proc.stderr
        for trace in (*_DECODE_TRACES, str(config_dir), "UnicodeDecodeError"):
            assert trace not in proc.stderr, proc.stderr


# ── 「설정 파일 없음」 경고는 경로마다 한 번 ──────────────────


def _missing_warnings(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == "ante.config.config"
    ]


def _expected_missing(config_dir: Path) -> list[tuple[int, str]]:
    return [
        (
            logging.WARNING,
            f"TOML 설정 파일 없음: {config_dir / 'system.toml'} — 기본값 사용",
        ),
        (logging.WARNING, f".env 파일 없음: {config_dir / 'secrets.env'}"),
    ]


class TestMissingFileWarningOnce:
    """같은 프로세스에서 같은 경로의 「파일 없음」 경고는 한 번만 남는다."""

    @pytest.fixture(autouse=True)
    def _fresh_warned(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            config_module, "_warned_missing_paths", set(), raising=False
        )
        caplog.set_level(logging.WARNING, logger="ante.config.config")

    def test_repeated_load_warns_each_path_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        for _ in range(3):
            Config.load(config_dir=tmp_path)
        assert _missing_warnings(caplog) == _expected_missing(tmp_path)

    def test_other_directory_warns_separately(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        first = tmp_path / "a"
        second = tmp_path / "b"
        first.mkdir()
        second.mkdir()
        for _ in range(2):
            Config.load(config_dir=first)
            Config.load(config_dir=second)
        assert _missing_warnings(caplog) == [
            *_expected_missing(first),
            *_expected_missing(second),
        ]

    def test_present_files_do_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "system.toml").write_text("")
        (tmp_path / "secrets.env").write_text("")
        Config.load(config_dir=tmp_path)
        Config.load(config_dir=tmp_path)
        assert _missing_warnings(caplog) == []
