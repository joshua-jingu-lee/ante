"""Config 클래스 — 정적 설정(TOML) + 비밀값(.env) 통합 접근."""

from __future__ import annotations

import logging
import math
import os
import tomllib
from pathlib import Path
from typing import Any, TypeGuard

from ante.config.defaults import DEFAULTS
from ante.config.exceptions import ConfigError

logger = logging.getLogger(__name__)

_warned_missing_paths: set[Path] = set()


def _is_positive_finite_number(value: object) -> bool:
    """불리언이 아닌 정수·실수이면서 유한한 양수인지 판정한다."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number > 0


def _is_int(value: object) -> TypeGuard[int]:
    """불리언이 아닌 정수인지 판정한다."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_positive_int(value: object) -> bool:
    """불리언이 아닌 양의 정수인지 판정한다."""
    return _is_int(value) and value > 0


_POSITIVE_NUMBER_KEYS = (
    "treasury.sync_interval_seconds",
    "readiness.self_healing_interval_seconds",
    "readiness.self_healing_backoff_base_seconds",
    "readiness.self_healing_backoff_max_seconds",
)
_INT_KEYS = ("audit.retention_days", "db.event_log_retention_days")
_POSITIVE_INT_KEYS = ("readiness.self_healing_max_attempts_per_burst",)
_OPTIONAL_STR_KEYS = ("data.path", "runtime.pid_path", "runtime.socket_path")
_NON_EMPTY_STR_KEYS = ("runtime.pid_path",)
_PATH_KEYS = frozenset(
    {
        "db.path",
        "data.path",
        "strategy.dir",
        "logging.directory",
        "runtime.pid_path",
        "runtime.socket_path",
    }
)


def _reconcile_interval(section: object) -> tuple[bool, object]:
    """대사가 켜져 있는지와 대사 주기를 기동 경로와 같은 판정으로 돌려준다."""
    if not isinstance(section, dict):
        section = {}
    if not section.get("enabled", True):
        return False, None
    return True, section.get("interval_seconds", 1800)


def _load_toml(path: Path) -> dict[str, Any]:
    """TOML 파일 로드. 파일 없으면 빈 dict 반환."""
    if not path.exists():
        if path not in _warned_missing_paths:
            _warned_missing_paths.add(path)
            logger.warning("TOML 설정 파일 없음: %s — 기본값 사용", path)
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f)


def _read_secrets_env_text(path: Path) -> str:
    """secrets.env를 UTF-8로 읽고, 디코딩 실패는 바이트 없는 ``ConfigError``로."""
    text: str | None
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise ConfigError("secrets.env 파일을 UTF-8로 읽을 수 없습니다.") from None
    return text


def _load_dotenv(path: Path) -> dict[str, str]:
    """간단한 .env 파일 파서. KEY=VALUE 형식."""
    if not path.exists():
        if path not in _warned_missing_paths:
            _warned_missing_paths.add(path)
            logger.warning(".env 파일 없음: %s", path)
        return {}
    result: dict[str, str] = {}
    for line in _read_secrets_env_text(path).split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        result[key] = value
    return result


def _has_entries(path: Path) -> bool:
    """디렉터리이고 항목이 하나 이상 있는지 본다."""
    return path.is_dir() and next(path.iterdir(), None) is not None


def _nested_get(data: dict[str, Any], key: str, default: Any = None) -> Any:
    """점(.) 구분자로 중첩 dict 접근."""
    parts = key.split(".")
    current: Any = data
    for part in parts:
        if not isinstance(current, dict):
            return default
        current = current.get(part)
        if current is None:
            return default
    return current


def resolve_config_dir(override: Path | None = None) -> Path:
    """설정 디렉토리 탐색.

    우선순위: override 인자 > ANTE_CONFIG_DIR 환경변수
              > ~/.config/ante/ > ./config/
    """
    if override is not None:
        return override

    env_dir = os.environ.get("ANTE_CONFIG_DIR")
    if env_dir:
        return Path(env_dir)

    user_dir = Path.home() / ".config" / "ante"
    if user_dir.exists():
        return user_dir

    return Path("config")


