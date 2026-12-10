# Ante Config Defaults

정적 설정의 기본값(`src/ante/config/defaults.py`의 `DEFAULTS`)을 정리한 문서입니다.

> 이 문서는 `scripts/generate_config_defaults.py`로 자동 생성됩니다. 직접 편집하지 말고 `DEFAULTS`를 수정한 뒤 재생성하세요.

> 생성 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_config_defaults.py`
> Check 명령: `PYTHONPATH=$PWD/src .venv/bin/python scripts/generate_config_defaults.py --check`

`DEFAULTS`는 `Config.get`이 `system.toml`에 없는 키에 돌려주는 값이자, 서버 기동 때 동적 설정 DB에 시드하는 값이며, `config list`의 정적 목록이다. 이 표는 키를 읽는 코드가 있는지는 말하지 않는다.

## 기본값

| 키 | 기본값 |
|---|---|
| `audit.retention_days` | `90` |
| `bot.default_interval_sec` | `60` |
| `broker.commission_rate` | `0.00015` |
| `broker.sell_tax_rate` | `0.0018` |
| `db.event_log_retention_days` | `30` |
| `db.path` | `"db/ante.db"` |
| `eventbus.history_size` | `1000` |
| `instrument.cache_ttl_seconds` | `3600` |
| `member.token_ttl_days` | `90` |
| `notification.min_level` | `"info"` |
| `notification.telegram_enabled` | `"true"` |
| `parquet.base_path` | `"data/"` |
| `parquet.compression` | `"snappy"` |
| `readiness.self_healing_backoff_base_seconds` | `5` |
| `readiness.self_healing_backoff_max_seconds` | `60` |
| `readiness.self_healing_interval_seconds` | `60` |
| `readiness.self_healing_max_attempts_per_burst` | `5` |
| `risk.max_mdd_pct` | `0.1` |
| `risk.max_position_pct` | `0.1` |
| `rule.allowed_hours` | `"09:00-15:30"` |
| `rule.daily_loss_limit` | `0.05` |
| `rule.max_exposure_percent` | `0.2` |
| `rule.max_trades_per_hour` | `10` |
| `rule.max_unrealized_loss` | `0.1` |
| `runtime.pid_path` | `"run/ante.pid"` |
| `runtime.socket_path` | `"run/ante.sock"` |
| `system.log_level` | `"INFO"` |
| `system.timezone` | `"Asia/Seoul"` |
| `treasury.sync_interval_seconds` | `300` |
