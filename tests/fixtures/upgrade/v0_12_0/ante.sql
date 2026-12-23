BEGIN TRANSACTION;
CREATE TABLE accounts (
    account_id   TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    exchange     TEXT NOT NULL,
    currency     TEXT NOT NULL,
    timezone     TEXT NOT NULL DEFAULT 'Asia/Seoul',
    trading_hours_start TEXT NOT NULL DEFAULT '09:00',
    trading_hours_end   TEXT NOT NULL DEFAULT '15:30',
    trading_mode TEXT NOT NULL DEFAULT 'virtual'
        CHECK(trading_mode IN ('virtual', 'live')),
    broker_type  TEXT NOT NULL,
    credentials  TEXT NOT NULL DEFAULT '{}',
    broker_config TEXT NOT NULL DEFAULT '{}',
    buy_commission_rate  REAL NOT NULL DEFAULT 0,
    sell_commission_rate REAL NOT NULL DEFAULT 0,
    market_order_reserve_buffer_rate REAL NOT NULL DEFAULT 0.005,
    status       TEXT NOT NULL DEFAULT 'active'
        CHECK(status IN ('active', 'suspended', 'deleted')),
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO "accounts" VALUES('test','테스트','TEST','KRW','Asia/Seoul','00:00','23:59','virtual','test','gAAAAABrK9ZVq5WDfRw_eDY0c_K4QeisxNqUYApTr0ye2KTh9VUpkcZqBRq4sQZ18k6CZrO6wc8m-yyo0uet5Os0FjmTa0NAFkMHLdbVUrdkmq5WW7m1GNkx9_tZv-zvvcx1p63E4rT5','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.171659+00:00','2026-12-23T14:10:29.171659+00:00');
INSERT INTO "accounts" VALUES('up-live','up-live','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9ZVQhMgyo7glvmELN9b4roskIlvokJJDh6v1TgIVZaCDrQUbOgymuFHsRCWnP5wx0Cr4gWGqaqXxrFKlS08t4smEKDh5C1WwN8WXmbs5yKDSmui6OAzU6dnPUpDqoVDJgAe5d9SCtae8PH_rGynDYdzHA==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.265932+00:00','2026-12-23T14:10:29.265932+00:00');
INSERT INTO "accounts" VALUES('up-held','up-held','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9ZVLFMRlL8WixC5ZHReGRHJmZnpvXApS9cLl24XoYN1x_PxpWOCFoYFxLTSQIzWTZi2R6AsKmHrb6uU_ES4WVufD0KTqA7xZbLEQn27Zz69l-7IOcSmJa4a7mO2G2-2GCFeESbjOxeYoJkv3dy5bfw49A==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.266161+00:00','2026-12-23T14:10:29.266161+00:00');
INSERT INTO "accounts" VALUES('up-open','up-open','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9ZVA_BZ98812LtQWljPq2r91dwnBWD4X_gqpk-pq9yL_pHN8q7TlzGOZJqilMX3fX6WtM8I1QjRwPxFwKg35G8P2GihrKo6K41jKOA6tS2YMv1axozq7NaNxZNQj59uV8b8RNrqcxwyOoJ9PvAyxa5-Iw==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.266350+00:00','2026-12-23T14:10:29.266350+00:00');
INSERT INTO "accounts" VALUES('up-freq','up-freq','KRX','KRW','Asia/Seoul','09:00','15:30','live','kis-domestic','gAAAAABrK9ZVz2wp2TvCQmVQjVHEerGuCgDLjmaS0wMq3rKEozVIFrPHv5wYKcZJPE0H0zxfbST0NNVXo1j9PjDRwqKHw7nX-j4_xer7xPveMpDiSziUYABo8LM2I1RpwYbkOdB0Y0i5v0pTG88i8VJJrEIniBtEZQ==','{"is_paper": true}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.266559+00:00','2026-12-23T14:10:29.266559+00:00');
INSERT INTO "accounts" VALUES('up-zero','up-zero','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9ZVUczElduksOIE0bp-FJJTzBljV0xTgcUgMvGGwJwvB3QWQ9jfdQmhjnB2HJs2JpCn4OuNQ5YbSPJMufm-cmJjH6k-UyrkPgsCs_j5fTyRI8iTgcLxnikMAMQD5n4vl8PN','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.266731+00:00','2026-12-23T14:10:29.266731+00:00');
INSERT INTO "accounts" VALUES('up-second','up-second','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9ZVHzEUeSiTEO8JdFH65NSYy0VktQsotsO4NvzO5rNo_rx5jjC9JmUmDixC-ZWxPaxJNW2qX7BWrF41ynvVlXKYfr9ZkTZ-RmSpD9bFLdQNYPCfLdGtTMz0fRuhVX1bDCoE','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.266892+00:00','2026-12-23T14:10:29.266892+00:00');
INSERT INTO "accounts" VALUES('up-cap','up-cap','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9ZVfk7JyCQWcwFXPFcwKDIeKalziiEvho8s1TK_Hv91CuI82bLX0k6dVMAsXY_jlC6JAitef2gHvshGoVGVSuDjUmRipz8kl3xe0THK5kwt8c94oH5vGvq9XyALXMiovkF3','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.267048+00:00','2026-12-23T14:10:29.267048+00:00');
INSERT INTO "accounts" VALUES('up-badkey','up-badkey','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9ZVTeHx0nDBfAWqQzbUW4pBciJ13QB5y9kt9279wcsKHLT9GwWe8ymg-N3QFeL2Pi0wCs1ef6QznAJbnwK806UfXo1ChtmAjGzcY1PR_RVFDYAKRO-jzkye1s1HSpwYl4V6','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.267202+00:00','2026-12-23T14:10:29.267202+00:00');
INSERT INTO "accounts" VALUES('up-unknown','up-unknown','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9ZVS5idiizqxQeQY5V1VyWWffrKIRwOeKaeKJRCisGyoSXwCWDbzi_hQyKuxsC5H5JrEdM2ZKB8Z58kfwdN7fqQ2aVDjXd-PoaHUz4gSTO9tAx7AGazQpL4asl9yVtro43e','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.267360+00:00','2026-12-23T14:10:29.267360+00:00');
INSERT INTO "accounts" VALUES('up-notlist','up-notlist','TEST','KRW','Asia/Seoul','09:00','15:30','virtual','test','gAAAAABrK9ZVpJTpJRK4OfmIgN8e6-jaLn6DwnuQRQY-yvnhEIwKZJz39bPSyz8aHFEfZu6Vhgdz1SBvEvt2wprOPwisb3-zS_njp8oXSw3Ruhfz7Q6vkXhcdPb6zhKqhduYySpLZqxF','{}',0.0,0.0,0.0,'active','2026-12-23T14:10:29.267509+00:00','2026-12-23T14:10:29.267509+00:00');
CREATE TABLE audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id   TEXT NOT NULL,
    action      TEXT NOT NULL,
    resource    TEXT NOT NULL DEFAULT '',
    detail      TEXT DEFAULT '',
    ip          TEXT DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE TABLE bot_budgets (
    bot_id       TEXT PRIMARY KEY,
    account_id   TEXT NOT NULL,
    allocated    REAL NOT NULL DEFAULT 0.0,
    available    REAL NOT NULL DEFAULT 0.0,
    reserved     REAL NOT NULL DEFAULT 0.0,
    spent        REAL NOT NULL DEFAULT 0.0,
    returned     REAL NOT NULL DEFAULT 0.0,
    last_updated TEXT DEFAULT (datetime('now'))
);
INSERT INTO "bot_budgets" VALUES('b-live','up-live',4000000.0,2900000.0,0.0,1500000.0,400000.0,'2026-12-23T14:10:29.309981+00:00');
INSERT INTO "bot_budgets" VALUES('b-held','up-held',1000000.0,920000.0,0.0,80000.0,0.0,'2026-12-23T14:10:29.311677+00:00');
INSERT INTO "bot_budgets" VALUES('b-freq','up-freq',1000000.0,990000.0,0.0,10000.0,0.0,'2026-12-23T14:10:29.313360+00:00');
INSERT INTO "bot_budgets" VALUES('b-open','up-open',1000000.0,900000.0,60000.0,40000.0,0.0,'2026-12-23T14:10:29.315035+00:00');
INSERT INTO "bot_budgets" VALUES('b-zero','up-zero',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:10:29.299552+00:00');
INSERT INTO "bot_budgets" VALUES('b-second','up-second',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:10:29.300237+00:00');
INSERT INTO "bot_budgets" VALUES('b-badkey','up-badkey',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:10:29.300906+00:00');
INSERT INTO "bot_budgets" VALUES('b-cap','up-cap',1000000.0,1000000.0,0.0,0.0,0.0,'2026-12-23T14:10:29.301597+00:00');
INSERT INTO "bot_budgets" VALUES('b-stopped','up-open',1000000.0,960000.0,0.0,40000.0,0.0,'2026-12-23T14:10:29.317238+00:00');
INSERT INTO "bot_budgets" VALUES('b-reused','up-cap',700000.0,700000.0,0.0,0.0,0.0,'2026-12-23T14:10:29.303860+00:00');
CREATE TABLE bots (
    bot_id       TEXT PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    strategy_id  TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    config_json  TEXT NOT NULL,
    auto_start   BOOLEAN DEFAULT 0,
    status       TEXT DEFAULT 'created',
    created_at   TEXT DEFAULT (datetime('now')),
    updated_at   TEXT DEFAULT (datetime('now'))
);
INSERT INTO "bots" VALUES('b-live','N-b-live','probe_v1.0.0','up-live','{"bot_id": "b-live", "name": "N-b-live", "strategy_id": "probe_v1.0.0", "account_id": "up-live", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-held','N-b-held','probe_v1.0.0','up-held','{"bot_id": "b-held", "name": "N-b-held", "strategy_id": "probe_v1.0.0", "account_id": "up-held", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-freq','N-b-freq','probe_v1.0.0','up-freq','{"bot_id": "b-freq", "name": "N-b-freq", "strategy_id": "probe_v1.0.0", "account_id": "up-freq", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-open','N-b-open','probe_v1.0.0','up-open','{"bot_id": "b-open", "name": "N-b-open", "strategy_id": "probe_v1.0.0", "account_id": "up-open", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-zero','N-b-zero','probe_v1.0.0','up-zero','{"bot_id": "b-zero", "name": "N-b-zero", "strategy_id": "probe_v1.0.0", "account_id": "up-zero", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-second','N-b-second','probe_v1.0.0','up-second','{"bot_id": "b-second", "name": "N-b-second", "strategy_id": "probe_v1.0.0", "account_id": "up-second", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-badkey','N-b-badkey','probe_v1.0.0','up-badkey','{"bot_id": "b-badkey", "name": "N-b-badkey", "strategy_id": "probe_v1.0.0", "account_id": "up-badkey", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-cap','N-b-cap','probe_v1.0.0','up-cap','{"bot_id": "b-cap", "name": "N-b-cap", "strategy_id": "probe_v1.0.0", "account_id": "up-cap", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-stopped','N-b-stopped','probe_v1.0.0','up-open','{"bot_id": "b-stopped", "name": "N-b-stopped", "strategy_id": "probe_v1.0.0", "account_id": "up-open", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'created','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-reused','N-b-reused','probe_v1.0.0','up-cap','{"bot_id": "b-reused", "name": "N-b-reused", "strategy_id": "probe_v1.0.0", "account_id": "up-cap", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'deleted','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "bots" VALUES('b-gone','N-b-gone','probe_v1.0.0','up-cap','{"bot_id": "b-gone", "name": "N-b-gone", "strategy_id": "probe_v1.0.0", "account_id": "up-cap", "interval_seconds": 60, "auto_restart": true, "max_restart_attempts": 3, "restart_cooldown_seconds": 60, "step_timeout_seconds": 30, "max_signals_per_step": 50}',0,'deleted','2026-12-23 14:10:29','2026-12-23 14:10:29');
CREATE TABLE dynamic_config (
    key       TEXT PRIMARY KEY,
    value     TEXT NOT NULL,
    category  TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);
INSERT INTO "dynamic_config" VALUES('system.log_level','"INFO"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('display.currency_position','"suffix"','display','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('system.timezone','"Asia/Seoul"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('db.path','"db/ante.db"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('db.event_log_retention_days','"30"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('runtime.pid_path','"run/ante.pid"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('runtime.socket_path','"run/ante.sock"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('parquet.base_path','"data/"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('parquet.compression','"snappy"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('eventbus.history_size','"1000"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('member.token_ttl_days','"90"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('instrument.cache_ttl_seconds','"3600"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('treasury.sync_interval_seconds','"300"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('audit.retention_days','"90"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_interval_seconds','"60"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_backoff_base_seconds','"5"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_backoff_max_seconds','"60"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('readiness.self_healing_max_attempts_per_burst','"5"','system','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('rule.daily_loss_limit','"0.05"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('rule.max_exposure_percent','"0.2"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('rule.max_unrealized_loss','"0.1"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('rule.max_trades_per_hour','"10"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('rule.allowed_hours','"09:00-15:30"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('risk.max_mdd_pct','"0.1"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('risk.max_position_pct','"0.1"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('bot.default_interval_sec','"60"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('broker.commission_rate','"0.00015"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('broker.sell_tax_rate','"0.0018"','trading','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('notification.telegram_enabled','"true"','notification','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('notification.min_level','"info"','notification','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-live.rules','[{"type": "trading_hours", "enabled": false}, {"type": "daily_loss_limit", "enabled": true, "max_daily_loss_percent": 0.05}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-held.rules','[{"type": "trading_hours", "enabled": false}, {"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-open.rules','[{"type": "trading_hours", "enabled": false}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-freq.rules','[{"type": "trading_hours", "enabled": false}, {"type": "trade_frequency", "enabled": true, "max_trades_per_hour": 1}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-zero.rules','[{"type": "position_size", "enabled": true, "max_position_percent": 0}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-second.rules','[{"type": "position_size", "enabled": true, "max_position_percent": 0.5}, {"type": "position_size", "enabled": true, "max_position_percent": 0}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-cap.rules','[{"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-badkey.rules','[{"type": "daily_loss_limit", "enabled": true, "max_loss_pct": 3.0}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-unknown.rules','[{"type": "no_such_rule", "enabled": true}]','rule','2026-12-23 14:10:29');
INSERT INTO "dynamic_config" VALUES('accounts.up-notlist.rules','"[{\"type\": \"position_size\", \"max_position_percent\": 0.05}]"','rule','2026-12-23 14:10:29');
CREATE TABLE dynamic_config_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL,
    old_value  TEXT,
    new_value  TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT DEFAULT (datetime('now'))
);
INSERT INTO "dynamic_config_history" VALUES(1,'accounts.up-live.rules',NULL,'[{"type": "trading_hours", "enabled": false}, {"type": "daily_loss_limit", "enabled": true, "max_daily_loss_percent": 0.05}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(2,'accounts.up-held.rules',NULL,'[{"type": "trading_hours", "enabled": false}, {"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(3,'accounts.up-open.rules',NULL,'[{"type": "trading_hours", "enabled": false}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(4,'accounts.up-freq.rules',NULL,'[{"type": "trading_hours", "enabled": false}, {"type": "trade_frequency", "enabled": true, "max_trades_per_hour": 1}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(5,'accounts.up-zero.rules',NULL,'[{"type": "position_size", "enabled": true, "max_position_percent": 0}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(6,'accounts.up-second.rules',NULL,'[{"type": "position_size", "enabled": true, "max_position_percent": 0.5}, {"type": "position_size", "enabled": true, "max_position_percent": 0}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(7,'accounts.up-cap.rules',NULL,'[{"type": "position_size", "enabled": true, "max_position_percent": 0.1}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(8,'accounts.up-badkey.rules',NULL,'[{"type": "daily_loss_limit", "enabled": true, "max_loss_pct": 3.0}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(9,'accounts.up-unknown.rules',NULL,'[{"type": "no_such_rule", "enabled": true}]','fixture','2026-12-23 14:10:29');
INSERT INTO "dynamic_config_history" VALUES(10,'accounts.up-notlist.rules',NULL,'"[{\"type\": \"position_size\", \"max_position_percent\": 0.05}]"','fixture','2026-12-23 14:10:29');
CREATE TABLE event_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    payload     TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now'))
);
INSERT INTO "event_log" VALUES(1,'43e6e061-db05-4b06-8eee-490f49c78657','OrderValidatedEvent','2026-12-23T14:10:29.305112+00:00','{"event_id": "43e6e061-db05-4b06-8eee-490f49c78657", "timestamp": "2026-12-23T14:10:29.305112+00:00", "account_id": "up-live", "order_id": "o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 50000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(2,'bb782738-d87f-428c-9dfd-048b85787699','OrderApprovedEvent','2026-12-23T14:10:29.305283+00:00','{"event_id": "bb782738-d87f-428c-9dfd-048b85787699", "timestamp": "2026-12-23T14:10:29.305283+00:00", "account_id": "up-live", "order_id": "o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 50000, "order_type": "limit", "stop_price": null, "reserved_amount": "500000.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(3,'72818944-ab55-4ec1-980c-1f00e0bc95f0','OrderSubmittedEvent','2026-12-23T14:10:29.305373+00:00','{"event_id": "72818944-ab55-4ec1-980c-1f00e0bc95f0", "timestamp": "2026-12-23T14:10:29.305373+00:00", "account_id": "up-live", "order_id": "o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-live-1", "symbol": "005930", "side": "buy", "quantity": 10, "order_type": "limit", "price": 50000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(4,'5bb33bd2-390b-4f2b-bb25-eecd72a66ffc','OrderFilledEvent','2026-12-23T14:10:29.306386+00:00','{"event_id": "5bb33bd2-390b-4f2b-bb25-eecd72a66ffc", "timestamp": "2026-12-23T14:10:29.306386+00:00", "account_id": "up-live", "order_id": "o-live-1", "broker_order_id": "B-o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "10.0", "price": 50000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-live-1:10.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(5,'aa3bbbb1-d049-43ec-a239-7d0305807770','NotificationEvent','2026-12-23T14:10:29.306832+00:00','{"event_id": "aa3bbbb1-d049-43ec-a239-7d0305807770", "timestamp": "2026-12-23T14:10:29.306832+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-live`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 10.0\uc8fc @ 50,000\uc6d0\n\ub204\uc801 10\uc8fc \u00b7 \ud3c9\ub2e8\uac00 50,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(6,'a60a2c9e-76d9-4ac9-8f6b-1aadcc2eba01','OrderValidatedEvent','2026-12-23T14:10:29.307048+00:00','{"event_id": "a60a2c9e-76d9-4ac9-8f6b-1aadcc2eba01", "timestamp": "2026-12-23T14:10:29.307048+00:00", "account_id": "up-live", "order_id": "o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": 10, "price": 100000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(7,'19764456-d8f0-4ba4-af4a-86ef49c72ff2','OrderApprovedEvent','2026-12-23T14:10:29.307190+00:00','{"event_id": "19764456-d8f0-4ba4-af4a-86ef49c72ff2", "timestamp": "2026-12-23T14:10:29.307190+00:00", "account_id": "up-live", "order_id": "o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": 10, "price": 100000, "order_type": "limit", "stop_price": null, "reserved_amount": "1000000.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(8,'ffa8778b-28e1-4d62-912b-c7c88cf58167','OrderSubmittedEvent','2026-12-23T14:10:29.307269+00:00','{"event_id": "ffa8778b-28e1-4d62-912b-c7c88cf58167", "timestamp": "2026-12-23T14:10:29.307269+00:00", "account_id": "up-live", "order_id": "o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-live-2", "symbol": "000660", "side": "buy", "quantity": 10, "order_type": "limit", "price": 100000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(9,'861480ad-1e30-4d05-9481-13356a282c06','OrderFilledEvent','2026-12-23T14:10:29.308137+00:00','{"event_id": "861480ad-1e30-4d05-9481-13356a282c06", "timestamp": "2026-12-23T14:10:29.308137+00:00", "account_id": "up-live", "order_id": "o-live-2", "broker_order_id": "B-o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": "10.0", "price": 100000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-live-2:10.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(10,'05ce98f1-f521-4eec-8075-edc7dc9053f4','NotificationEvent','2026-12-23T14:10:29.308593+00:00','{"event_id": "05ce98f1-f521-4eec-8075-edc7dc9053f4", "timestamp": "2026-12-23T14:10:29.308593+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-live`\n\uc885\ubaa9: `000660`\n\ub9e4\uc218 10.0\uc8fc @ 100,000\uc6d0\n\ub204\uc801 10\uc8fc \u00b7 \ud3c9\ub2e8\uac00 100,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(11,'a5b95ec7-f6cd-4eee-b883-1e3a979c2c04','OrderValidatedEvent','2026-12-23T14:10:29.308803+00:00','{"event_id": "a5b95ec7-f6cd-4eee-b883-1e3a979c2c04", "timestamp": "2026-12-23T14:10:29.308803+00:00", "account_id": "up-live", "order_id": "o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": 10, "price": 40000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(12,'17268a7c-1ad7-4d83-9ad8-7fdf800a37c1','OrderApprovedEvent','2026-12-23T14:10:29.308881+00:00','{"event_id": "17268a7c-1ad7-4d83-9ad8-7fdf800a37c1", "timestamp": "2026-12-23T14:10:29.308881+00:00", "account_id": "up-live", "order_id": "o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": 10, "price": 40000, "order_type": "limit", "stop_price": null, "reserved_amount": "0.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(13,'a8e06e5a-d5b1-4474-af41-65dbde97d735','OrderSubmittedEvent','2026-12-23T14:10:29.308961+00:00','{"event_id": "a8e06e5a-d5b1-4474-af41-65dbde97d735", "timestamp": "2026-12-23T14:10:29.308961+00:00", "account_id": "up-live", "order_id": "o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-live-3", "symbol": "000660", "side": "sell", "quantity": 10, "order_type": "limit", "price": 40000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(14,'36df8b8f-6257-4743-8b6e-55754f52739d','OrderFilledEvent','2026-12-23T14:10:29.309813+00:00','{"event_id": "36df8b8f-6257-4743-8b6e-55754f52739d", "timestamp": "2026-12-23T14:10:29.309813+00:00", "account_id": "up-live", "order_id": "o-live-3", "broker_order_id": "B-o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": "10.0", "price": 40000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-live-3:10.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(15,'5e420821-bd28-475a-80b8-7f50a43bb663','NotificationEvent','2026-12-23T14:10:29.310158+00:00','{"event_id": "5e420821-bd28-475a-80b8-7f50a43bb663", "timestamp": "2026-12-23T14:10:29.310158+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\ub3c4)", "message": "\ubd07 `b-live`\n\uc885\ubaa9: `000660`\n\ub9e4\ub3c4 10.0\uc8fc @ 40,000\uc6d0\n\uc794\uc5ec 0\uc8fc \u00b7 \ud3c9\ub2e8\uac00 0\uc6d0\n\uc2e4\ud604 \uc190\uc775 -600,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(16,'69f5d9cf-c7ce-4c01-b996-4f529b726869','OrderValidatedEvent','2026-12-23T14:10:29.310361+00:00','{"event_id": "69f5d9cf-c7ce-4c01-b996-4f529b726869", "timestamp": "2026-12-23T14:10:29.310361+00:00", "account_id": "up-held", "order_id": "o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 8, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(17,'4ce58f57-021d-453b-a69b-d740993a41bc','OrderApprovedEvent','2026-12-23T14:10:29.310497+00:00','{"event_id": "4ce58f57-021d-453b-a69b-d740993a41bc", "timestamp": "2026-12-23T14:10:29.310497+00:00", "account_id": "up-held", "order_id": "o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 8, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "80000.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(18,'0bf22b09-f174-4024-bb46-b17a288fd0e6','OrderSubmittedEvent','2026-12-23T14:10:29.310585+00:00','{"event_id": "0bf22b09-f174-4024-bb46-b17a288fd0e6", "timestamp": "2026-12-23T14:10:29.310585+00:00", "account_id": "up-held", "order_id": "o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-held", "symbol": "005930", "side": "buy", "quantity": 8, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(19,'81226da3-3698-49fc-9945-259d9a63af0f','OrderFilledEvent','2026-12-23T14:10:29.311438+00:00','{"event_id": "81226da3-3698-49fc-9945-259d9a63af0f", "timestamp": "2026-12-23T14:10:29.311438+00:00", "account_id": "up-held", "order_id": "o-held", "broker_order_id": "B-o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "8.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-held:8.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(20,'1d639770-7f3c-4ae2-a1b4-cfe70cecf6e7','NotificationEvent','2026-12-23T14:10:29.311855+00:00','{"event_id": "1d639770-7f3c-4ae2-a1b4-cfe70cecf6e7", "timestamp": "2026-12-23T14:10:29.311855+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-held`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 8.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 8\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(21,'cf412aa2-7fbc-4e46-ad01-ccc14ad799a4','OrderValidatedEvent','2026-12-23T14:10:29.312059+00:00','{"event_id": "cf412aa2-7fbc-4e46-ad01-ccc14ad799a4", "timestamp": "2026-12-23T14:10:29.312059+00:00", "account_id": "up-freq", "order_id": "o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 1, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(22,'09f40ecf-867c-4694-a3e0-721e7d6459c0','OrderApprovedEvent','2026-12-23T14:10:29.312196+00:00','{"event_id": "09f40ecf-867c-4694-a3e0-721e7d6459c0", "timestamp": "2026-12-23T14:10:29.312196+00:00", "account_id": "up-freq", "order_id": "o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 1, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "10000.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(23,'4a157c6a-dc74-4b8f-b35d-53a0792b0089','OrderSubmittedEvent','2026-12-23T14:10:29.312276+00:00','{"event_id": "4a157c6a-dc74-4b8f-b35d-53a0792b0089", "timestamp": "2026-12-23T14:10:29.312276+00:00", "account_id": "up-freq", "order_id": "o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-freq", "symbol": "005930", "side": "buy", "quantity": 1, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(24,'55dd67f1-b96c-49c6-b38e-8be9d108d03e','OrderFilledEvent','2026-12-23T14:10:29.313117+00:00','{"event_id": "55dd67f1-b96c-49c6-b38e-8be9d108d03e", "timestamp": "2026-12-23T14:10:29.313117+00:00", "account_id": "up-freq", "order_id": "o-freq", "broker_order_id": "B-o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "1.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-freq:1.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(25,'98a0fca4-9596-4953-a3f3-a341a8fa1ea9','NotificationEvent','2026-12-23T14:10:29.313534+00:00','{"event_id": "98a0fca4-9596-4953-a3f3-a341a8fa1ea9", "timestamp": "2026-12-23T14:10:29.313534+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-freq`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 1.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 1\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(26,'83798371-d643-4dbd-97eb-e704484b241a','OrderValidatedEvent','2026-12-23T14:10:29.313744+00:00','{"event_id": "83798371-d643-4dbd-97eb-e704484b241a", "timestamp": "2026-12-23T14:10:29.313744+00:00", "account_id": "up-open", "order_id": "o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(27,'6d4d0ab2-c08d-42c5-a8a4-a7bd3af28023','OrderApprovedEvent','2026-12-23T14:10:29.313879+00:00','{"event_id": "6d4d0ab2-c08d-42c5-a8a4-a7bd3af28023", "timestamp": "2026-12-23T14:10:29.313879+00:00", "account_id": "up-open", "order_id": "o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "100000.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(28,'44f5ecf3-4385-42b0-9b19-d099002e0790','OrderSubmittedEvent','2026-12-23T14:10:29.313956+00:00','{"event_id": "44f5ecf3-4385-42b0-9b19-d099002e0790", "timestamp": "2026-12-23T14:10:29.313956+00:00", "account_id": "up-open", "order_id": "o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-open", "symbol": "005930", "side": "buy", "quantity": 10, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(29,'451c8faf-e6a3-494b-8050-5ee6a29ba303','OrderFilledEvent','2026-12-23T14:10:29.314797+00:00','{"event_id": "451c8faf-e6a3-494b-8050-5ee6a29ba303", "timestamp": "2026-12-23T14:10:29.314797+00:00", "account_id": "up-open", "order_id": "o-open", "broker_order_id": "B-o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "4.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-open:4.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(30,'cc26a590-d5d3-4ce0-aa20-95032bb52607','NotificationEvent','2026-12-23T14:10:29.315212+00:00','{"event_id": "cc26a590-d5d3-4ce0-aa20-95032bb52607", "timestamp": "2026-12-23T14:10:29.315212+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-open`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 4.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 4\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(31,'8a20aac5-ffcb-4b17-99da-2a05f5335585','OrderValidatedEvent','2026-12-23T14:10:29.315413+00:00','{"event_id": "8a20aac5-ffcb-4b17-99da-2a05f5335585", "timestamp": "2026-12-23T14:10:29.315413+00:00", "account_id": "up-open", "order_id": "o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reason": "", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(32,'2f4bb4aa-1933-44ad-bad7-1069473a2e3c','OrderApprovedEvent','2026-12-23T14:10:29.315549+00:00','{"event_id": "2f4bb4aa-1933-44ad-bad7-1069473a2e3c", "timestamp": "2026-12-23T14:10:29.315549+00:00", "account_id": "up-open", "order_id": "o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10, "price": 10000, "order_type": "limit", "stop_price": null, "reserved_amount": "100000.0", "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(33,'d7f9c4e9-1847-4a54-a4ae-f158f53693c1','OrderSubmittedEvent','2026-12-23T14:10:29.315625+00:00','{"event_id": "d7f9c4e9-1847-4a54-a4ae-f158f53693c1", "timestamp": "2026-12-23T14:10:29.315625+00:00", "account_id": "up-open", "order_id": "o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "broker_order_id": "B-o-stopped", "symbol": "005930", "side": "buy", "quantity": 10, "order_type": "limit", "price": 10000, "exchange": "KRX"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(34,'b15037ce-a90f-4089-88e9-c150cf895af4','OrderFilledEvent','2026-12-23T14:10:29.316496+00:00','{"event_id": "b15037ce-a90f-4089-88e9-c150cf895af4", "timestamp": "2026-12-23T14:10:29.316496+00:00", "account_id": "up-open", "order_id": "o-stopped", "broker_order_id": "B-o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": "4.0", "price": 10000, "requested_quantity": "0.0", "remaining_quantity": "0.0", "commission": "0.0", "order_type": "limit", "reason": "", "exchange": "KRX", "fill_dedup_key": "o-stopped:4.0"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(35,'bd0b4238-fa80-4113-bfe4-1063b8069e57','NotificationEvent','2026-12-23T14:10:29.316956+00:00','{"event_id": "bd0b4238-fa80-4113-bfe4-1063b8069e57", "timestamp": "2026-12-23T14:10:29.316956+00:00", "level": "info", "title": "\uccb4\uacb0 \uc644\ub8cc (\ub9e4\uc218)", "message": "\ubd07 `b-stopped`\n\uc885\ubaa9: `005930`\n\ub9e4\uc218 4.0\uc8fc @ 10,000\uc6d0\n\ub204\uc801 4\uc8fc \u00b7 \ud3c9\ub2e8\uac00 10,000\uc6d0", "category": "trade", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(36,'5554577f-6dd5-4a4e-97b5-637865bda976','BotStoppedEvent','2026-12-23T14:10:29.317162+00:00','{"event_id": "5554577f-6dd5-4a4e-97b5-637865bda976", "timestamp": "2026-12-23T14:10:29.317162+00:00", "account_id": "up-open", "bot_id": "b-stopped"}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(37,'a6a27af8-e0a9-453f-9b21-19b672727264','NotificationEvent','2026-12-23T14:10:29.317375+00:00','{"event_id": "a6a27af8-e0a9-453f-9b21-19b672727264", "timestamp": "2026-12-23T14:10:29.317375+00:00", "level": "info", "title": "\ubd07 \uc911\uc9c0", "message": "\ubd07 `b-stopped` \uc911\uc9c0 \uc644\ub8cc", "category": "bot", "buttons": null}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(38,'999ec893-dcb4-4c7f-8bf7-a0a04d8c84fa','ConfigChangedEvent','2026-12-23T14:10:29.317752+00:00','{"event_id": "999ec893-dcb4-4c7f-8bf7-a0a04d8c84fa", "timestamp": "2026-12-23T14:10:29.317752+00:00", "category": "rule", "key": "accounts.up-live.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}, {\"type\": \"daily_loss_limit\", \"enabled\": true, \"max_daily_loss_percent\": 0.05}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(39,'746f8998-0cca-48e8-9ef5-d60645089dd0','ConfigChangedEvent','2026-12-23T14:10:29.318104+00:00','{"event_id": "746f8998-0cca-48e8-9ef5-d60645089dd0", "timestamp": "2026-12-23T14:10:29.318104+00:00", "category": "rule", "key": "accounts.up-held.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}, {\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0.1}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(40,'fd9db65c-717c-41a0-8163-4229b0bd50bb','ConfigChangedEvent','2026-12-23T14:10:29.318432+00:00','{"event_id": "fd9db65c-717c-41a0-8163-4229b0bd50bb", "timestamp": "2026-12-23T14:10:29.318432+00:00", "category": "rule", "key": "accounts.up-open.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(41,'811eb99d-0d14-4e3d-8994-4da04e210a69','ConfigChangedEvent','2026-12-23T14:10:29.318736+00:00','{"event_id": "811eb99d-0d14-4e3d-8994-4da04e210a69", "timestamp": "2026-12-23T14:10:29.318736+00:00", "category": "rule", "key": "accounts.up-freq.rules", "old_value": "", "new_value": "[{\"type\": \"trading_hours\", \"enabled\": false}, {\"type\": \"trade_frequency\", \"enabled\": true, \"max_trades_per_hour\": 1}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(42,'1cf080ea-19ca-4975-89a5-92a4d0d08a70','ConfigChangedEvent','2026-12-23T14:10:29.319040+00:00','{"event_id": "1cf080ea-19ca-4975-89a5-92a4d0d08a70", "timestamp": "2026-12-23T14:10:29.319040+00:00", "category": "rule", "key": "accounts.up-zero.rules", "old_value": "", "new_value": "[{\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(43,'d70f1cfe-07eb-4d29-bebf-6ebba92a7b9d','ConfigChangedEvent','2026-12-23T14:10:29.319351+00:00','{"event_id": "d70f1cfe-07eb-4d29-bebf-6ebba92a7b9d", "timestamp": "2026-12-23T14:10:29.319351+00:00", "category": "rule", "key": "accounts.up-second.rules", "old_value": "", "new_value": "[{\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0.5}, {\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(44,'cc8797ca-f900-4b96-ad8a-5722d46e77bf','ConfigChangedEvent','2026-12-23T14:10:29.319655+00:00','{"event_id": "cc8797ca-f900-4b96-ad8a-5722d46e77bf", "timestamp": "2026-12-23T14:10:29.319655+00:00", "category": "rule", "key": "accounts.up-cap.rules", "old_value": "", "new_value": "[{\"type\": \"position_size\", \"enabled\": true, \"max_position_percent\": 0.1}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(45,'b2eeb6a2-cf2f-45be-b954-44b8b359358f','ConfigChangedEvent','2026-12-23T14:10:29.319962+00:00','{"event_id": "b2eeb6a2-cf2f-45be-b954-44b8b359358f", "timestamp": "2026-12-23T14:10:29.319962+00:00", "category": "rule", "key": "accounts.up-badkey.rules", "old_value": "", "new_value": "[{\"type\": \"daily_loss_limit\", \"enabled\": true, \"max_loss_pct\": 3.0}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(46,'499feb81-376f-47ab-b9a1-bf21faad9e88','ConfigChangedEvent','2026-12-23T14:10:29.320298+00:00','{"event_id": "499feb81-376f-47ab-b9a1-bf21faad9e88", "timestamp": "2026-12-23T14:10:29.320298+00:00", "category": "rule", "key": "accounts.up-unknown.rules", "old_value": "", "new_value": "[{\"type\": \"no_such_rule\", \"enabled\": true}]", "changed_by": ""}','2026-12-23 14:10:29');
INSERT INTO "event_log" VALUES(47,'c89c5ad1-fffa-4ec9-8952-43315dd37cf6','ConfigChangedEvent','2026-12-23T14:10:29.320635+00:00','{"event_id": "c89c5ad1-fffa-4ec9-8952-43315dd37cf6", "timestamp": "2026-12-23T14:10:29.320635+00:00", "category": "rule", "key": "accounts.up-notlist.rules", "old_value": "", "new_value": "\"[{\\\"type\\\": \\\"position_size\\\", \\\"max_position_percent\\\": 0.05}]\"", "changed_by": ""}','2026-12-23 14:10:29');
CREATE TABLE fill_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fill_dedup_key  TEXT NOT NULL UNIQUE,
    payload         TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    published       INTEGER NOT NULL DEFAULT 0,
    published_at    TEXT
);
INSERT INTO "fill_outbox" VALUES(1,'o-live-1:10.0','{"account_id": "up-live", "order_id": "o-live-1", "broker_order_id": "B-o-live-1", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 10.0, "price": 50000, "order_type": "limit", "fill_dedup_key": "o-live-1:10.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
INSERT INTO "fill_outbox" VALUES(2,'o-live-2:10.0','{"account_id": "up-live", "order_id": "o-live-2", "broker_order_id": "B-o-live-2", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "buy", "quantity": 10.0, "price": 100000, "order_type": "limit", "fill_dedup_key": "o-live-2:10.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
INSERT INTO "fill_outbox" VALUES(3,'o-live-3:10.0','{"account_id": "up-live", "order_id": "o-live-3", "broker_order_id": "B-o-live-3", "bot_id": "b-live", "strategy_id": "probe_v1.0.0", "symbol": "000660", "side": "sell", "quantity": 10.0, "price": 40000, "order_type": "limit", "fill_dedup_key": "o-live-3:10.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
INSERT INTO "fill_outbox" VALUES(4,'o-held:8.0','{"account_id": "up-held", "order_id": "o-held", "broker_order_id": "B-o-held", "bot_id": "b-held", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 8.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-held:8.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
INSERT INTO "fill_outbox" VALUES(5,'o-freq:1.0','{"account_id": "up-freq", "order_id": "o-freq", "broker_order_id": "B-o-freq", "bot_id": "b-freq", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 1.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-freq:1.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
INSERT INTO "fill_outbox" VALUES(6,'o-open:4.0','{"account_id": "up-open", "order_id": "o-open", "broker_order_id": "B-o-open", "bot_id": "b-open", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 4.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-open:4.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
INSERT INTO "fill_outbox" VALUES(7,'o-stopped:4.0','{"account_id": "up-open", "order_id": "o-stopped", "broker_order_id": "B-o-stopped", "bot_id": "b-stopped", "strategy_id": "probe_v1.0.0", "symbol": "005930", "side": "buy", "quantity": 4.0, "price": 10000, "order_type": "limit", "fill_dedup_key": "o-stopped:4.0"}','2026-12-23 14:10:29',1,'2026-12-23 14:10:29');
CREATE TABLE instruments (
    symbol           TEXT NOT NULL,
    exchange         TEXT NOT NULL,
    name             TEXT DEFAULT '',
    name_en          TEXT DEFAULT '',
    instrument_type  TEXT DEFAULT '',
    logo_url         TEXT DEFAULT '',
    listed           INTEGER DEFAULT 1,
    updated_at       TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (symbol, exchange)
);
CREATE TABLE members (
    member_id          TEXT PRIMARY KEY,
    type               TEXT NOT NULL,
    role               TEXT NOT NULL DEFAULT 'default',
    org                TEXT NOT NULL DEFAULT 'default',
    name               TEXT NOT NULL DEFAULT '',
    emoji              TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'active',
    scopes             TEXT NOT NULL DEFAULT '[]',
    token_hash         TEXT DEFAULT '',
    password_hash      TEXT DEFAULT '',
    recovery_key_hash  TEXT DEFAULT '',
    created_at         TEXT DEFAULT (datetime('now')),
    created_by         TEXT DEFAULT '',
    last_active_at     TEXT DEFAULT '',
    suspended_at       TEXT DEFAULT '',
    revoked_at         TEXT DEFAULT '',
    token_expires_at   TEXT DEFAULT ''
);
INSERT INTO "members" VALUES('owner','human','master','default','Owner','🐧','active','[]','533a1ddd0c76f3e9a5e1b0e232bb0290c642419b4093eaa2316870061ffdce78','41c7a90d236e65523b0a9b459dbe4524640afa728b540625d3c2540237797629:e61b2418911fae21e79024c6866bfef390732ecc9d820fea015f4878859aa662','5359f6087d3003eaa2943f7961b39e83504bbebf48b597166abdfe9484926d21:ae3803faff67598ef4f3eff403279f5150a6ede4a403e1842bbf749e49c54a3c','2026-12-23 14:10:29','system','','','','2027-03-23 14:10:29');
CREATE TABLE order_tracker (
    order_id            TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL,
    bot_id              TEXT NOT NULL,
    strategy_id         TEXT NOT NULL,
    broker_order_id     TEXT NOT NULL,
    symbol              TEXT NOT NULL,
    side                TEXT NOT NULL,
    order_type          TEXT NOT NULL DEFAULT '',
    ordered_qty         REAL NOT NULL DEFAULT 0.0,
    order_price         REAL,
    recorded_filled_qty REAL NOT NULL DEFAULT 0.0,
    avg_fill_price      REAL NOT NULL DEFAULT 0.0,
    status              TEXT NOT NULL DEFAULT 'open',
    submitted_at        TEXT,
    submitted_date      TEXT NOT NULL,
    last_polled_at      TEXT,
    terminal_at         TEXT
);
INSERT INTO "order_tracker" VALUES('o-live-1','up-live','b-live','probe_v1.0.0','B-o-live-1','005930','buy','limit',10.0,50000.0,10.0,50000.0,'filled','2026-12-23T14:10:29.305373+00:00','20261223','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "order_tracker" VALUES('o-live-2','up-live','b-live','probe_v1.0.0','B-o-live-2','000660','buy','limit',10.0,100000.0,10.0,100000.0,'filled','2026-12-23T14:10:29.307269+00:00','20261223','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "order_tracker" VALUES('o-live-3','up-live','b-live','probe_v1.0.0','B-o-live-3','000660','sell','limit',10.0,40000.0,10.0,40000.0,'filled','2026-12-23T14:10:29.308961+00:00','20261223','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "order_tracker" VALUES('o-held','up-held','b-held','probe_v1.0.0','B-o-held','005930','buy','limit',8.0,10000.0,8.0,10000.0,'filled','2026-12-23T14:10:29.310585+00:00','20261223','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "order_tracker" VALUES('o-freq','up-freq','b-freq','probe_v1.0.0','B-o-freq','005930','buy','limit',1.0,10000.0,1.0,10000.0,'filled','2026-12-23T14:10:29.312276+00:00','20261223','2026-12-23 14:10:29','2026-12-23 14:10:29');
INSERT INTO "order_tracker" VALUES('o-open','up-open','b-open','probe_v1.0.0','B-o-open','005930','buy','limit',10.0,10000.0,4.0,10000.0,'partially_filled','2026-12-23T14:10:29.313956+00:00','20261223','2026-12-23 14:10:29',NULL);
INSERT INTO "order_tracker" VALUES('o-stopped','up-open','b-stopped','probe_v1.0.0','B-o-stopped','005930','buy','limit',10.0,10000.0,4.0,10000.0,'partially_filled','2026-12-23T14:10:29.315625+00:00','20261223','2026-12-23 14:10:29',NULL);
CREATE TABLE position_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id         TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    action         TEXT NOT NULL,
    quantity       REAL NOT NULL,
    price          REAL NOT NULL,
    pnl            REAL DEFAULT 0.0,
    timestamp      TEXT,
    created_at     TEXT DEFAULT (datetime('now')),
    account_id     TEXT NOT NULL,
    exchange       TEXT DEFAULT 'KRX',
    trade_id       TEXT
);
INSERT INTO "position_history" VALUES(1,'b-live','005930','buy',10.0,50000.0,0.0,'2026-12-23T14:10:29.305956+00:00','2026-12-23 14:10:29','up-live','KRX','5cac3a2a-4458-470a-ac32-abbf4f378405');
INSERT INTO "position_history" VALUES(2,'b-live','000660','buy',10.0,100000.0,0.0,'2026-12-23T14:10:29.307767+00:00','2026-12-23 14:10:29','up-live','KRX','b039ce89-2fa5-4add-bfed-56b5d1f6bd8a');
INSERT INTO "position_history" VALUES(3,'b-live','000660','sell',10.0,40000.0,-600000.0,'2026-12-23T14:10:29.309450+00:00','2026-12-23 14:10:29','up-live','KRX','5e756b6f-aab5-403e-be51-219ed91bbd29');
INSERT INTO "position_history" VALUES(4,'b-held','005930','buy',8.0,10000.0,0.0,'2026-12-23T14:10:29.311075+00:00','2026-12-23 14:10:29','up-held','KRX','dc84eff7-237a-4ad2-8817-c5670776d0be');
INSERT INTO "position_history" VALUES(5,'b-freq','005930','buy',1.0,10000.0,0.0,'2026-12-23T14:10:29.312760+00:00','2026-12-23 14:10:29','up-freq','KRX','936bb717-a76d-4387-bb24-c66b56019269');
INSERT INTO "position_history" VALUES(6,'b-open','005930','buy',4.0,10000.0,0.0,'2026-12-23T14:10:29.314439+00:00','2026-12-23 14:10:29','up-open','KRX','a1e53274-a102-4488-9935-cbc105268bf4');
INSERT INTO "position_history" VALUES(7,'b-stopped','005930','buy',4.0,10000.0,0.0,'2026-12-23T14:10:29.316122+00:00','2026-12-23 14:10:29','up-open','KRX','a3ae3db7-c1f7-4462-abcd-7e8b97b218ff');
CREATE TABLE positions (
    bot_id           TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    quantity         REAL NOT NULL DEFAULT 0,
    avg_entry_price  REAL NOT NULL DEFAULT 0.0,
    realized_pnl     REAL NOT NULL DEFAULT 0.0,
    updated_at       TEXT DEFAULT (datetime('now')),
    account_id       TEXT NOT NULL,
    PRIMARY KEY (account_id, bot_id, symbol)
);
INSERT INTO "positions" VALUES('b-live','005930',10.0,50000.0,0.0,'2026-12-23 14:10:29','up-live');
INSERT INTO "positions" VALUES('b-live','000660',0.0,0.0,-600000.0,'2026-12-23 14:10:29','up-live');
INSERT INTO "positions" VALUES('b-held','005930',8.0,10000.0,0.0,'2026-12-23 14:10:29','up-held');
INSERT INTO "positions" VALUES('b-freq','005930',1.0,10000.0,0.0,'2026-12-23 14:10:29','up-freq');
INSERT INTO "positions" VALUES('b-open','005930',4.0,10000.0,0.0,'2026-12-23 14:10:29','up-open');
INSERT INTO "positions" VALUES('b-stopped','005930',4.0,10000.0,0.0,'2026-12-23 14:10:29','up-open');
CREATE TABLE schema_version (  seq INTEGER PRIMARY KEY,  version TEXT NOT NULL,  applied_at TEXT NOT NULL DEFAULT (datetime('now')));
INSERT INTO "schema_version" VALUES(1,'0.7.0','2026-12-23 14:10:29');
INSERT INTO "schema_version" VALUES(2,'0.7.0','2026-12-23 14:10:29');
INSERT INTO "schema_version" VALUES(3,'0.8.0','2026-12-23 14:10:29');
INSERT INTO "schema_version" VALUES(4,'0.8.0','2026-12-23 14:10:29');
INSERT INTO "schema_version" VALUES(5,'0.10.1','2026-12-23 14:10:29');
INSERT INTO "schema_version" VALUES(6,'0.11.0','2026-12-23 14:10:29');
CREATE TABLE signal_keys (
    key_id       TEXT PRIMARY KEY,
    bot_id       TEXT NOT NULL UNIQUE,
    created_at   TEXT DEFAULT (datetime('now'))
);
CREATE TABLE strategies (
    strategy_id          TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    version              TEXT NOT NULL,
    filepath             TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'registered',
    registered_at        TEXT NOT NULL,
    description          TEXT DEFAULT '',
    author_name          TEXT DEFAULT 'agent',
    author_id            TEXT DEFAULT 'agent',
    validation_warnings  TEXT DEFAULT '[]',
    rationale            TEXT DEFAULT '',
    risks                TEXT DEFAULT '[]'
);
INSERT INTO "strategies" VALUES('probe_v1.0.0','probe','1.0.0','@ROOT@/probe.py','registered','2026-12-23T14:10:29.295944+00:00','upgrade probe','agent','agent','[]','','[]');
CREATE TABLE trades (
    trade_id       TEXT PRIMARY KEY,
    bot_id         TEXT NOT NULL,
    strategy_id    TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    side           TEXT NOT NULL,
    quantity       REAL NOT NULL,
    price          REAL NOT NULL,
    status         TEXT NOT NULL,
    order_type     TEXT DEFAULT '',
    reason         TEXT DEFAULT '',
    commission     REAL DEFAULT 0.0,
    timestamp      TEXT,
    order_id       TEXT,
    created_at     TEXT DEFAULT (datetime('now')),
    account_id     TEXT NOT NULL,
    currency       TEXT DEFAULT 'KRW',
    exchange       TEXT DEFAULT 'KRX'
);
INSERT INTO "trades" VALUES('5cac3a2a-4458-470a-ac32-abbf4f378405','b-live','probe_v1.0.0','005930','buy',10.0,50000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.305956+00:00','o-live-1','2026-12-23 14:10:29','up-live','KRW','KRX');
INSERT INTO "trades" VALUES('b039ce89-2fa5-4add-bfed-56b5d1f6bd8a','b-live','probe_v1.0.0','000660','buy',10.0,100000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.307767+00:00','o-live-2','2026-12-23 14:10:29','up-live','KRW','KRX');
INSERT INTO "trades" VALUES('5e756b6f-aab5-403e-be51-219ed91bbd29','b-live','probe_v1.0.0','000660','sell',10.0,40000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.309450+00:00','o-live-3','2026-12-23 14:10:29','up-live','KRW','KRX');
INSERT INTO "trades" VALUES('dc84eff7-237a-4ad2-8817-c5670776d0be','b-held','probe_v1.0.0','005930','buy',8.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.311075+00:00','o-held','2026-12-23 14:10:29','up-held','KRW','KRX');
INSERT INTO "trades" VALUES('936bb717-a76d-4387-bb24-c66b56019269','b-freq','probe_v1.0.0','005930','buy',1.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.312760+00:00','o-freq','2026-12-23 14:10:29','up-freq','KRW','KRX');
INSERT INTO "trades" VALUES('a1e53274-a102-4488-9935-cbc105268bf4','b-open','probe_v1.0.0','005930','buy',4.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.314439+00:00','o-open','2026-12-23 14:10:29','up-open','KRW','KRX');
INSERT INTO "trades" VALUES('a3ae3db7-c1f7-4462-abcd-7e8b97b218ff','b-stopped','probe_v1.0.0','005930','buy',4.0,10000.0,'filled','limit','',0.0,'2026-12-23T14:10:29.316122+00:00','o-stopped','2026-12-23 14:10:29','up-open','KRW','KRX');
CREATE TABLE treasury_daily_snapshots (
    account_id           TEXT    NOT NULL,
    snapshot_date        TEXT    NOT NULL,
    total_asset          REAL    NOT NULL DEFAULT 0,
    ante_eval_amount     REAL    NOT NULL DEFAULT 0,
    ante_purchase_amount REAL    NOT NULL DEFAULT 0,
    unallocated          REAL    NOT NULL DEFAULT 0,
    account_balance      REAL    NOT NULL DEFAULT 0,
    total_allocated      REAL    NOT NULL DEFAULT 0,
    bot_count            INTEGER NOT NULL DEFAULT 0,
    daily_pnl            REAL    DEFAULT 0.0,
    daily_return         REAL    DEFAULT 0.0,
    net_trade_amount     REAL    DEFAULT 0.0,
    unrealized_pnl       REAL    DEFAULT 0.0,
    created_at           TEXT    DEFAULT (datetime('now')),
    PRIMARY KEY (account_id, snapshot_date)
);
INSERT INTO "treasury_daily_snapshots" VALUES('up-live','2026-12-22',6000000.0,0.0,0.0,6000000.0,10000000.0,4000000.0,1,0.0,0.0,0.0,0.0,'2026-12-23 14:10:29');
CREATE TABLE treasury_fill_dedup (
    fill_dedup_key TEXT PRIMARY KEY,
    bot_id         TEXT,
    account_id     TEXT,
    processed_at   TEXT DEFAULT (datetime('now'))
);
INSERT INTO "treasury_fill_dedup" VALUES('o-live-1:10.0','b-live','up-live','2026-12-23 14:10:29');
INSERT INTO "treasury_fill_dedup" VALUES('o-live-2:10.0','b-live','up-live','2026-12-23 14:10:29');
INSERT INTO "treasury_fill_dedup" VALUES('o-live-3:10.0','b-live','up-live','2026-12-23 14:10:29');
INSERT INTO "treasury_fill_dedup" VALUES('o-held:8.0','b-held','up-held','2026-12-23 14:10:29');
INSERT INTO "treasury_fill_dedup" VALUES('o-freq:1.0','b-freq','up-freq','2026-12-23 14:10:29');
INSERT INTO "treasury_fill_dedup" VALUES('o-open:4.0','b-open','up-open','2026-12-23 14:10:29');
INSERT INTO "treasury_fill_dedup" VALUES('o-stopped:4.0','b-stopped','up-open','2026-12-23 14:10:29');
CREATE TABLE treasury_state (
    account_id         TEXT PRIMARY KEY,
    account_balance    REAL NOT NULL DEFAULT 0,
    purchasable_amount REAL NOT NULL DEFAULT 0,
    total_evaluation   REAL NOT NULL DEFAULT 0,
    currency           TEXT NOT NULL DEFAULT 'KRW',
    last_synced_at     TEXT
, purchase_amount REAL NOT NULL DEFAULT 0, eval_amount REAL NOT NULL DEFAULT 0, total_profit_loss REAL NOT NULL DEFAULT 0, external_purchase_amount REAL NOT NULL DEFAULT 0, external_eval_amount REAL NOT NULL DEFAULT 0);
INSERT INTO "treasury_state" VALUES('up-live',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-held',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-freq',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-open',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-zero',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-second',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-badkey',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
INSERT INTO "treasury_state" VALUES('up-cap',10000000.0,0.0,0.0,'KRW',NULL,0.0,0.0,0.0,0.0,0.0);
CREATE TABLE treasury_transactions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_id           TEXT,
    account_id       TEXT NOT NULL,
    transaction_type TEXT NOT NULL,
    amount           REAL NOT NULL,
    description      TEXT DEFAULT '',
    created_at       TEXT DEFAULT (datetime('now'))
);
INSERT INTO "treasury_transactions" VALUES(1,'b-live','up-live','allocate',4000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(2,'b-held','up-held','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(3,'b-freq','up-freq','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(4,'b-open','up-open','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(5,'b-zero','up-zero','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(6,'b-second','up-second','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(7,'b-badkey','up-badkey','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(8,'b-cap','up-cap','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(9,'b-stopped','up-open','allocate',1000000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(10,'b-reused','up-cap','allocate',500000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(11,'b-reused','up-cap','release',500000.0,'봇 삭제에 의한 예산 전액 환수','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(12,'b-reused','up-cap','allocate',700000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(13,'b-gone','up-cap','allocate',300000.0,'','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(14,'b-gone','up-cap','release',300000.0,'봇 삭제에 의한 예산 전액 환수','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(15,'b-live','up-live','fill',500000.0,'buy 005930 10.0 @ 50,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(16,'b-live','up-live','fill',1000000.0,'buy 000660 10.0 @ 100,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(17,'b-live','up-live','fill',400000.0,'sell 000660 10.0 @ 40,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(18,'b-held','up-held','fill',80000.0,'buy 005930 8.0 @ 10,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(19,'b-freq','up-freq','fill',10000.0,'buy 005930 1.0 @ 10,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(20,'b-open','up-open','fill',40000.0,'buy 005930 4.0 @ 10,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(21,'b-stopped','up-open','fill',40000.0,'buy 005930 4.0 @ 10,000','2026-12-23 14:10:29');
INSERT INTO "treasury_transactions" VALUES(22,'b-stopped','up-open','bot_stopped_release',60000.0,'1건 예약 해제','2026-12-23 14:10:29');
CREATE INDEX idx_members_type ON members(type);
CREATE INDEX idx_members_status ON members(status);
CREATE INDEX idx_members_org ON members(org);
CREATE INDEX idx_event_log_type
    ON event_log(event_type);
CREATE INDEX idx_event_log_timestamp
    ON event_log(timestamp);
CREATE INDEX idx_config_history_key ON dynamic_config_history(key);
CREATE INDEX idx_config_history_changed_at
    ON dynamic_config_history(changed_at);
CREATE INDEX idx_audit_member ON audit_log(member_id);
CREATE INDEX idx_audit_action ON audit_log(action);
CREATE INDEX idx_audit_created ON audit_log(created_at);
CREATE INDEX idx_instruments_name ON instruments(name);
CREATE INDEX idx_position_history_bot
    ON position_history(bot_id, timestamp);
CREATE INDEX idx_position_history_account
    ON position_history(account_id, bot_id, timestamp);
CREATE INDEX idx_trades_account ON trades(account_id, timestamp);
CREATE INDEX idx_trades_bot ON trades(bot_id, timestamp);
CREATE INDEX idx_trades_strategy ON trades(strategy_id, timestamp);
CREATE INDEX idx_trades_symbol ON trades(symbol, timestamp);
CREATE INDEX idx_trades_status ON trades(status);
CREATE UNIQUE INDEX idx_order_tracker_broker
    ON order_tracker(account_id, broker_order_id, submitted_date);
CREATE INDEX idx_order_tracker_open
    ON order_tracker(account_id, status);
CREATE INDEX idx_fill_outbox_unpublished
    ON fill_outbox(published, id);
CREATE INDEX idx_bot_budgets_account
    ON bot_budgets(account_id);
CREATE INDEX idx_treasury_transactions_account
    ON treasury_transactions(account_id);
CREATE INDEX idx_bots_account_id ON bots(account_id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('treasury_transactions',22);
INSERT INTO "sqlite_sequence" VALUES('event_log',47);
INSERT INTO "sqlite_sequence" VALUES('position_history',7);
INSERT INTO "sqlite_sequence" VALUES('fill_outbox',7);
INSERT INTO "sqlite_sequence" VALUES('dynamic_config_history',10);
COMMIT;