class Config:
    """Ante 통합 설정 접근 인터페이스.

    정적 설정(TOML)과 비밀값(.env)에 대한 일관된 접근을 제공한다.
    동적 설정은 DynamicConfigService가 별도 담당.
    """

    def __init__(
        self,
        static: dict[str, Any],
        secrets: dict[str, str],
        config_dir: Path | None = None,
    ) -> None:
        self._static = static
        self._secrets = secrets
        self._config_dir = config_dir

    @classmethod
    def load(cls, config_dir: Path | None = None) -> Config:
        """설정 파일 로드 및 Config 인스턴스 생성(None이면 ``resolve_config_dir()``).

        부수효과: ``secrets.env`` 의 ``ANTE_DB_ENCRYPTION_KEY`` 값이
        Fernet canonical 형식을 만족하고, 현재 ``os.environ``에는 valid한
        ``ANTE_DB_ENCRYPTION_KEY`` 가 없으면(빈 문자열/invalid 포함),
        파일 값을 ``os.environ`` 으로 export한다. ``src/ante/account/crypto.py``
        가 ``os.environ`` 만 읽는 현재 contract를 깨지 않으면서 init이 만든
        키가 후속 CLI/서비스에 자동 전파되도록 한다.
        """
        from ante.account.crypto import _validate_fernet_key

        resolved = resolve_config_dir(config_dir)
        static = _load_toml(resolved / "system.toml")
        secrets = _load_dotenv(resolved / "secrets.env")

        file_key = secrets.get("ANTE_DB_ENCRYPTION_KEY")
        existing = os.environ.get("ANTE_DB_ENCRYPTION_KEY")
        if (
            file_key
            and _validate_fernet_key(file_key)
            and not _validate_fernet_key(existing or "")
        ):
            os.environ["ANTE_DB_ENCRYPTION_KEY"] = file_key

        return cls(static=static, secrets=secrets, config_dir=resolved)

    def get(self, key: str, default: Any = None) -> Any:
        """정적 설정 조회. 점(.) 구분자로 중첩 접근.

        우선순위: TOML > DEFAULTS
        예: config.get("db.path") -> "db/ante.db"
        """
        value = _nested_get(self._static, key)
        if value is not None:
            return value
        if key in DEFAULTS:
            return DEFAULTS[key]
        return default

    def resolve_path(self, key: str, default: str | None = None) -> Path:
        """path-like 정적 설정을 ``config_dir`` 기준의 절대 경로로 정규화한다.

        절대 경로로 설정된 값은 그대로, 상대 경로는 ``config_dir`` 기준으로 결합한다.

        직접 ``Config(...)`` 로 만들었거나 ``config_dir``이 ``None``이면
        ``Path.cwd()``를 폴백으로 사용한다.

        Raises:
            ConfigError: 키 값을 찾을 수 없고 ``default``도 ``None``인 경우.
        """
        raw = self.get(key, default)
        if raw is None:
            raise ConfigError(f"Path config missing: {key}")
        p = Path(str(raw))
        if p.is_absolute():
            return p
        base = self._config_dir if self._config_dir is not None else Path.cwd()
        return base / p

    def data_root(self) -> Path:
        """``data.path``를 ``config_dir`` 기준 경로로 반환한다(기본 ``data``)."""
        return self.resolve_path("data.path", "data")

    def strategy_dir(self) -> Path:
        """``strategy.dir``을 ``config_dir`` 기준으로 반환한다(기본 ``strategies``)."""
        return self.resolve_path("strategy.dir", "strategies")

    def log_dir(self) -> Path:
        """``logging.directory``를 ``config_dir`` 기준으로 반환한다(기본 ``logs``)."""
        return self.resolve_path("logging.directory", "logs")

    def legacy_data_root(self) -> tuple[Path, Path] | None:
        """작업 디렉터리 기준의 옛 데이터 루트에만 데이터가 있으면 (새, 옛) 경로를 낸다.

        ``data.path``가 상대 경로이고, 두 자리를 ``resolve()``한 값이 다르며, 옛 자리가
        항목이 있는 디렉터리이고, 새 자리가 없거나 빈 디렉터리일 때만 값을 낸다.
        판정 중의 ``OSError``는 ``None``으로 흡수한다.
        """
        raw = Path(str(self.get("data.path", "data")))
        if raw.is_absolute():
            return None
        try:
            new = self.data_root().resolve()
            old = (Path.cwd() / raw).resolve()
            if new == old or not _has_entries(old):
                return None
            if new.exists() and not (new.is_dir() and not _has_entries(new)):
                return None
        except OSError:
            return None
        return new, old

    def runtime_pid_path(self) -> Path:
        """``runtime.pid_path``를 ``config_dir`` 기준 절대 경로로 반환한다.

        Spec: ``docs/specs/config/03-design-decisions.md`` §Ante instance/path
        contract, §기본값 전략.
        Default: ``<config_dir>/run/ante.pid``. ``[runtime] pid_path``를
        ``system.toml``에 두면 사용자 override가 우선한다.
        """
        return self.resolve_path("runtime.pid_path", "run/ante.pid")

    def runtime_socket_path(self) -> Path:
        """``runtime.socket_path``를 ``config_dir`` 기준 절대 경로로 반환한다.

        Spec: ``docs/specs/ipc/ipc.md`` §전송 계층,
        ``docs/specs/config/03-design-decisions.md`` §Ante instance/path contract.
        Default: ``<config_dir>/run/ante.sock``.
        """
        return self.resolve_path("runtime.socket_path", "run/ante.sock")

    def secret(self, key: str) -> str:
        """비밀값 조회. 환경변수 우선, 없으면 .env에서.

        환경변수가 존재하면(빈 문자열 포함) 그대로 반환하며, 빈 값 허용
        여부는 호출자가 판단한다.

        예: config.secret("KIS_APP_KEY")
        Raises: ConfigError if not found
        """
        if key in os.environ:
            return os.environ[key]
        value = self._secrets.get(key)
        if value is None:
            raise ConfigError(f"Secret not found: {key}")
        return value

    def _interval_errors(self) -> list[str]:
        """루프의 주기·횟수·보존 일수 설정에서 불량 값의 오류 문구를 모은다."""
        number = "positive finite number"
        checks = [
            (key, _is_positive_finite_number(self.get(key)), number)
            for key in _POSITIVE_NUMBER_KEYS
        ]
        checks += [
            (key, _is_positive_int(self.get(key)), "positive integer")
            for key in _POSITIVE_INT_KEYS
        ]
        checks += [(key, _is_int(self.get(key)), "integer") for key in _INT_KEYS]
        enabled, interval = _reconcile_interval(self.get("reconcile", {}))
        if enabled:
            valid = _is_positive_finite_number(interval)
            checks.append(("reconcile.interval_seconds", valid, number))
        return [
            f"Invalid value for {key}: expected {expected}"
            for key, ok, expected in checks
            if not ok
        ]

    def _optional_str_errors(self) -> list[str]:
        """선택 경로 설정의 타입 오류와 PID 경로의 빈 값 오류 문구를 모은다."""
        errors = [
            f"Invalid type for {key}: expected str"
            for key in _OPTIONAL_STR_KEYS
            if (value := self.get(key)) is not None and not isinstance(value, str)
        ]
        errors += [
            f"Invalid value for {key}: expected non-empty str"
            for key in _NON_EMPTY_STR_KEYS
            if self.get(key) == ""
        ]
        return errors

    def validate(self) -> None:
        """경로의 타입·PID 경로의 빈 값과 주기·보존 설정의 값을 검증. 시작 시 호출."""
        errors: list[str] = []

        required_static: list[tuple[str, type]] = [
            ("db.path", str),
            ("parquet.base_path", str),
        ]
        for key, expected_type in required_static:
            value = self.get(key)
            if value is None:
                errors.append(f"Missing required config: {key}")
            elif not isinstance(value, expected_type):
                errors.append(
                    f"Invalid type for {key}: expected {expected_type.__name__}"
                )

        errors.extend(self._optional_str_errors())
        errors.extend(self._interval_errors())

        if errors:
            raise ConfigError(
                "Configuration validation failed:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )
